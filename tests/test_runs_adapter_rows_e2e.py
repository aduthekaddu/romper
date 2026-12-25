"""Exercise the six catalog rows with synthetic workers and auth files."""

import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    CLI_TIMEOUT_SECONDS,
    LocalRunsEnv,
    _cli_payload,
    _create_args,
    _git_store,
    _read_table_rows,
)
from test_runs_egress_e2e import _add_egress_config
from test_runs_hermes_runtime_install import build_runtime
from test_runs_ndjson_e2e import _create
from test_runs_queue_e2e import _settled, _start, _worktree
from test_runs_resume_e2e import _events, _run_row, _snapshot_ref
from test_runs_usage_e2e import (
    _ledger_events,
    _outbox_rows,
    _shown_usage,
    _wait_for_outbox,
)

from romper import apps, catalog
from romper.runs import AgentConfig, RunError
from romper.runs.adapters import ADAPTERS, LaunchContext, adapter_for
from romper.runs.adapters.hermes import RUNTIME_PARENT, runtime
from romper.runs.layout import RunsLayout, RunsMode
from romper.runs.readiness import PinnedBinary

pytest_plugins = ["test_runs_core_e2e", "test_runs_egress_e2e"]

CATALOG_ROWS = {
    "claude": "claude-code",
    "grok": "grok",
    "agy": "agy",
    "cursor-agent": "cursor-agent",
    "opencode": "opencode",
    "hermes": "hermes",
}
# The rows whose options drove real turns on an installed host.
MEASURED = ("claude", "opencode", "hermes")
NO_CREDENTIAL = ("agy", "cursor-agent")
FIXTURE = Path(__file__).parent / "fixtures" / "runs" / "catalog_fixture.py"
MARKER = "SYNTHETIC-ROW-CREDENTIAL"


def _install(env, row):
    content = (
        "#!/usr/bin/python3\n" + FIXTURE.read_text() + f"\nmain({row!r})\n"
    ).encode()
    digest = hashlib.sha256(content).hexdigest()
    if row == "cli":
        command = env.local_root / "generic-fixture"
    else:
        recipe_id = CATALOG_ROWS[row]
        original = catalog.REPO_CATALOG / f"{recipe_id}.toml"
        recipe = catalog.load_file(original)
        with closing(RunsLayout.local(env.local_root)) as layout:
            installed = layout.host_path(catalog.HOST_CATALOG) / original.name
            installed.parent.mkdir(parents=True, exist_ok=True)
            text = original.read_text()
            if recipe.source.format == "script":
                build_runtime(layout.host_path(RUNTIME_PARENT / recipe.version))
                command = runtime(layout, recipe).binary
            else:
                command = layout.host_path(apps.binary_path(recipe))
                download = recipe.source.download
                text = text.replace(download.binary_sha256 or download.sha256, digest)
            installed.write_text(text)
    command.parent.mkdir(parents=True, exist_ok=True)
    command.write_bytes(content)
    command.chmod(0o755)

    with env.config_path.open("a") as stream:
        stream.write(f'\n[runs.agents.{row}]\nworker = "{row}"\n')
        if row == "cli":
            stream.write(
                f"command = {json.dumps([str(command), '{prompt_file}', '{session}'])}\n"
                f'binary_sha256 = "{digest}"\n'
            )


def _store_credential(env, row):
    payload = {"access": MARKER}
    if row == "hermes":
        payload = {
            name: payload
            for name in ("auth.json", "nous_auth.json", "shared/nous_auth.json")
        }
    with closing(RunsLayout.local(env.local_root)) as layout:
        path = layout.secrets_dir
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        file = path / f"{row}.json"
        file.touch(mode=0o600)
        file.write_text(
            json.dumps({"kind": "account", "generation": 1, "auth": payload})
        )


@dataclass(frozen=True)
class RowEnv(LocalRunsEnv):
    row: str = "cli"
    behavior: str = "local_store"

    def launcher(self):
        return _row_launcher(self.row, self.behavior)

    def run_cli(self, *args, timeout=CLI_TIMEOUT_SECONDS):
        return subprocess.run(
            [*self.launcher(), *args],
            cwd=self.local_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )


def _row_launcher(row, behavior):
    return [sys.executable, str(Path(__file__).resolve()), row, behavior]


@pytest.fixture
def row_env(unserved_runs_env, sandbox_binary, egress_binary):
    env = RowEnv(**vars(unserved_runs_env))
    _add_egress_config(env, sandbox_binary, egress_binary)
    return env


def _setup(env, row):
    _install(env, row)
    if row != "cli":
        _store_credential(env, row)


@pytest.mark.parametrize("row", CATALOG_ROWS)
def test_each_row_drives_its_transport_fixture_to_completion(
    row,
    row_env,
    run_daemon,
):
    env = row_env
    _setup(env, row)
    if row in NO_CREDENTIAL:
        env = replace(env, row=row, behavior="synthetic_channel")
    _start(run_daemon, env, launcher=env.launcher())

    assert ADAPTERS[row].flags_verified is (row in MEASURED)
    run_id = _create(env, "catalog turn", "--wait", agent=row)
    assert _settled(env, run_id)["state"] == "completed"
    assert _run_row(env, run_id)["adapter_thread_id"] == "catalog-fixture-session"
    revision = _snapshot_ref(env, run_id, "refs/romper/snapshots/1")
    store = env.state_dir / "runs" / run_id / "snapshots.git"
    assert (
        _git_store(env, store, "show", f"{revision}:answer.txt") == f"{row} snapshot\n"
    )
    [answer] = [
        event["payload"]["text"]
        for event in _events(env, run_id)
        if event["type"] == "message.assistant"
    ]
    assert answer == f"{row} answer"


@pytest.mark.parametrize(
    "row", [row for row in CATALOG_ROWS if row not in NO_CREDENTIAL]
)
def test_each_row_s_credential_lands_only_through_its_declared_channel(
    row,
    row_env,
    run_daemon,
):
    env = row_env
    _setup(env, row)
    _start(run_daemon, env, launcher=env.launcher())
    run_id = _create(env, "catalog turn", "--wait", agent=row)
    assert _settled(env, run_id)["state"] == "completed"
    locations = json.loads(
        (_worktree(env, run_id) / "credential-locations.json").read_text()
    )
    assert (locations["argv"], locations["environment"]) == (False, False)
    declared = ADAPTERS[row].credential
    assert locations["declared"] == {str(path): True for path in declared.paths}
    scanned = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--scan",
            str(env.state_dir / "runs" / run_id),
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    assert json.loads(scanned.stdout) == []


@pytest.mark.parametrize("row", NO_CREDENTIAL)
def test_a_row_without_a_credential_channel_is_not_ready(
    row,
    row_env,
    run_daemon,
):
    env = row_env
    _setup(env, row)
    _start(run_daemon, env, launcher=env.launcher())
    result, payload = _cli_payload(
        env, _create_args(env, "catalog turn", "--agent", row)
    )
    assert (result.returncode, payload.get("error")) == (1, "agent_not_ready")
    assert "credential_channel_absent" in payload["message"]
    assert _read_table_rows(env.state_dir / "runs.sqlite3", "runs") == []


@pytest.mark.parametrize("row", ["claude", "grok"])
def test_a_row_that_acts_without_asking_starts_nothing_outside_the_sandbox(
    row, tmp_path
):
    """These two run commands with nobody asked (decision 56), and the sandbox
    is the only thing around them."""
    root = tmp_path / "local-root"
    root.mkdir(mode=0o700)
    program = tmp_path / "worker"
    program.write_text("#!/bin/true\n")
    program.chmod(0o700)
    digest = hashlib.sha256(program.read_bytes()).hexdigest()
    started = []
    with closing(RunsLayout.local(root)) as layout:
        context = LaunchContext(
            layout=layout,
            worktree=tmp_path,
            home_dir=tmp_path,
            lock_fd=-1,
            sandbox=None,
            pinned=PinnedBinary(program, digest, None),
            thread_id=None,
            display=None,
            settings=AgentConfig(row, row),
            on_spawn=started.append,
        )
        with pytest.raises(RunError) as refusal:
            adapter_for(ADAPTERS[row]).session(ADAPTERS[row], context)
    assert (refusal.value.code, started) == ("sandbox_unavailable", [])


def test_usage_none_writes_no_outbox_row_and_leaves_the_ledger_empty(
    row_env,
    run_daemon,
):
    env = row_env
    _setup(env, "claude")
    _start(run_daemon, env, launcher=env.launcher())
    run_id = _create(env, "catalog turn", "--wait", agent="claude")
    assert _settled(env, run_id)["state"] == "completed"
    assert _shown_usage(env, run_id, 1) is None
    assert _outbox_rows(env) == _ledger_events(env) == []


def test_usage_protocol_writes_exactly_one_row_per_turn(
    row_env,
    run_daemon,
):
    env = row_env
    _setup(env, "claude")
    _start(run_daemon, env, launcher=_row_launcher("claude", "protocol_usage"))
    run_id = _create(env, "catalog turn", "--wait", agent="claude")
    assert _settled(env, run_id)["state"] == "completed"
    [entry] = _wait_for_outbox(env, state="delivered")
    assert (entry["agent"], entry["input"]) == ("claude", 5)
    [ledger_entry] = _ledger_events(env)
    assert (ledger_entry["agent"], ledger_entry["input"]) == ("claude", 5)


def test_generic_adapters_are_skipped_in_the_ledger(
    row_env,
    run_daemon,
):
    env = row_env
    _setup(env, "cli")
    _start(run_daemon, env, launcher=_row_launcher("cli", "protocol_usage"))
    run_id = _create(env, "catalog turn", "--wait", agent="cli")
    assert _settled(env, run_id)["state"] == "completed"
    assert _shown_usage(env, run_id, 1)["input"] == 5
    assert _outbox_rows(env) == _ledger_events(env) == []


def _run_test_cli(row, behavior, argv):
    from romper.cli import main
    from romper.runs.adapters.base import BoundData, Usage
    from romper.runs.usage import Advance
    from romper.usage.model import Counts

    original = RunsLayout.open_secrets_dir

    def local_secrets(layout, *, create):
        if layout.mode is not RunsMode.LOCAL:
            return original(layout, create=create)
        try:
            return os.open(
                layout.secrets_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
        except FileNotFoundError:
            if create:
                raise
            return None

    RunsLayout.open_secrets_dir = local_secrets
    if row in ADAPTERS:
        spec = ADAPTERS[row]
        if behavior == "synthetic_channel":
            spec = replace(
                spec, credential=BoundData(Path("/home/run/.fixture-auth.json"))
            )
        elif behavior == "protocol_usage":

            def mapper(frame):
                if frame.get("type") == "usage":
                    return Advance("fixture-model", Counts(frame["total"], 0, 0, 0))
                return None

            spec = replace(
                spec,
                usage=Usage.PROTOCOL,
                ndjson=replace(spec.ndjson, usage_mapper=lambda: mapper),
            )
        ADAPTERS[row] = spec
    return main(argv)


def _scan(root):
    assert os.geteuid() != 0
    print(
        json.dumps(
            [
                str(path.relative_to(root))
                for path in root.rglob("*")
                if not path.is_symlink()
                and path.is_file()
                and MARKER.encode() in path.read_bytes()
            ]
        )
    )


if __name__ == "__main__":
    if sys.argv[1] == "--scan":
        _scan(Path(sys.argv[2]))
    else:
        raise SystemExit(_run_test_cli(sys.argv[1], sys.argv[2], sys.argv[3:]))

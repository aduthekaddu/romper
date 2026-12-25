"""Drive the pinned stand-in through the host CLI, daemon, and sandbox."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_runs_agents_e2e import _install_catalog
from test_runs_agents_sandbox_e2e import _probe_root, _reports
from test_runs_core_e2e import _run_git, _seed_scratch_repo
from test_runs_credential_account_e2e import SYNTHETIC_AUTH
from test_runs_credential_e2e import (
    CLI_TIMEOUT_SECONDS,
    SYNTHETIC_KEY,
    _credential_path,
    _host_command,
    _output,
)
from test_runs_private_home_e2e import _files_holding

from romper.runs.layout import HOST_EGRESS_HELPER

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e", "test_runs_egress_e2e"]

PRINT = "ROMPER-O4-RUN: /usr/bin/printf c16-command-output"
ROLLOUT = "fake-thread-1.jsonl"


class CodexHost:
    def __init__(self, root: Path, log: Path) -> None:
        self.root = root
        self.log = log

    def cli(self, *args: str, expected: int = 0) -> dict:
        proc = subprocess.run(
            _host_command(self.root, *args, "--json", no_uid_switch=True),
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
            check=False,
        )
        assert proc.returncode == expected, _output(proc)
        return json.loads(proc.stdout)

    def codex_report(self) -> dict:
        """Codex's row of the readiness report, which lists every agent a run
        can name."""
        (agent,) = [
            row for row in self.cli("agents")["agents"] if row["agent"] == "codex"
        ]
        return agent

    def create(self, prompt: str = PRINT) -> dict:
        run = self.cli(
            "create",
            "--repo",
            "scratch",
            "--agent",
            "codex",
            "--prompt",
            prompt,
            "--wait",
        )
        assert run["state"] == "completed"
        assert run["worker"] == "codex"
        return run

    def home(self, run: dict) -> Path:
        return self.root / "var/lib/romper/runs" / run["run_id"] / "home"

    def turns(self) -> list[dict]:
        return [
            report
            for report in _reports(self.log)
            if any(frame["method"] == "turn/start" for frame in report["frames"])
        ]


@pytest.fixture
def codex_host(
    tmp_path: Path,
    sandbox_binary: Path,
    egress_binary: Path,
    run_daemon,
    request: pytest.FixtureRequest,
) -> CodexHost:
    root, log = _probe_root(
        tmp_path, sandbox_binary, agents='[runs.agents.codex]\nworker = "codex"\n'
    )
    binary_dir = _install_catalog(root)
    (root / "run/romper-runs").mkdir(parents=True, mode=0o700)
    (binary_dir / "unrelated").write_text("unrelated app contents", encoding="utf-8")
    shutil.copyfile(egress_binary, root.joinpath(*HOST_EGRESS_HELPER.parts[1:]))
    source = tmp_path / "source"
    _seed_scratch_repo(source, ceiling=tmp_path)
    mirror = root / "srv/repos/scratch.git"
    mirror.parent.mkdir(parents=True)
    _run_git(
        source,
        "clone",
        "--bare",
        "--no-hardlinks",
        str(source),
        str(mirror),
        ceiling=tmp_path,
    )

    bootstrap = _host_command(root, no_uid_switch=True)[:-2]
    if hasattr(request, "param"):
        bootstrap += ["--fixture-idle-seconds", str(request.param)]
    config = root / "etc/romper/romper.toml"
    daemon = run_daemon(
        root, config, launcher=[*bootstrap, "--no-systemd", "--"], host=True
    )
    assert daemon.notify == "READY=1", daemon.output()
    return CodexHost(root, log)


@pytest.mark.parametrize("codex_host", [0.25], indirect=True)
def test_codex_worker_can_be_quiet_past_the_fixture_deadline(
    codex_host: CodexHost,
) -> None:
    run = codex_host.create("ROMPER-O4-RUN: /usr/bin/sleep 1")
    assert run["snapshot_status"] == "verified"


def test_codex_worker_logs_in_over_stdin_only(codex_host: CodexHost) -> None:
    codex_host.create()
    agent = codex_host.codex_report()
    assert agent["status"] == "ready"
    (turn,) = codex_host.turns()
    assert turn["settings"]["cli_auth_credentials_store"] == "ephemeral"
    (login,) = [
        frame for frame in turn["frames"] if frame["method"] == "account/login/start"
    ]
    assert login["login_type"] == "apiKey"
    assert login["key_sha256"] == hashlib.sha256(SYNTHETIC_KEY.encode()).hexdigest()
    assert turn["auth"] is None
    assert login["credential_in_argv_or_env"] is False
    assert _files_holding(codex_host.root.parent, SYNTHETIC_KEY.encode()) == {
        str(_credential_path(codex_host.root).relative_to(codex_host.root.parent))
    }


def test_codex_worker_maps_command_items_to_tool_events(codex_host: CodexHost) -> None:
    run = codex_host.create()
    events = codex_host.cli("events", run["run_id"])["events"]
    tool = [
        event
        for event in events
        if event["type"] in {"tool.started", "command.output", "tool.finished"}
    ]
    assert [event["type"] for event in tool] == [
        "tool.started",
        "command.output",
        "tool.finished",
    ]
    assert "c16-command-output" in json.dumps(tool[1]["payload"])
    assert tool[2]["payload"]["exit_code"] == 0
    (finished,) = [event for event in events if event["type"] == "run.finished"]
    counts = finished["payload"]["worker_counts"]
    assert 0 < counts["frames"] < counts["bytes"]
    assert counts["items_started"] == counts["peak_open_items"] == 1
    assert counts["paths_skipped"] == 0


def test_codex_worker_reports_only_checkout_paths_from_a_patch(
    codex_host: CodexHost,
) -> None:
    (codex_host.log / "patch-worktree-and-scratch").touch()

    run = codex_host.create()

    assert run["snapshot_status"] == "verified"
    events = codex_host.cli("events", run["run_id"])["events"]
    assert [
        event["payload"] for event in events if event["type"] == "file.changed"
    ] == [
        {"path": "c16-checkout.txt", "status": "added"},
    ]
    (finished,) = [event for event in events if event["type"] == "run.finished"]
    counts = finished["payload"]["worker_counts"]
    assert counts["items_started"] == 2
    assert counts["paths_skipped"] == 1


def test_codex_worker_binds_only_its_binary(codex_host: CodexHost) -> None:
    codex_host.create("ROMPER-O4-RUN: /usr/bin/ls /opt/romper /opt/codex/unrelated")
    (turn,) = codex_host.turns()
    assert turn["code_mode_host"]["executable"] is True
    assert turn["code_mode_host"]["writable"] is False
    (end,) = [frame for frame in turn["frames"] if frame["method"] == "turn/start"]
    assert end["command_exit"] != 0
    assert end["opt_codex_entries"] == ["codex", "codex-code-mode-host"]
    assert end["opt_romper_error"] == "ENOENT"


def test_codex_worker_resumes_the_thread_in_a_new_process(
    codex_host: CodexHost,
) -> None:
    first = codex_host.create()
    second = codex_host.cli("resume", first["run_id"], "--prompt", PRINT, "--wait")
    assert second["state"] == "completed"
    assert second["revision_sha"] != first["revision_sha"]
    opened, resumed = codex_host.turns()
    assert opened["process"] != resumed["process"]
    assert "thread/start" in [frame["method"] for frame in opened["frames"]]
    (resume,) = [
        frame for frame in resumed["frames"] if frame["method"] == "thread/resume"
    ]
    assert resume["thread_id"] == "fake-thread-1"
    assert resume["resumed"] is True
    assert (
        len(
            (codex_host.home(first) / "codex-sessions" / ROLLOUT)
            .read_text()
            .splitlines()
        )
        == 2
    )


def test_codex_worker_leaves_no_credential_or_codex_home_on_disk(
    codex_host: CodexHost,
) -> None:
    first = codex_host.create()
    home = codex_host.home(first)
    assert sorted(path.name for path in home.iterdir()) == [
        "codex-sessions",
        "codex-state",
    ]
    assert "installation_id" in codex_host.turns()[0]["codex_home_entries"]
    codex_host.cli("resume", first["run_id"], "--prompt", PRINT, "--wait")
    assert sorted(path.name for path in home.iterdir()) == [
        "codex-sessions",
        "codex-state",
    ]
    assert "installation_id" in codex_host.turns()[1]["codex_home_entries"]
    assert _files_holding(codex_host.root.parent, SYNTHETIC_KEY.encode()) == {
        str(_credential_path(codex_host.root).relative_to(codex_host.root.parent))
    }


def test_account_copy_reaches_the_turn_and_ends_with_it(codex_host: CodexHost) -> None:
    stored = _credential_path(codex_host.root)
    stored.write_text(
        json.dumps({"kind": "account", "auth": SYNTHETIC_AUTH, "generation": 2}) + "\n",
        encoding="utf-8",
    )
    agent = codex_host.codex_report()
    assert (agent["status"], agent["credential"]) == ("ready", "account")

    run = codex_host.create()

    (turn,) = codex_host.turns()
    expected = (json.dumps(SYNTHETIC_AUTH) + "\n").encode()
    assert turn["settings"]["cli_auth_credentials_store"] == "file"
    assert turn["auth"]["sha256"] == hashlib.sha256(expected).hexdigest()
    assert "account/login/start" not in [frame["method"] for frame in turn["frames"]]
    assert "auth.json" in turn["codex_home_entries"]
    assert not (codex_host.home(run) / "auth.json").exists()
    assert _files_holding(codex_host.root.parent, expected.rstrip()) == {
        str(stored.relative_to(codex_host.root.parent))
    }

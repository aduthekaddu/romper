"""`romper run agents`: whether a real Codex worker could run here, and why not.

The readiness report is the host's own answer, so these tests drive the real
CLI in host mode on a temporary root, through
`tests/_runs_cli_credential_driver.py`, with this test user standing in for
root. Nothing here touches `/etc/romper` or `/var/lib/romper`.

Nothing in this file runs a handshake: a root with no sandbox copy cannot
start one, so every report here carries `sandbox_unavailable` and names the
prerequisites that are missing beside it. The handshake itself, which needs
real bubblewrap, is in `tests/test_runs_agents_sandbox_e2e.py`.

The first test drives the pinned stand-in binary `tests/fixtures/fake_codex`
on its own, with no romper in the way, so a later report that reads its answers
back is read against a fixture whose own behaviour is pinned here.
"""

import hashlib
import json
import resource
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from _runs_egress_stubs import ADDED_ONLINK, HOST_RESOLVER, HostEgress
from test_runs_core_e2e import LocalRunsEnv, _cli_output, _cli_payload, _create_args
from test_runs_credential_e2e import (
    CLI_TIMEOUT_SECONDS,
    LAX_UMASK,
    SYNTHETIC_KEY,
    _audit_records,
    _credential_root,
    _host_command,
    _output,
    _run_credential,
)

from romper import apps, catalog
from romper.runs.launcher import CODEX_CODE_MODE_HOST, CODEX_HANDSHAKE_ARGS

pytest_plugins = ["test_runs_core_e2e"]

FAKE_CODEX = Path(__file__).resolve().parent / "fixtures" / "fake_codex"
LOG_DIR_ENV = "ROMPER_FAKE_CODEX_LOG"
REPORT_FILE = "fake-codex.jsonl"
# What the probe asks the pinned binary, as the launcher builds it.
EPHEMERAL_ARGV = tuple(CODEX_HANDSHAKE_ARGS)


def _fake_codex(
    log_dir: Path, *args: str, frames: list[dict], env: dict[str, str] | None = None
) -> tuple[list[dict], subprocess.CompletedProcess[str]]:
    """Drive the stand-in binary the way the readiness probe does, and return
    the frames it answered with."""
    text = "".join(json.dumps(frame) + "\n" for frame in frames)
    result = subprocess.run(
        [str(FAKE_CODEX), *args],
        input=text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        env={
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
            LOG_DIR_ENV: str(log_dir),
            **(env or {}),
        },
    )
    replies = [json.loads(line) for line in result.stdout.splitlines() if line]
    return replies, result


def _reports(log_dir: Path) -> list[dict]:
    path = log_dir / REPORT_FILE
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def _fake_codex_sha256() -> str:
    return hashlib.sha256(FAKE_CODEX.read_bytes()).hexdigest()


def _agents_table(
    *,
    worker: str = "codex",
    binary: Path | str | None = FAKE_CODEX,
    binary_sha256: str | None = None,
    extra: str = "",
) -> str:
    """The `[runs.agents.codex]` table a root under test carries."""
    lines = ["[runs.agents.codex]", f'worker = "{worker}"']
    if binary is not None:
        lines.append(f"binary = {json.dumps(str(binary))}")
        lines.append(f'binary_sha256 = "{binary_sha256 or _fake_codex_sha256()}"')
    return "\n".join(lines) + "\n" + extra


def _write_host_settings(root: Path, agents: str, *, hostname: str = "") -> None:
    """The host settings file a readiness report is read against: one approved
    repository under this root, the resolver the egress stubs answer with, and
    one agent table.

    `hostname` writes the `[access]` table a real host carries in this same
    file, for a test that reads a report for the host's own name.
    """
    path = root / "etc" / "romper" / "romper.toml"
    access = "" if not hostname else f'[access]\nhostname = "{hostname}"\n\n'
    path.write_text(
        f"{access}"
        "[runs.repos.scratch]\n"
        f"path = {json.dumps(str(root / 'srv' / 'repos' / 'scratch.git'))}\n"
        'base_ref = "refs/heads/main"\n'
        "\n[runs.egress]\n"
        f'dns = ["{HOST_RESOLVER}"]\n'
        f"\n{agents}",
        encoding="utf-8",
    )
    path.chmod(0o600)


def _agents_root(parent: Path, agents: str) -> tuple[Path, HostEgress]:
    """A root laid out the way setup leaves a host, with this agent table and
    the egress plan it has now loaded. No sandbox copy: nothing here starts a
    handshake."""
    parent.mkdir(parents=True, exist_ok=True)
    root = _credential_root(parent)
    egress = HostEgress(root)
    _write_host_settings(root, agents)
    egress.loads_the_plan()
    return root, egress


def _run_agents(
    root: Path, *args: str, no_uid_switch: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _host_command(root, "agents", *args, no_uid_switch=no_uid_switch),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        umask=LAX_UMASK,
    )


def _report(result: subprocess.CompletedProcess[str], agent: str = "codex") -> dict:
    """One agent's row out of a readiness report. The report covers every
    adapter row the registry holds, and each test in this file is about the
    agent whose table it wrote, so it reads that row by name."""
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"command printed no JSON: {_output(result)}") from None
    assert isinstance(payload, dict) and list(payload) == ["agents"], _output(result)
    rows = [row for row in payload["agents"] if row["agent"] == agent]
    assert len(rows) == 1, _output(result)
    return rows[0]


def _prepared(parent: Path) -> tuple[Path, HostEgress]:
    """A root whose every prerequisite but the sandbox copy and the adapter is
    in place: the pinned stand-in binary, a stored API key, and rules that
    enforce the plan this root has."""
    root, egress = _agents_root(parent, _agents_table())
    stored = _run_credential(root, "set", "codex", stdin=f"{SYNTHETIC_KEY}\n")
    assert stored.returncode == 0, _output(stored)
    return root, egress


# What a root that pins Codex through the app catalog carries, instead of a
# build its own settings name: the catalog file `romper apps` reads and the two
# files it installed. The stand-in binary stands in for Codex, and these bytes
# for the code-mode host beside it: what is under test is the digest romper
# checks and the file it mounts, not what either program does.
CODEX_VERSION = "0.163.0"
CODE_MODE_HOST_BYTES = b"#!/bin/sh\nexit 0\n"
OTHER_HOST_BYTES = b"#!/bin/sh\nexit 1\n"


def _catalog_text(*, binary_sha256: str, host_sha256: str | None) -> str:
    """One catalog recipe for Codex, shaped like the one romper ships, pinning
    the stand-in files this root installed. `host_sha256` of None is a catalog
    that pins no code-mode host at all."""
    extra = (
        ""
        if host_sha256 is None
        else (
            "\n[[extra]]\n"
            f'path = "{CODEX_CODE_MODE_HOST}"\n'
            f'member = "{CODEX_CODE_MODE_HOST}-x86_64-unknown-linux-musl"\n'
            'mode = "0755"\n'
            'group = "root"\n'
            "\n[extra.x86_64]\n"
            'url = "https://example.com/code-mode-host.tar.gz"\n'
            f'sha256 = "{"1" * 64}"\n'
            f'binary_sha256 = "{host_sha256}"\n'
        )
    )
    return (
        'name = "Codex"\n'
        'kind = "cli"\n'
        f'version = "{CODEX_VERSION}"\n'
        'command = "codex"\n'
        'window = "Codex"\n'
        'icon = "romper-codex"\n'
        "\n[source]\n"
        'format = "tar"\n'
        'member = "codex-x86_64-unknown-linux-musl"\n'
        "\n[source.x86_64]\n"
        'url = "https://example.com/codex.tar.gz"\n'
        f'sha256 = "{"0" * 64}"\n'
        f'binary_sha256 = "{binary_sha256}"\n'
        f"{extra}"
    )


def _install_catalog(
    root: Path,
    *,
    host: bytes | None = CODE_MODE_HOST_BYTES,
    pinned: bytes | None = CODE_MODE_HOST_BYTES,
) -> Path:
    """Pin Codex through the app catalog on this root, the way a host does:
    the recipe under romper's own catalog directory, and the files
    `romper apps install codex` places beside each other.

    `host` is what the installed code-mode host holds, and None is a root
    where it was never installed at all. `pinned` is what the catalog pins it
    by, so a caller can ask for a root whose installed file is not the one its
    own catalog names; None is a catalog that pins no code-mode host.

    Returns the directory the two files are in.
    """
    binary_sha256 = _fake_codex_sha256()
    host_sha256 = None if pinned is None else hashlib.sha256(pinned).hexdigest()
    text = _catalog_text(binary_sha256=binary_sha256, host_sha256=host_sha256)
    recipe = catalog.parse("codex", tomllib.loads(text))
    binary = root.joinpath(*apps.binary_path(recipe).parts[1:])
    binary.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    binary.write_bytes(FAKE_CODEX.read_bytes())
    binary.chmod(0o755)
    if host is not None:
        beside = binary.parent / CODEX_CODE_MODE_HOST
        beside.write_bytes(host)
        beside.chmod(0o755)
    pinned = root.joinpath(*catalog.HOST_CATALOG.parts[1:]) / "codex.toml"
    pinned.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    pinned.write_text(text, encoding="utf-8")
    pinned.chmod(0o644)
    return binary.parent


def _catalog_prepared(parent: Path, **installed: bytes | None) -> tuple[Path, Path]:
    """A root whose Codex is the one the app catalog pins, with every other
    prerequisite but the sandbox copy and the adapter in place. `installed` is
    what `_install_catalog` places."""
    root, _ = _agents_root(parent, _agents_table(binary=None))
    stored = _run_credential(root, "set", "codex", stdin=f"{SYNTHETIC_KEY}\n")
    assert stored.returncode == 0, _output(stored)
    return root, _install_catalog(root, **installed)


# How large the pinned Codex binary is, measured on HOST at Tier 2A
# (`/opt/romper/apps/codex/0.163.0/codex`, 296,865,480 bytes). A sparse file of
# that size costs nothing to make and is hashed in well under a second.
PINNED_CODEX_BYTES = 296_865_480


# A root with no sandbox copy cannot start a handshake.
CONTROL_REASONS = ["sandbox_unavailable"]


def _clear_credential(root: Path, egress: HostEgress) -> None:
    cleared = _run_credential(root, "clear", "codex")
    assert cleared.returncode == 0, _output(cleared)


def _unpin_the_binary(root: Path, egress: HostEgress) -> None:
    _write_host_settings(root, _agents_table(binary=root / "etc" / "no-codex"))


def _change_the_binary(root: Path, egress: HostEgress) -> None:
    _write_host_settings(root, _agents_table(binary_sha256="0" * 64))


def _break_the_helper(root: Path, egress: HostEgress) -> None:
    (root / "usr" / "bin" / "slirp4netns").chmod(0o644)


def _add_a_route(root: Path, egress: HostEgress) -> None:
    """A route the loaded rules do not cover: a provider's own change."""
    egress.routes(routes4=[], routes6=[{"dst": ADDED_ONLINK, "dev": "ens5"}])


def _load_no_plan(root: Path, egress: HostEgress) -> None:
    egress.load(None)


@pytest.mark.parametrize(
    ("mutate", "reasons"),
    [
        pytest.param(None, CONTROL_REASONS, id="control"),
        pytest.param(
            _clear_credential,
            [*CONTROL_REASONS, "credential_missing"],
            id="credential_missing",
        ),
        pytest.param(
            _unpin_the_binary,
            [*CONTROL_REASONS, "binary_mismatch"],
            id="binary_absent",
        ),
        pytest.param(
            _change_the_binary,
            [*CONTROL_REASONS, "binary_mismatch"],
            id="binary_digest",
        ),
        pytest.param(
            _break_the_helper,
            [*CONTROL_REASONS, "egress_unavailable"],
            id="egress_unavailable",
        ),
        pytest.param(
            _load_no_plan,
            [*CONTROL_REASONS, "egress_unavailable"],
            id="egress_unreadable",
        ),
        pytest.param(
            _add_a_route, [*CONTROL_REASONS, "egress_stale"], id="egress_stale"
        ),
    ],
)
def test_agents_names_each_missing_prerequisite(
    tmp_path: Path, mutate: object, reasons: list[str]
) -> None:
    """Each prerequisite a real Codex worker needs is named when it is
    missing, and absent from the control that has it."""
    root, egress = _prepared(tmp_path / "root")
    if mutate is not None:
        mutate(root, egress)  # type: ignore[operator]

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert sorted(report["reasons"]) == sorted(reasons), _output(result)
    assert report["status"] == "not_ready"
    assert report["worker"] == "codex"
    assert report["credential"] == (
        "absent" if "credential_missing" in reasons else "api_key"
    )
    # A report reads; it never stores or runs anything.
    assert [record["action"] for record in _audit_records(root)][:1] == [
        "credential_set"
    ]


def test_agents_accepts_a_binary_as_large_as_the_pinned_codex(tmp_path: Path) -> None:
    """The real pinned Codex is 283 MiB, measured on HOST at C15's Tier 2A,
    where the bound this check held refused it as `binary_mismatch`. A bound
    below the binary every host installs refuses every host."""
    root, _ = _prepared(tmp_path / "root")
    binary = tmp_path / "large-codex"
    with binary.open("wb") as handle:
        handle.truncate(PINNED_CODEX_BYTES)
    digest = hashlib.sha256()
    left = PINNED_CODEX_BYTES
    while left:
        chunk = min(left, 1024 * 1024)
        digest.update(bytes(chunk))
        left -= chunk
    _write_host_settings(
        root, _agents_table(binary=binary, binary_sha256=digest.hexdigest())
    )

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert "binary_mismatch" not in report["reasons"], _output(result)
    assert sorted(report["reasons"]) == sorted(CONTROL_REASONS), _output(result)


MISMATCH = [*CONTROL_REASONS, "binary_mismatch"]


@pytest.mark.parametrize(
    ("installed", "reasons"),
    [
        pytest.param({}, CONTROL_REASONS, id="control"),
        pytest.param({"host": OTHER_HOST_BYTES}, MISMATCH, id="host_digest"),
        pytest.param({"host": None}, MISMATCH, id="host_absent"),
        pytest.param({"pinned": None}, MISMATCH, id="catalog_pins_none"),
    ],
)
def test_agents_checks_the_code_mode_host_the_catalog_pins(
    tmp_path: Path, installed: dict[str, bytes | None], reasons: list[str]
) -> None:
    """A root that pins Codex through the catalog pins two executables: the
    binary and the code-mode host it spawns to run an agent's commands. Both
    are checked against the pin before either is mounted, because the second
    one is what runs the commands.

    The version the catalog names is reported either way: the binary is the
    pin's own, and only the file beside it differs.
    """
    root, _ = _catalog_prepared(tmp_path / "root", **installed)

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert sorted(report["reasons"]) == sorted(reasons), _output(result)
    assert report["version"] == (CODEX_VERSION if reasons == CONTROL_REASONS else None)


def test_agents_reports_a_stored_account_login_as_a_credential_it_can_use(
    tmp_path: Path,
) -> None:
    """A stored account login is named as the kind it is, and stands in the way
    of nothing: a worker and a probe both receive it as a file in their own
    Codex home."""
    root, _ = _prepared(tmp_path / "root")
    stored = root / "etc" / "romper" / "secrets" / "runs" / "codex.json"
    stored.write_text(
        json.dumps({"kind": "account", "auth": {"tokens": {}}, "generation": 2}) + "\n",
        encoding="utf-8",
    )
    stored.chmod(0o600)

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert report["credential"] == "account"
    assert sorted(report["reasons"]) == sorted(CONTROL_REASONS), _output(result)


def test_agents_reports_the_fixture_worker_as_ready(tmp_path: Path) -> None:
    """The control for the worker setting itself: the bundled fixture needs no
    binary, no credential and no adapter, so a root that runs it is ready."""
    root, _ = _agents_root(tmp_path / "root", _agents_table(worker="fixture"))

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    assert _report(result) == {
        "agent": "codex",
        "worker": "fixture",
        "version": None,
        "credential": "absent",
        "capabilities": {
            "steer": "protocol",
            "interrupt": "protocol",
            "resume": "thread",
            "usage": "protocol",
            "gui": True,
        },
        "concurrency": {"limit": 1, "active": 0},
        "status": "ready",
        "verified": ["worker", "transport"],
        "reasons": [],
    }
    plain = _run_agents(root)
    assert plain.returncode == 0, _output(plain)
    # One block per agent, and this is the block for the one this root
    # configured. The others are rows of the same registry on their own
    # defaults, which `test_runs_discovery_e2e.py` is about.
    assert (
        "codex worker=fixture credential=absent status=ready\n"
        "  capabilities: steer=protocol interrupt=protocol resume=thread "
        "usage=protocol gui=true\n"
        "  concurrency: limit=1 active=0\n"
        "  verified: worker transport\n"
    ) in plain.stdout, _output(plain)


def test_agents_reports_the_fixture_worker_when_no_table_names_one(
    tmp_path: Path,
) -> None:
    """A host that configures no agent runs the fixture, as every host before
    this version did."""
    root, _ = _agents_root(tmp_path / "root", "")

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    assert _report(result)["worker"] == "fixture"
    assert _report(result)["status"] == "ready"


def test_agents_never_prints_the_credential(tmp_path: Path) -> None:
    """The report names the kind of credential the host holds and no part of
    its value, in either form, and writes none of it to the audit log."""
    root, _ = _prepared(tmp_path / "root")

    for args in (("--json",), ()):
        result = _run_agents(root, *args)
        assert result.returncode == 0, _output(result)
        assert SYNTHETIC_KEY not in result.stdout
        assert SYNTHETIC_KEY not in result.stderr
        assert "api_key" in result.stdout

    assert (
        SYNTHETIC_KEY.encode("utf-8")
        not in (root / "var" / "log" / "romper" / "runs-audit.jsonl").read_bytes()
    )
    text = _run_agents(root)
    assert "codex worker=codex credential=api_key status=not_ready" in (
        text.stdout.splitlines()
    ), _output(text)


# A child of a process that read a credential, run with a core limit raised
# first, so what it inherits is what the reader's own hardening left it. The
# jail the sandbox tests run in starts every process at a core limit of 0, so
# this half of the rule is measured here, outside it.
INHERITED_LIMIT_SCRIPT = """\
import json
import resource
import subprocess
import sys

resource.setrlimit(resource.RLIMIT_CORE, (4096, resource.RLIM_INFINITY))
from romper.runs.credentials import harden_credential_process

before = resource.getrlimit(resource.RLIMIT_CORE)
harden_credential_process()
child = subprocess.run(
    [
        sys.executable,
        "-c",
        "import resource;print(resource.getrlimit(resource.RLIMIT_CORE))",
    ],
    capture_output=True,
    text=True,
    check=True,
)
print(json.dumps({"before": list(before), "inherited": child.stdout.strip()}))
"""


def test_credential_readers_start_their_children_with_no_core_dumps(
    tmp_path: Path,
) -> None:
    """A process that read a credential leaves every process it starts a hard
    core limit of 0, which is what the readiness probe inherits."""
    result = subprocess.run(
        [sys.executable, "-c", INHERITED_LIMIT_SCRIPT],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        cwd=tmp_path,
    )

    assert result.returncode == 0, _output(result)
    reported = json.loads(result.stdout)
    assert reported["before"] == [4096, resource.RLIM_INFINITY], _output(result)
    assert reported["inherited"] == "(0, 0)", _output(result)


def test_create_refuses_codex_until_ready(runs_env: LocalRunsEnv) -> None:
    """A run that would use a real Codex worker is refused before anything is
    stored, with the reasons the readiness report names, and the refusal is in
    the audit log. The control is the same request on the fixture worker."""
    allowed, created = _cli_payload(runs_env, _create_args(runs_env, "fixture run"))
    assert allowed.returncode == 0, _cli_output(allowed)
    assert created["state"] in ("queued", "running", "completed")

    with runs_env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n{_agents_table(binary=None)}")

    refused, payload = _cli_payload(runs_env, _create_args(runs_env, "codex run"))

    assert refused.returncode == 1, _cli_output(refused)
    assert payload["error"] == "agent_not_ready", _cli_output(refused)
    listed, runs = _cli_payload(
        runs_env,
        ["run", "list", "--local-root", str(runs_env.local_root), "--json"],
    )
    assert listed.returncode == 0, _cli_output(listed)
    assert [run["run_id"] for run in runs["runs"]] == [created["run_id"]]
    denied = [
        record for record in _local_audit(runs_env) if record["outcome"] == "denied"
    ]
    assert [record["action"] for record in denied] == ["create"]
    assert denied[0]["reason"] == "agent_not_ready"


def _local_audit(runs_env: LocalRunsEnv) -> list[dict]:
    return [
        json.loads(line)
        for line in runs_env.audit_log.read_text("utf-8").splitlines()
        if line
    ]


@pytest.mark.parametrize(
    ("table", "message"),
    [
        pytest.param(
            '[runs.agents.codex]\nworker = "wrench"\n', "worker", id="unknown-worker"
        ),
        pytest.param(
            '[runs.agents.codex]\nworker = "codex"\nbinary = "relative/codex"\n'
            f'binary_sha256 = "{"a" * 64}"\n',
            "absolute",
            id="relative-binary",
        ),
        pytest.param(
            '[runs.agents.codex]\nworker = "codex"\nbinary = "/opt/codex/codex"\n',
            "binary_sha256",
            id="binary-without-digest",
        ),
        pytest.param(
            '[runs.agents.codex]\nworker = "codex"\nmodel = "o4"\n',
            "runs.agents.codex",
            id="unknown-key",
        ),
        pytest.param(
            '[runs.agents.wrench]\nworker = "fixture"\n', "wrench", id="unknown-agent"
        ),
    ],
)
def test_config_refuses_a_bad_agent_table(
    tmp_path: Path, table: str, message: str
) -> None:
    root, _ = _agents_root(tmp_path / "root", "")
    _write_host_settings(root, table)

    result = _run_agents(root, "--json")

    assert result.returncode == 1, _output(result)
    payload = json.loads(result.stdout)
    assert payload["error"] == "invalid_config", _output(result)
    assert message in payload["message"], _output(result)


def test_agents_refuses_a_local_root_that_holds_no_credential(
    runs_env: LocalRunsEnv,
) -> None:
    """A local root keeps no credential, so a report on one names that as the
    reason rather than pretending the host's is absent."""
    with runs_env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n{_agents_table(binary=None)}")

    result, payload = _cli_payload(
        runs_env,
        [
            "run",
            "agents",
            "--local-root",
            str(runs_env.local_root),
            "--config",
            str(runs_env.config_path),
            "--json",
        ],
    )

    assert result.returncode == 0, _cli_output(result)
    [agent] = [row for row in payload["agents"] if row["agent"] == "codex"]
    assert agent["status"] == "not_ready"
    assert "credential_store_unsafe" in agent["reasons"]


def test_fake_codex_answers_the_handshake_and_reports_what_it_saw(
    tmp_path: Path,
) -> None:
    """The pinned stand-in answers the three handshake requests, records the
    key as a digest and never as itself, and reports the argv and the world the
    sandbox gave it."""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    replies, result = _fake_codex(
        log_dir,
        *EPHEMERAL_ARGV,
        frames=[
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "romper", "version": "0.1.0"}},
            },
            {"jsonrpc": "2.0", "method": "initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/login/start",
                "params": {"type": "apiKey", "apiKey": SYNTHETIC_KEY},
            },
            {"jsonrpc": "2.0", "id": 3, "method": "account/read", "params": {}},
        ],
        env={"CODEX_HOME": str(tmp_path / "home")},
    )
    assert result.returncode == 0, _output(result)
    assert [reply["id"] for reply in replies] == [1, 2, 3], _output(result)
    assert set(replies[0]["result"]) == {
        "codexHome",
        "platformFamily",
        "platformOs",
        "userAgent",
    }
    assert replies[1]["result"] == {}
    assert replies[2]["result"] == {
        "account": {"type": "apiKey"},
        "requiresOpenaiAuth": True,
    }

    report = _reports(log_dir)
    assert len(report) == 1, report
    assert report[0]["settings"] == {
        "check_for_update_on_startup": "false",
        "cli_auth_credentials_store": "ephemeral",
    }
    assert report[0]["argv"][1:] == list(EPHEMERAL_ARGV)
    assert report[0]["env"]["CODEX_HOME"] == str(tmp_path / "home")
    assert report[0]["held"] is False
    login = [frame for frame in report[0]["frames"] if frame["method"].startswith("ac")]
    assert [frame["method"] for frame in login] == [
        "account/login/start",
        "account/read",
    ]
    assert login[0]["login_type"] == "apiKey"
    assert login[0]["key_length"] == len(SYNTHETIC_KEY)
    assert (
        login[0]["key_sha256"]
        == hashlib.sha256(SYNTHETIC_KEY.encode("utf-8")).hexdigest()
    )
    # The key itself reaches no line of the report.
    assert SYNTHETIC_KEY not in (log_dir / REPORT_FILE).read_text("utf-8")


def test_fake_codex_refuses_an_argv_the_handshake_would_not_send(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    _, result = _fake_codex(log_dir, "login", frames=[])
    assert result.returncode != 0, _output(result)
    assert "unexpected arguments" in result.stderr
    assert _reports(log_dir) == []


def test_fake_codex_can_be_asked_to_refuse_the_account_read(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    (log_dir / "fail-account-read").write_text("", encoding="utf-8")
    replies, result = _fake_codex(
        log_dir,
        *EPHEMERAL_ARGV,
        frames=[{"jsonrpc": "2.0", "id": 3, "method": "account/read", "params": {}}],
    )
    assert result.returncode == 0, _output(result)
    assert replies[0]["error"]["code"] == -32600
    assert "result" not in replies[0]
    assert len(_reports(log_dir)) == 1

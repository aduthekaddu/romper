"""Readiness discovery: one answer about every adapter, on three surfaces.

`romper run agents`, the MCP `agents_list` tool and `GET /v1/agents` answer
the same question, so a client can ask which agents are ready before it tries
to create a run. The answer is one row per adapter row the registry holds, and
the registry is what the rows are read from: an adapter no surface reports
would be an adapter no client can discover.

What the answer may carry is bounded on purpose. Every key is in one
allowlist, and these tests read the serialized bytes for a path, a credential
or this host's own name. The readiness code is held to the same boundary from
the other side: an AST scan refuses an import of the desktop modules, because
`romper/signin.py` reads a desktop login and a desktop login is not run
readiness.

The file name decides when these tests run, and that matters. A readiness
report reads the stored credential, and `credentials.handover` hardens the
process that asks: hard `RLIMIT_CORE` 0 and the dumpable flag cleared, for
good. These tests ask for a report in this process, so any test that needs an
unhardened runner has to be collected before them. Two do, and both raise
their own hard core limit, which a hardened runner can no longer do:
`test_runs_agents_e2e.py::test_credential_readers_start_their_children_with_no_core_dumps`
and `test_runs_credential_e2e.py::test_credential_commands_are_not_dumpable`.
`test_runs_rest_write_e2e.py` has hardened the runner the same way since
before this file existed, so `credential` < `discovery` < `rest` is an order
the suite already leaned on; this name is what holds it. One pytest process
per file would retire the constraint instead.
"""

import ast
import hashlib
import json
import os
import socket
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext
from pathlib import Path
from queue import Queue
from threading import Event

import httpx
import pytest
from test_runs_agents_e2e import (
    FAKE_CODEX,
    SYNTHETIC_KEY,
    _agents_root,
    _agents_table,
    _fake_codex_sha256,
    _output,
    _prepared,
    _run_agents,
    _write_host_settings,
)
from test_runs_core_e2e import LocalRunsEnv, _cli_output, _cli_payload, _create_args
from test_runs_mcp_e2e import _call, _tool
from test_runs_rest_read_e2e import RestService

from romper.runs import (
    FIXTURE_WORKER,
    LOCAL_CLI,
    AgentConfig,
    RunError,
    RunsConfig,
    credentials,
    egress,
    launcher,
    operations,
    readiness,
)
from romper.runs.adapters import ADAPTERS, SIGNAL_FIXTURE, TRANSPORTS, adapter_for
from romper.runs.layout import RunsLayout
from romper.runs.tokens import SCOPE_READ, SCOPES

pytest_plugins = ["test_runs_core_e2e", "test_runs_rest_read_e2e"]

AGENTS_PATH = "/v1/agents"
AGENTS_TOOL = "agents_list"

# The adapter rows a run can name. Every other row is one of romper's own
# bundled fixtures: a worker a run runs on, never an agent a client asks for.
WORKER_ONLY = (FIXTURE_WORKER, SIGNAL_FIXTURE)
RUNS = Path(__file__).resolve().parent.parent / "romper" / "runs"
# What no surface may print: a path in any of the four trees a romper root
# writes under.
PATH_MARKERS = ("/home", "/etc", "/opt", "/var")
# The name a root's own settings file gives this host. The runs config is read
# from that same file, so a report that carried a fact from the wrong table
# would carry this.
CONFIGURED_HOSTNAME = "romper.example.com"


def _agent_rows() -> list[str]:
    """Every adapter row a run can name, in registry order."""
    return [key for key in ADAPTERS if key not in WORKER_ONLY]


def _agents_args(runs_env: LocalRunsEnv) -> list[str]:
    """`run agents` against one local root, as a client on this machine asks
    for it."""
    return [
        "run",
        "agents",
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    ]


def _rows(payload: object) -> list[dict]:
    assert isinstance(payload, dict) and list(payload) == ["agents"], payload
    rows = payload["agents"]
    assert isinstance(rows, list), payload
    return rows


def _row(payload: object, agent: str) -> dict:
    """One agent's row out of the whole answer. The answer covers every row the
    registry holds, so a test about one agent has to say which."""
    rows = [row for row in _rows(payload) if row["agent"] == agent]
    assert len(rows) == 1, (agent, payload)
    return rows[0]


def test_agents_lists_every_registry_row_once(tmp_path: Path) -> None:
    """List each built-in agent once, in registry order."""
    assert _agent_rows(), "the registry holds no adapter row a run can name"
    root, _ = _agents_root(
        tmp_path / "root",
        "[runs.agents.claude]\nmax_concurrent = 1\n"
        "[runs.agents.acp]\nmax_concurrent = 1\n",
    )

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    rows = _rows(json.loads(result.stdout))
    assert [row["agent"] for row in rows] == _agent_rows(), _output(result)
    assert all((row["worker"], row["status"]) == ("fixture", "ready") for row in rows)


def test_create_can_use_the_default_fixture_on_each_discovered_agent(rest) -> None:
    bearer = rest.bearer(scopes=tuple(sorted(SCOPES)))
    listed = _rest_agents(rest, bearer)
    assert listed.status_code == 200, listed.text
    for row in _rows(listed.json()):
        assert (row["worker"], row["status"]) == ("fixture", "ready"), row
        created = rest.post(
            "/v1/runs",
            bearer,
            json={"repo": "scratch", "agent": row["agent"], "prompt": "fixture run"},
        )
        assert created.status_code == 201, (row["agent"], created.text)


def test_configured_agent_is_discoverable_and_uses_the_same_create_gate(
    runs_env: LocalRunsEnv,
) -> None:
    with runs_env.config_path.open("a", encoding="utf-8") as config:
        config.write(
            '\n[runs.agents.mine]\nworker = "cli"\n'
            'command = ["/nonexistent", "{prompt_file}"]\n'
            f'binary_sha256 = "{"0" * 64}"\n'
        )

    listed, payload = _cli_payload(runs_env, _agents_args(runs_env))
    assert listed.returncode == 0, _cli_output(listed)
    row = _row(payload, "mine")
    assert row["worker"] == "cli", row

    args = _create_args(runs_env, "custom worker")
    args[args.index("--agent") + 1] = "mine"
    created, body = _cli_payload(runs_env, args)
    assert created.returncode == 1, _cli_output(created)
    assert body["error"] == "agent_not_ready", body
    assert body["reasons"] == row["reasons"], body


def test_ready_lists_only_the_checks_that_passed(tmp_path: Path) -> None:
    """`verified` names the checks that passed and no others, so `ready` never
    over-claims. A root with no bubblewrap copy fails the sandbox check, and
    the handshake that check stood in front of is absent too."""
    root, _ = _prepared(tmp_path / "real")

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    row = _row(json.loads(result.stdout), "codex")
    assert row["status"] == "not_ready", row
    assert row["reasons"] == ["sandbox_unavailable"], row
    assert row["verified"] == [
        "worker",
        "transport",
        "binary",
        "digest",
        "credential",
        "egress",
    ]

    fixture, _ = _agents_root(tmp_path / "fixture", _agents_table(worker="fixture"))
    ready = _run_agents(fixture, "--json")
    assert ready.returncode == 0, _output(ready)
    one = _row(json.loads(ready.stdout), "codex")
    assert one["status"] == "ready", one
    assert one["verified"] == ["worker", "transport"], one
    assert "handshake" not in one["verified"], one


def _own_worker_table() -> str:
    """Every agent on the worker of its own name, as a root that wanted all of
    them would write it. The two generic rows carry a command instead of a
    catalog build, which is the only way a root names one."""
    sha = _fake_codex_sha256()
    tables = [
        f'[runs.agents.{agent}]\nworker = "{agent}"\n'
        for agent in ("codex", "claude", "grok", "agy", "cursor-agent", "opencode")
    ]
    tables.append(
        f'[runs.agents.hermes]\nworker = "hermes"\n'
        f'[runs.agents.acp]\nworker = "acp"\n'
        f'command = ["{FAKE_CODEX}"]\nbinary_sha256 = "{sha}"\n'
        f'[runs.agents.cli]\nworker = "cli"\n'
        f'command = ["{FAKE_CODEX}", "{{prompt_file}}"]\nbinary_sha256 = "{sha}"\n'
    )
    return "\n".join(tables)


def test_every_row_reports_what_its_own_transport_needs(tmp_path: Path) -> None:
    """One root with every agent on its own worker. Each row is judged by what
    that row needs, and `verified` and `reasons` say which: a row the catalog
    installs but that names no file for a credential cannot be given one, a
    row that resolves to a runtime tree pins no file to hash, and a row whose
    transport has no network-free handshake never claims that check.
    """
    root, _ = _agents_root(tmp_path / "root", _own_worker_table())

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    rows = {row["agent"]: row for row in _rows(json.loads(result.stdout))}
    assert list(rows) == _agent_rows(), _output(result)

    # No file to hand a credential to, so nothing after the worker was looked
    # at: the one thing to fix is the adapter's own, not this root's.
    for agent in ("agy", "cursor-agent"):
        assert rows[agent]["status"] == "not_ready", rows[agent]
        assert rows[agent]["reasons"] == ["credential_channel_absent"], rows[agent]
        assert rows[agent]["verified"] == ["worker", "transport"], rows[agent]

    # A runtime tree is resolved, not hashed, so a root without one fails the
    # binary check and reaches no digest.
    assert "runtime_absent" in rows["hermes"]["reasons"], rows["hermes"]
    assert "binary" not in rows["hermes"]["verified"], rows["hermes"]
    assert "digest" not in rows["hermes"]["verified"], rows["hermes"]

    # A generic row's command is the file it pins, and it needs no stored
    # credential: the root that wrote the command says how the worker is paid.
    for agent in ("acp", "cli"):
        assert rows[agent]["credential"] == "absent", rows[agent]
        assert rows[agent]["verified"] == [
            "worker",
            "transport",
            "binary",
            "digest",
            "credential",
            "egress",
        ], rows[agent]

    for agent, row in rows.items():
        if not adapter_for(ADAPTERS[agent]).has_handshake:
            assert "handshake" not in row["verified"], row


def test_create_refuses_a_row_whose_adapter_names_no_credential_file(
    runs_env: LocalRunsEnv,
) -> None:
    """`create` is refused for a row discovery calls not ready, and the reason
    is the adapter's missing credential channel rather than anything this root
    could type in."""
    with runs_env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n{_own_worker_table()}")

    listed, payload = _cli_payload(runs_env, _agents_args(runs_env))
    assert listed.returncode == 0, _cli_output(listed)
    assert _row(payload, "agy")["reasons"] == ["credential_channel_absent"]

    refused, body = _cli_payload(
        runs_env, _create_args(runs_env, "agy run", "--agent", "agy")
    )

    assert refused.returncode == 1, _cli_output(refused)
    assert body["error"] == "agent_not_ready", _cli_output(refused)
    assert body["reasons"] == ["credential_channel_absent"], body


def test_discovery_and_create_refuse_a_missing_transport(
    rest: RestService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(TRANSPORTS, ADAPTERS["fixture"].transport)
    bearer = rest.bearer(scopes=tuple(sorted(SCOPES)))
    refused = rest.post(
        "/v1/runs",
        bearer,
        json={"repo": "scratch", "agent": "codex", "prompt": "fixture run"},
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"] == "agent_not_ready"
    assert refused.json()["reasons"] == ["adapter_unavailable"]

    answered = _rest_agents(rest, bearer)
    assert answered.status_code == 200, answered.text
    row = _row(answered.json(), "codex")
    assert row["status"] == "not_ready", row
    assert row["verified"] == ["worker"], row
    assert row["reasons"] == refused.json()["reasons"], row


def test_every_transport_says_whether_it_has_a_network_free_handshake() -> None:
    """The lever behind the line above: a transport that cannot shake hands
    with the network unshared says so, so its rows are `ready` with no
    `handshake` entry instead of claiming a check they never ran."""
    assert TRANSPORTS, "the registry implements no transport"
    assert {
        str(transport): build().has_handshake for transport, build in TRANSPORTS.items()
    } == {
        str(ADAPTERS["codex"].transport): True,
        str(ADAPTERS["acp"].transport): False,
        str(ADAPTERS["cli"].transport): False,
        str(ADAPTERS["claude"].transport): False,
    }


def test_agents_output_carries_no_path_credential_or_host_name(
    tmp_path: Path,
) -> None:
    """Every key the answer carries is in one allowlist, and the bytes carry
    no path of this host, no credential and no configured host name."""
    from romper.runs.readiness import AGENT_FIELDS, CHECKS

    root, _ = _prepared(tmp_path / "root")
    pinned = tmp_path / "missing-pinned-executable"
    _write_host_settings(
        root, _agents_table(binary=pinned), hostname=CONFIGURED_HOSTNAME
    )

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    for row in _rows(json.loads(result.stdout)):
        assert set(row) == set(AGENT_FIELDS), row
        assert set(row["capabilities"]) == {
            "steer",
            "interrupt",
            "resume",
            "usage",
            "gui",
        }, row
        assert set(row["concurrency"]) == {"limit", "active"}, row
        assert set(row["verified"]) <= set(CHECKS), row

    plain = _run_agents(root)
    assert plain.returncode == 0, _output(plain)
    assert "binary_mismatch" in plain.stdout
    for text in (result.stdout, plain.stdout):
        for marker in (
            *PATH_MARKERS,
            str(pinned),
            CONFIGURED_HOSTNAME,
            socket.gethostname(),
        ):
            assert marker not in text, (marker, text)
        assert SYNTHETIC_KEY not in text, text


@pytest.mark.parametrize("mode", ["app-server", "command"])
def test_pin_hash_refuses_a_file_that_grows_past_the_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    binary = tmp_path / "synthetic-worker"
    binary.write_bytes(b"1234")
    binary.chmod(0o700)
    monkeypatch.setattr(readiness, "MAX_BINARY_BYTES", 4)
    monkeypatch.setattr(launcher, "MAX_COMMAND_BYTES", 4)

    def check_pin(contents: bytes) -> None:
        digest = hashlib.sha256(contents).hexdigest()
        if mode == "app-server":
            readiness._check_file_digest(readiness.PinnedFile(binary, digest))
        else:
            os.close(launcher.open_command(binary, digest, os.getuid()))

    check_pin(b"1234")
    inode = binary.stat().st_ino
    fstat = os.fstat

    def grow_after_check(fd: int) -> os.stat_result:
        info = fstat(fd)
        if info.st_ino == inode and info.st_size == 4:
            with binary.open("ab") as worker:
                worker.write(b"5")
        return info

    monkeypatch.setattr(os, "fstat", grow_after_check)
    with pytest.raises(RunError) as refused:
        check_pin(b"12345")
    assert refused.value.code == "binary_mismatch"
    assert binary.read_bytes() == b"12345"


def test_readiness_imports_no_desktop_module() -> None:
    """No module under `romper/runs/` imports the desktop or the sign-in
    reader. `romper/signin.py:cli_state` probes the desktop account's D-Bus
    session and the ownership of its home, which would report a desktop login
    as run readiness."""
    forbidden = ("romper.signin", "romper.desktop")
    prefixes = tuple(f"{one}." for one in forbidden)
    found: list[str] = []
    for path in sorted(RUNS.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:
                    module = "romper.runs" + (f".{module}" if module else "")
                names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            found.extend(
                f"{path.name}:{node.lineno} {name}"
                for name in names
                if name in forbidden or name.startswith(prefixes)
            )
    assert not found, found


def test_create_refuses_a_not_ready_agent_with_its_reasons(
    runs_env: LocalRunsEnv,
) -> None:
    """A run of an agent that could not start is refused where it was asked
    for, and the refusal carries the reasons discovery names, so a client
    needs no second call to learn why."""
    with runs_env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n{_agents_table(binary=None)}")

    listed, payload = _cli_payload(runs_env, _agents_args(runs_env))
    assert listed.returncode == 0, _cli_output(listed)
    row = _row(payload, "codex")
    assert row["status"] == "not_ready", row

    refused, body = _cli_payload(runs_env, _create_args(runs_env, "codex run"))

    assert refused.returncode == 1, _cli_output(refused)
    assert body["error"] == "agent_not_ready", _cli_output(refused)
    assert body["reasons"], body
    assert body["reasons"] == row["reasons"], body


def _rest_agents(rest: RestService, bearer: str) -> httpx.Response:
    return rest.get(AGENTS_PATH, bearer)


def test_agents_output_matches_across_cli_mcp_and_rest(rest: RestService) -> None:
    """One question, one answer. The three surfaces call the same operation,
    so the bytes they serialize are the same bytes."""
    bearer = rest.bearer()

    answered = _rest_agents(rest, bearer)
    assert answered.status_code == 200, answered.text
    assert answered.headers["cache-control"] == "no-store"
    rows = _rows(answered.json())
    assert [row["agent"] for row in rows] == _agent_rows(), rows

    # The route reads no filter and the tool takes no field, so neither
    # answers a question it was not asked.
    filtered = rest.get(AGENTS_PATH, bearer, params={"repo": "scratch"})
    assert filtered.status_code == 400, filtered.text
    assert filtered.json()["error"] == "invalid_request", filtered.text

    refused, called = _tool(rest, bearer, AGENTS_TOOL, {})
    assert refused is False, called
    assert called == answered.json()
    sent, body = _tool(rest, bearer, AGENTS_TOOL, {"repo": "scratch"})
    assert sent is True, body
    assert body["error"] == "invalid_request", body

    listed = rest.env.run_cli(
        "run",
        "agents",
        "--config",
        str(rest.env.config_path),
        "--local-root",
        str(rest.env.local_root),
        "--json",
    )
    assert listed.returncode == 0, _cli_output(listed)
    assert json.loads(listed.stdout) == answered.json()

    # The answer carries nothing of this host on any of the three surfaces.
    for text in (answered.text, json.dumps(called), listed.stdout):
        for marker in (*PATH_MARKERS, socket.gethostname()):
            assert marker not in text, (marker, text)


def test_agents_needs_read_scope_and_refuses_an_mcp_token(
    rest: RestService,
) -> None:
    """`runs:read`, and a run token of this service: a desktop MCP token
    authenticates nothing here, so a token that drives the desktop cannot ask
    what a run could use."""
    from romper.mcp.tokens import Tokens

    desktop = Tokens(rest.env.local_root / "mcp-tokens").add("desktop-client")
    for bearer in (None, "not-a-run-token", desktop):
        answered = _rest_agents(rest, bearer)
        assert answered.status_code == 401, answered.text
        assert answered.content == b""
        assert answered.headers.get("WWW-Authenticate") == "Bearer"
        called = _call(rest, bearer, "tools/call", {"name": AGENTS_TOOL})
        assert called.status_code == 401, called.text

    without = rest.bearer("without-read", scopes=tuple(sorted(SCOPES - {SCOPE_READ})))
    denied = _rest_agents(rest, without)
    assert denied.status_code == 403, denied.text
    assert denied.json() == {
        "error": "insufficient_scope",
        "message": "the token's scopes do not allow this action",
    }
    refused, body = _tool(rest, without, AGENTS_TOOL, {})
    assert refused is True, body
    assert body["error"] == "insufficient_scope", body

    # The read is not repository-specific: a token that names a repository
    # this host does not have still learns which agents the host could run.
    with_read = rest.bearer("with-read", scopes=(SCOPE_READ,), repos=("unconfigured",))
    allowed = _rest_agents(rest, with_read)
    assert allowed.status_code == 200, allowed.text
    assert _rows(allowed.json()), allowed.text

    rest.tokens.revoke("with-read")
    assert _rest_agents(rest, with_read).status_code == 401


def test_rest_and_mcp_discovery_refuse_promptly_when_probes_are_full(
    rest: RestService, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = Queue()
    release = Event()

    def hold_report(*args, **kwargs):
        entered.put(None)
        assert release.wait(15), "test did not release the reports"
        return []

    monkeypatch.setattr(readiness, "report", hold_report)
    bearer = rest.bearer()
    without_read = rest.bearer("without-read", scopes=tuple(SCOPES - {SCOPE_READ}))
    with ThreadPoolExecutor(max_workers=4) as pool:
        call_rest = pool.submit(_rest_agents, rest, bearer)
        call_mcp = pool.submit(_tool, rest, bearer, AGENTS_TOOL, {})
        try:
            entered.get(timeout=10)
            entered.get(timeout=10)
            extra_rest = pool.submit(_rest_agents, rest, bearer)
            extra_mcp = pool.submit(_tool, rest, bearer, AGENTS_TOOL, {})
            _, pending = wait([extra_rest, extra_mcp], timeout=5)
            assert not pending, "discovery waited for an occupied probe slot"
            assert extra_rest.result().status_code == 503
            assert extra_rest.result().json()["error"] == "readiness_busy"
            refused, body = extra_mcp.result()
            assert refused is True and body["error"] == "readiness_busy", body
            assert _rest_agents(rest, without_read).status_code == 403
            refused, body = _tool(rest, without_read, AGENTS_TOOL, {})
            assert refused is True and body["error"] == "insufficient_scope", body
        finally:
            release.set()
        assert call_rest.result().status_code == 200
        assert call_mcp.result() == (False, {"agents": []})
    assert _rest_agents(rest, bearer).status_code == 200


@pytest.mark.parametrize("appeared_after_check", [False, True])
def test_remote_discovery_does_not_start_an_account_probe(
    rest: RestService, monkeypatch: pytest.MonkeyPatch, appeared_after_check: bool
) -> None:
    account = credentials.Credential(
        kind=credentials.CredentialKind.ACCOUNT, generation=2, auth={"tokens": {}}
    )
    checked = (
        credentials.Credential(
            kind=credentials.CredentialKind.API_KEY, generation=1, key=SYNTHETIC_KEY
        )
        if appeared_after_check
        else account
    )
    absent = credentials.Credential(kind=credentials.CredentialKind.NONE, generation=0)
    setting = AgentConfig(
        "codex", worker="codex", binary=FAKE_CODEX, binary_sha256=_fake_codex_sha256()
    )
    agent_setting = RunsConfig.agent
    monkeypatch.setattr(
        RunsConfig,
        "agent",
        lambda config, name: (
            setting if name == "codex" else agent_setting(config, name)
        ),
    )
    monkeypatch.setattr(
        credentials,
        "read_credential",
        lambda layout, agent: checked if agent == "codex" else absent,
    )
    monkeypatch.setattr(credentials, "handover", lambda *args: nullcontext(account))
    sandbox = launcher.WorkerLaunch(bwrap=FAKE_CODEX)
    way_out = egress.WorkerEgress(helper=FAKE_CODEX, resolv_conf=b"")
    monkeypatch.setattr(readiness, "_sandbox", lambda *args: (sandbox, None))
    monkeypatch.setattr(readiness, "_egress", lambda *args: (way_out, None))
    probes = []

    def start_probe(launch, *, auth_file, **kwargs):
        probes.append((launch.egress, auth_file is not None))
        raise RunError("worker_failed", "synthetic probe stopped before spawning")

    monkeypatch.setattr(launcher, "start_probe", start_probe)
    bearer = rest.bearer()
    answered = _rest_agents(rest, bearer)
    assert answered.status_code == 200, answered.text
    refused, called = _tool(rest, bearer, AGENTS_TOOL, {})
    assert refused is False, called
    assert probes == []
    for payload in (answered.json(), called):
        row = _row(payload, "codex")
        assert row["credential"] == checked.status
        assert row["status"] == "ready", row
        assert "handshake" not in row["verified"], row

    layout = RunsLayout.local(rest.env.local_root)
    try:
        operations.agent_reports(
            layout, RunsConfig(repos={}, sandbox=None), caller=LOCAL_CLI
        )
    finally:
        layout.close()
    assert probes == [(way_out, True)]


def test_agents_counts_the_runs_of_a_root_with_no_store(tmp_path: Path) -> None:
    """Readiness is a question about this root, not about its runs: a root
    whose daemon never built a store has no active run, and the counts say so
    rather than refusing the whole answer."""
    root, _ = _agents_root(tmp_path / "root", "")

    result = _run_agents(root, "--json")

    assert result.returncode == 0, _output(result)
    for row in _rows(json.loads(result.stdout)):
        assert row["concurrency"] == {"limit": 1, "active": 0}, row

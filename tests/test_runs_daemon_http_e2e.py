"""The run service inside the run daemon: one process, one socket, no port.

The daemon that owns every run is the process that answers for them. These
tests drive the socket the daemon binds itself, not an app a test started, so
what they prove is the service an installed host runs: the socket's mode, the
order readiness reports in, the refusal of a path the daemon did not make, and
that a stream closes before the stop settles the runs behind it.

The port the slice reserves is never listened on (O1). That is read back from
the daemon's own open descriptors, so a loopback listener someone adds later
fails this file rather than a host proof.
"""

import json
import os
import signal
import stat
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from conftest import CLI_TIMEOUT_SECONDS, RunDaemon
from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _fault_launcher,
    _kill_leftover_group,
    _observer_lines,
    _seed_hold_scratch_repo,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_observer_line,
    _wait_for_run_state,
    _wait_group_gone,
)
from test_runs_queue_e2e import _gated_run, _release_turn, _seed_gate
from test_runs_recovery_e2e import _crash, _show
from test_runs_rest_read_e2e import RestService
from test_runs_rest_write_e2e import WRITER, _create_body
from test_runs_sse_e2e import END_EVENT, REASON_SETTLED, REASON_SHUTTING_DOWN, _stream

from romper import config
from romper.runs import RunError
from romper.runs import daemon as daemon_mod
from romper.runs.layout import HTTP_SOCKET, TAILNET_STATE, RunsLayout
from romper.runs.tokens import SCOPE_READ, RunsTokens

pytest_plugins = ["test_runs_core_e2e"]

# How long a client waits for the daemon's own socket. It is well under the
# tick a slow-tick test moves out of the way, so a frame that needs the tick
# fails the read instead of arriving late.
CLIENT_TIMEOUT_SECONDS = 10.0
RUNNING = frozenset({"running"})
# The Tailscale name a test records for its own root, and a Serve port moved
# off the default, so the published endpoint is this test's and not a guess.
TAILNET_NAME = "node.example.com"
MOVED_HTTPS_PORT = 9445
READER = (SCOPE_READ,)


@dataclass
class Served:
    """A run daemon, and a client that speaks to the socket it bound."""

    daemon: RunDaemon
    rest: RestService


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """Every test here starts its own daemon and reads its own socket."""
    return unserved_runs_env


@pytest.fixture
def rest_client():
    """A client on the socket one local root's daemon binds.

    Nothing here binds anything: the socket is the daemon's own, and a test
    that finds no socket has found a daemon that did not bind one.
    """
    opened: list[tuple[httpx.Client, RunsLayout]] = []

    def connect(env: LocalRunsEnv) -> RestService:
        layout = RunsLayout.local(env.local_root)
        client = httpx.Client(
            transport=httpx.HTTPTransport(uds=str(layout.http_socket)),
            base_url="http://localhost",
            timeout=CLIENT_TIMEOUT_SECONDS,
        )
        opened.append((client, layout))
        return RestService(
            env=env,
            client=client,
            tokens=RunsTokens(layout),
            socket_path=layout.http_socket,
        )

    yield connect
    for client, layout in opened:
        client.close()
        layout.close()


@pytest.fixture
def serve_daemon(run_daemon, rest_client):
    """Start a daemon for a local root, ready, with a client on its socket."""

    def start(env: LocalRunsEnv, **kwargs: object) -> Served:
        daemon = run_daemon(env.local_root, env.config_path, **kwargs)
        assert daemon.notify == "READY=1", daemon.output()
        return Served(daemon=daemon, rest=rest_client(env))

    return start


def _listening_tcp_inodes() -> set[int]:
    """The inode of every TCP socket on this host that is listening. State 0A
    is LISTEN, and field 9 is the socket's inode."""
    inodes: set[int] = set()
    for name in ("tcp", "tcp6"):
        for line in Path(f"/proc/net/{name}").read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) > 9 and fields[3] == "0A":
                inodes.add(int(fields[9]))
    return inodes


def _socket_inodes(pid: int) -> set[int]:
    """Every socket one process holds open, by inode."""
    inodes: set[int] = set()
    for entry in Path(f"/proc/{pid}/fd").iterdir():
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if target.startswith("socket:["):
            inodes.add(int(target.removeprefix("socket:[").removesuffix("]")))
    return inodes


def _socket_mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_daemon_serves_http_and_claims_runs_at_once(
    runs_env: LocalRunsEnv, serve_daemon
) -> None:
    """One process answers a request and drives the run the request made."""
    served = serve_daemon(runs_env)
    bearer = served.rest.bearer(scopes=WRITER)

    created = served.rest.post("/v1/runs", bearer, json=_create_body())

    assert created.status_code == 201, created.text
    run_id = str(created.json()["run_id"])
    assert created.json()["state"] == "queued", created.text
    _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)

    # The same socket answers for the run its own request queued.
    shown = served.rest.get(f"/v1/runs/{run_id}", bearer)
    assert shown.status_code == 200, shown.text
    assert shown.json()["state"] == "completed", shown.text
    assert shown.json() == served.rest.cli_json("show", run_id)
    page = served.rest.get(f"/v1/runs/{run_id}/events?limit=1000", bearer)
    assert page.status_code == 200, page.text
    types = [event["type"] for event in page.json()["events"]]
    assert types[0] == "run.queued" and types[-1] == "run.finished", types


def test_a_stream_sees_what_the_daemon_driver_commits(
    runs_env: LocalRunsEnv, serve_daemon, tmp_path: Path
) -> None:
    """A stream of a daemon-driven run needs no tick.

    The tick is 30 seconds out, so every frame after the first batch arrives
    only because the driver's own commit rang the wakeup in this process. A
    service beside the daemon would have to wait for the next tick, and this
    test's reads would time out first.
    """
    observer = tmp_path / "slow-tick.jsonl"
    _seed_gate(runs_env)
    served = serve_daemon(runs_env, launcher=_fault_launcher("slow_sse_tick", observer))
    assert [line.get("fault") for line in _observer_lines(observer)] == [
        "slow_sse_tick"
    ], _observer_lines(observer)
    bearer = served.rest.bearer(scopes=READER)
    run_id = _gated_run(runs_env)

    with _stream(served.rest, run_id, bearer, timeout=CLIENT_TIMEOUT_SECONDS) as stream:
        started = stream.until(lambda frame: frame.event == "run.started")
        _release_turn(runs_env, run_id)
        rest = stream.until_end()

    frames = started + rest
    assert [frame.event for frame in frames[:2]] == ["run.queued", "run.started"]
    assert frames[-1].event == END_EVENT, frames[-1]
    assert frames[-1].data == {
        "reason": REASON_SETTLED,
        "final_seq": frames[-2].seq,
    }, frames[-1]
    assert any(frame.event == "run.finished" for frame in frames), frames
    assert _show(runs_env, run_id)["state"] == "completed"


def test_daemon_binds_the_socket_private_and_unlinks_it_on_exit(
    runs_env: LocalRunsEnv, serve_daemon
) -> None:
    """The socket is the daemon's own: private while it serves, gone after."""
    served = serve_daemon(runs_env)
    path = served.rest.socket_path

    assert path.is_socket(), path
    assert _socket_mode(path) == 0o600, oct(_socket_mode(path))
    assert _socket_mode(path.parent) == 0o700, oct(_socket_mode(path.parent))
    refused = served.rest.client.get("/v1/runs")
    assert refused.status_code == 401, refused.text

    assert served.daemon.stop() == 0, served.daemon.output()

    assert not path.exists() and not path.is_symlink(), path
    assert path.parent.is_dir()


def test_the_recorded_tailnet_name_is_the_only_other_host_accepted(
    runs_env: LocalRunsEnv, serve_daemon, monkeypatch
) -> None:
    """The names a request may ask for are `localhost` and the published one.

    The published one is the Tailscale name romper recorded for this host and
    the Serve port the unit's environment carries, so a host that was never
    published accepts no name but the proxy's own.
    """
    runs_env.state_dir.mkdir(mode=0o700, exist_ok=True)
    (runs_env.state_dir / TAILNET_STATE).write_text(
        json.dumps({"installed_by_romper": True, "tailnet_host": TAILNET_NAME}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ROMPER_RUNS_HTTPS_PORT", str(MOVED_HTTPS_PORT))
    served = serve_daemon(runs_env)
    bearer = served.rest.bearer(scopes=READER)

    published = {"Host": f"{TAILNET_NAME}:{MOVED_HTTPS_PORT}"}
    assert served.rest.get("/v1/runs", bearer, headers=published).status_code == 200

    for host in (
        f"{TAILNET_NAME}:{config.RUNS_HTTPS_PORT}",
        f"other.example.com:{MOVED_HTTPS_PORT}",
        TAILNET_NAME,
    ):
        refused = served.rest.get("/v1/runs", bearer, headers={"Host": host})
        assert refused.status_code == 421, (host, refused.text)
        assert refused.content == b"", refused.content
    origin = {**published, "Origin": f"https://{TAILNET_NAME}:{MOVED_HTTPS_PORT}"}
    assert served.rest.get("/v1/runs", bearer, headers=origin).status_code == 200
    foreign = {**published, "Origin": "https://example.com"}
    assert served.rest.get("/v1/runs", bearer, headers=foreign).status_code == 403


def test_a_root_with_no_recorded_tailnet_name_answers_only_the_proxy(
    runs_env: LocalRunsEnv, serve_daemon
) -> None:
    """No recorded name means no name is accepted but the proxy's own."""
    served = serve_daemon(runs_env)
    bearer = served.rest.bearer(scopes=READER)

    assert not (runs_env.state_dir / TAILNET_STATE).exists()
    assert served.rest.get("/v1/runs", bearer).status_code == 200
    refused = served.rest.get(
        "/v1/runs",
        bearer,
        headers={"Host": f"{TAILNET_NAME}:{config.RUNS_HTTPS_PORT}"},
    )
    assert refused.status_code == 421, refused.text


def test_daemon_listens_on_no_tcp_port(runs_env: LocalRunsEnv, serve_daemon) -> None:
    """The service has one door, and it is not a port (O1).

    The reserved port is read back from the daemon's own descriptors, so this
    fails if anything ever binds a loopback listener in the daemon.
    """
    served = serve_daemon(runs_env)
    bearer = served.rest.bearer(scopes=READER)

    answered = served.rest.get("/v1/runs", bearer)
    assert answered.status_code == 200, answered.text

    held = _socket_inodes(served.daemon.proc.pid)
    assert held, "the daemon holds no socket at all"
    assert held & _listening_tcp_inodes() == set(), (
        "the run daemon holds a listening TCP socket"
    )


def test_daemon_refuses_an_unsafe_socket_path(runs_env: LocalRunsEnv, run_daemon):
    """A path the daemon did not make is refused, and nothing is bound."""
    state = runs_env.state_dir
    state.mkdir(mode=0o700, exist_ok=True)
    elsewhere = runs_env.local_root / "elsewhere.sock"
    planted = state / HTTP_SOCKET
    planted.symlink_to(elsewhere)

    daemon = run_daemon(runs_env.local_root, runs_env.config_path, expect_ready=False)
    assert daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == 1, daemon.output()

    assert daemon.notified == [], daemon.output()
    assert json.loads(daemon.stdout())["error"] == "socket_unavailable", daemon.output()
    # The link is still a link, and nothing was made at its target.
    assert planted.is_symlink() and not elsewhere.exists()


def test_the_bind_refuses_a_path_or_a_parent_it_did_not_make(tmp_path: Path) -> None:
    """The three refusals the daemon's bind makes, and the one case it fixes.

    A stale socket is the daemon's own, left by a crash, so it is unlinked and
    bound again. A regular file, and a directory anyone else can reach, are
    not, and neither leaves a socket behind.
    """
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    layout = RunsLayout.local(root)
    try:
        (root / "state").mkdir(mode=0o700)
        path = layout.http_socket

        first = daemon_mod.bind_http_socket(layout)
        first.close()
        assert path.is_socket()
        # A crash leaves the socket behind; the next start takes the path back.
        second = daemon_mod.bind_http_socket(layout)
        second.close()
        assert path.is_socket()

        path.unlink()
        path.write_text("not a socket\n", encoding="utf-8")
        with pytest.raises(RunError) as refused:
            daemon_mod.bind_http_socket(layout)
        assert refused.value.code == "socket_unavailable"
        assert path.read_text(encoding="utf-8") == "not a socket\n"

        path.unlink()
        path.parent.chmod(0o755)
        with pytest.raises(RunError) as unsafe:
            daemon_mod.bind_http_socket(layout)
        assert unsafe.value.code == "socket_unavailable"
        assert not path.exists()
    finally:
        (root / "state").chmod(0o700)
        layout.close()


def test_ready_comes_after_recovery_and_after_the_socket_accepts(
    runs_env: LocalRunsEnv, run_daemon, rest_client, tmp_path: Path
) -> None:
    """READY=1 means both: the runs are settled and the socket answers.

    The second daemon is held inside the settle of the run the first one left,
    so "during recovery" is a state a test can read: there is no socket to
    connect to and no readiness yet. The read after the release is the first
    thing that happens once readiness arrives, with no retry, and it already
    reports the ending recovery wrote.
    """
    _seed_hold_scratch_repo(runs_env)
    first = run_daemon(runs_env.local_root, runs_env.config_path)
    assert first.notify == "READY=1", first.output()
    run_id = _start_background_run(runs_env, "SYNTHETIC-DAEMON-HTTP-RECOVERY")
    pids = _wait_for_hold_ready(runs_env, run_id)
    _wait_for_run_state(runs_env, run_id, RUNNING)
    _crash(first)
    _kill_leftover_group(pids)
    assert _wait_group_gone(pids, timeout=CLI_TIMEOUT_SECONDS) == []
    rest = rest_client(runs_env)
    bearer = rest.bearer("recovery-client", scopes=READER)
    # A crash unlinks nothing, so the path the dead daemon bound is still
    # there. Nothing accepts on it, which is what a client finds.
    assert rest.socket_path.is_socket()
    with pytest.raises(httpx.ConnectError):
        rest.get(f"/v1/runs/{run_id}", bearer)

    observer = tmp_path / "hold-recovery.jsonl"
    release = tmp_path / "release-recovery"
    second = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("hold_after_recovery_audit", observer, release),
        expect_ready=False,
    )
    try:
        _wait_for_observer_line(
            observer, {"fault": "hold_after_recovery_audit", "run_id": run_id}
        )
        # Recovery is mid-settle: no readiness, and nothing accepting.
        assert second.read_notify(0.2) is None, second.output()
        with pytest.raises(httpx.ConnectError):
            rest.get(f"/v1/runs/{run_id}", bearer)
    finally:
        release.write_text("go\n", encoding="utf-8")
    second.wait_for_notify("READY=1")

    shown = rest.get(f"/v1/runs/{run_id}", bearer)
    assert shown.status_code == 200, shown.text
    assert shown.json()["state"] == "interrupted", shown.text
    assert shown.json()["resumable"] is True, shown.text


def test_the_daemon_stops_when_its_service_thread_does(
    runs_env: LocalRunsEnv, run_daemon, rest_client, tmp_path: Path
) -> None:
    """A daemon whose service stopped answering stops too.

    Nothing of the service is left once its thread ends, and a daemon that
    kept claiming runs would own them with no remote door and no failure for
    the unit to restart. It exits instead, and the next start settles what it
    held (invariant 5).
    """
    observer = tmp_path / "http-thread.jsonl"
    rest = rest_client(runs_env)
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("http_thread_dies", observer),
    )
    assert daemon.notify == "READY=1", daemon.output()
    assert [line.get("fault") for line in _observer_lines(observer)] == [
        "http_thread_dies"
    ]

    assert daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == 1, daemon.output()

    assert json.loads(daemon.stdout())["error"] == "socket_unavailable", daemon.output()
    assert not rest.socket_path.exists(), rest.socket_path


def test_shutdown_closes_open_streams_before_runs_settle(
    runs_env: LocalRunsEnv, serve_daemon
) -> None:
    """A stop closes every stream, then settles what the daemon owned.

    The run's own ending is committed after the stream closed, so the client
    reads the close and never the ending: that order is what keeps a stop from
    waiting on a response that never ends.
    """
    _seed_gate(runs_env)
    served = serve_daemon(runs_env)
    bearer = served.rest.bearer(scopes=READER)
    run_id = _gated_run(runs_env)

    with _stream(served.rest, run_id, bearer, timeout=CLIENT_TIMEOUT_SECONDS) as stream:
        opened = stream.until(lambda frame: frame.event == "run.started")
        os.kill(served.daemon.proc.pid, signal.SIGTERM)
        closed = stream.until_end()

    frames = opened + closed
    assert frames[-1].event == END_EVENT, frames[-1]
    assert frames[-1].data == {"reason": REASON_SHUTTING_DOWN}, frames[-1]
    assert not any(frame.event == "run.finished" for frame in frames), frames

    assert served.daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == 0, (
        served.daemon.output()
    )
    served.daemon.wait_for_notify("STOPPING=1")
    # The ending the stream never carried is in the run's own history.
    payload = _show(runs_env, run_id)
    assert payload["state"] == "interrupted", payload
    events = payload["events"]
    assert isinstance(events, list) and events[-1]["type"] == "run.finished", events
    assert not served.rest.socket_path.exists()


@pytest.mark.parametrize("fault", ["linked_tokens", "open_tokens"])
def test_http_gate_refuses_bearer_when_token_directory_is_linked_or_open(
    runs_env: LocalRunsEnv, serve_daemon, tmp_path: Path, fault: str
) -> None:
    served = serve_daemon(runs_env)
    bearer = served.rest.bearer("gate-dir-check", scopes=READER)
    assert served.rest.get("/v1/runs", bearer).status_code == 200

    tokens_dir = runs_env.local_root / "state" / "runs-tokens"
    elsewhere = tmp_path / "elsewhere-tokens"
    try:
        if fault == "linked_tokens":
            os.rename(tokens_dir, elsewhere)
            elsewhere.chmod(0o700)
            tokens_dir.symlink_to(elsewhere)
        else:
            tokens_dir.chmod(0o750)

        refused = served.rest.get("/v1/runs", bearer)
        assert refused.status_code == 401, refused.text
    finally:
        if fault == "linked_tokens":
            if tokens_dir.is_symlink():
                tokens_dir.unlink()
            if elsewhere.exists() and not tokens_dir.exists():
                os.rename(elsewhere, tokens_dir)
        elif tokens_dir.is_dir():
            tokens_dir.chmod(0o700)

    restored = served.rest.get("/v1/runs", bearer)
    assert restored.status_code == 200, restored.text


def test_open_stream_closes_when_token_directory_becomes_open(
    runs_env: LocalRunsEnv, serve_daemon
) -> None:
    from test_runs_sse_e2e import REASON_REVOKED

    _seed_gate(runs_env)
    served = serve_daemon(runs_env)
    bearer = served.rest.bearer("stream-dir-check", scopes=READER)
    run_id = _gated_run(runs_env)
    tokens_dir = runs_env.local_root / "state" / "runs-tokens"

    try:
        with _stream(
            served.rest, run_id, bearer, timeout=CLIENT_TIMEOUT_SECONDS
        ) as stream:
            stream.until(lambda frame: frame.event == "run.started")
            tokens_dir.chmod(0o750)
            closed = stream.until_end()
    finally:
        if tokens_dir.is_dir():
            tokens_dir.chmod(0o700)
        _release_turn(runs_env, run_id)

    assert closed[-1].event == END_EVENT, closed[-1]
    assert closed[-1].data == {"reason": REASON_REVOKED}, closed[-1]

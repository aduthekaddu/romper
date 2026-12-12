"""What a sandboxed worker reaches through its egress helper, and what it does
not.

A worker's sandbox has its own network namespace, so its only way out is the
helper romper starts beside it in the host's namespace. These tests give a
local root that helper and read back what one worker could reach: the outward
listener of the machine the tests run on, and nothing that lives inside the
namespace it left behind. The firewall rules that narrow the way out further
belong to a host, and C12's Level 3 proves those.

They need Linux, the sandbox binary of `tests/test_runs_sandbox_e2e.py`, and
the helper, at the path a romper host installs it at, because Ubuntu's own
AppArmor profile grants that path alone the user namespaces the helper needs.
Without the helper they skip by name; CI installs the package and sets
`ROMPER_REQUIRE_EGRESS=1`, which makes them fail there instead.
"""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _runs_egress_stubs import v4
from conftest import RunDaemon
from test_runs_core_e2e import (
    LocalRunsEnv,
    _fault_launcher,
    _observer_lines,
    _start_background_run,
)
from test_runs_private_home_e2e import _files_holding, _worker_dirs
from test_runs_queue_e2e import (
    P2,
    _finished,
    _gated_run,
    _queue,
    _seed_gate,
    _settled,
    _shown,
    _turn_states,
    _worktree,
)
from test_runs_sandbox_e2e import (
    WRITABLE_MOUNTS,
    _abstract_listener,
    _accepted,
    _completed_run,
    _host_ipv4,
    _loopback_listener,
    _probe_report,
    _seed_probe_marker,
)

from romper.runs import SandboxConfig, SandboxEgress, launcher
from romper.runs._codex_fixture import INTERRUPTS_LOG_FILE as INTERRUPTS_LOG
from romper.runs._netns_launcher import EX_UNAVAILABLE
from romper.runs.adapters.codex import CANCEL_GRACE_SECONDS
from romper.runs.egress import EgressWatch, WorkerEgress
from romper.runs.layout import HOST_EGRESS_HELPER

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

# Whether a machine without the helper fails instead of skipping. CI sets it.
# The helper itself is the one a host installs; a machine that keeps it
# somewhere else names that path in ROMPER_TEST_EGRESS.
EGRESS_BINARY_ENV = "ROMPER_TEST_EGRESS"
REQUIRE_EGRESS_ENV = "ROMPER_REQUIRE_EGRESS"
# The resolver a worker of these tests is given. Nothing here resolves a name:
# every target is an address, so what this proves is the file the worker reads.
TEST_RESOLVER = v4(1, 1, 1, 1)
RENDERED_RESOLV_CONF = f"nameserver {TEST_RESOLVER}\noptions timeout:2 attempts:2\n"
# A helper that exits at once instead of configuring the namespace. The
# launch has to fail, and the worker has to stay unreleased.
FAILING_HELPER = Path("/bin/true")
# How long a helper may take to go after the launch that started it. It holds
# the read end of a pipe, so the kernel ends it as the pipe closes.
HELPER_EXIT_GRACE_SECONDS = 10.0
# A worker that says it is running and then waits to be told to stop, so a
# test can read the helper beside it while it lives.
WAIT_SCRIPT = """\
import sys

sys.stdout.write("ready\\n")
sys.stdout.flush()
sys.stdin.readline()
"""
# A worker that records in its own home that it ran at all.
WORKER_RAN_MARKER = "worker-ran.txt"
MARKER_SCRIPT = f"""\
import os
from pathlib import Path

Path(os.environ["HOME"], {WORKER_RAN_MARKER!r}).write_text("ran\\n")
"""


def _egress_unavailable() -> str | None:
    """Why this machine cannot carry a worker's traffic out, or None."""
    if sys.platform != "linux":
        return "the egress helper needs Linux network namespaces"
    helper = _egress_helper()
    if not helper.is_file() or not os.access(helper, os.X_OK):
        return f"{helper} is not an executable file, so no helper can be run"
    return None


def _egress_helper() -> Path:
    return Path(os.environ.get(EGRESS_BINARY_ENV) or HOST_EGRESS_HELPER)


@pytest.fixture(scope="session")
def egress_binary() -> Path:
    """The egress helper, or the one named skip these tests take without it."""
    reason = _egress_unavailable()
    if reason is not None:
        if os.environ.get(REQUIRE_EGRESS_ENV) == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return _egress_helper()


def _add_egress_config(
    runs_env: LocalRunsEnv, bwrap: Path, helper: Path, resolver: str = TEST_RESOLVER
) -> None:
    """Add the local-only `[runs.sandbox]` table with a way out, so every
    worker of this root runs inside that binary with that helper beside it."""
    with runs_env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(
            f"\n[runs.sandbox]\nbwrap = {json.dumps(str(bwrap))}\n"
            f"egress = {json.dumps(str(helper))}\n"
            f"resolver = {json.dumps(resolver)}\n"
        )


def _start_egress_daemon(
    runs_env: LocalRunsEnv,
    bwrap: Path,
    helper: Path,
    run_daemon,
    *,
    resolver: str = TEST_RESOLVER,
    run_under: list[str] | None = None,
) -> RunDaemon:
    _add_egress_config(runs_env, bwrap, helper, resolver)
    daemon = run_daemon(
        runs_env.local_root, runs_env.config_path, launcher=run_under or ()
    )
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


@pytest.fixture
def egress_runs_env(
    unserved_runs_env: LocalRunsEnv,
    sandbox_binary: Path,
    egress_binary: Path,
    run_daemon,
) -> LocalRunsEnv:
    """A local root whose daemon runs every worker inside the sandbox with the
    egress helper beside it."""
    _start_egress_daemon(unserved_runs_env, sandbox_binary, egress_binary, run_daemon)
    return unserved_runs_env


def _outward_listener() -> tuple[socket.socket, str, int]:
    """A listener on this machine's own non-loopback address: the one endpoint
    a worker's way out is meant to reach. Its address belongs to the host's
    network namespace, so a sandbox without a helper cannot reach it at all."""
    address = _host_ipv4()
    if address is None:
        pytest.skip("this machine has no non-loopback IPv4 address to reach")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((address, 0))
    sock.listen(2)
    sock.setblocking(False)
    return sock, address, sock.getsockname()[1]


def test_egress_reaches_out_while_loopback_and_abstract_sockets_stay_closed(
    egress_runs_env: LocalRunsEnv,
) -> None:
    """The helper carries a worker's traffic to an address of the host's own
    namespace, and carries nothing back into the namespace the worker left: a
    loopback listener and an abstract socket of that host stay out of reach,
    and neither sees a connection."""
    runs_env = egress_runs_env
    abstract_name = f"romper-egress-{runs_env.base_sha[:12]}"
    abstract = _abstract_listener(abstract_name)
    loopback, loopback_port = _loopback_listener()
    outward, outward_address, outward_port = _outward_listener()
    try:
        _seed_probe_marker(
            runs_env,
            [
                {
                    "name": "outward",
                    "kind": "tcp",
                    "address": outward_address,
                    "port": outward_port,
                },
                {
                    "name": "loopback",
                    "kind": "tcp",
                    "address": "127.0.0.1",
                    "port": loopback_port,
                },
                {"name": "abstract", "kind": "abstract", "address": abstract_name},
            ],
        )

        run_id = _completed_run(runs_env, "SYNTHETIC-EGRESS-REACHES-OUT")

        assert _probe_report(runs_env, run_id) == {
            "outward": "connected",
            "loopback": "ECONNREFUSED",
            "abstract": "ECONNREFUSED",
        }
        assert _accepted(outward) == 1
        assert _accepted(loopback) == 0
        assert _accepted(abstract) == 0
    finally:
        abstract.close()
        loopback.close()
        outward.close()


def _reap(proc: subprocess.Popen[bytes]) -> None:
    """Leave nothing of a launcher-level worker behind. Each process is named
    by its own id: the launcher is its group's leader, so its group is the
    worker, the sandbox and the helper and nothing else."""
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=HELPER_EXIT_GRACE_SECONDS)
    for stream in (proc.stdin, proc.stdout):
        if stream is not None:
            stream.close()


def _helper_pids(helper: Path) -> list[int]:
    """Every live process of this helper, read from /proc.

    These tests run inside a pid namespace of their own on the development
    host, so this sees the test's own processes and nothing of the machine.
    A process is matched by the executable it runs, never by a pattern over
    its command line.
    """
    target = helper.resolve()
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if Path(os.readlink(entry / "exe")).resolve() == target:
                found.append(int(entry.name))
        except OSError:
            continue
    return found


def _wait_until_gone(pids: list[int], helper: Path) -> list[int]:
    """The helper processes still alive after the grace, which is none when
    the helper ends with the launch that started it."""
    deadline = time.monotonic() + HELPER_EXIT_GRACE_SECONDS
    while time.monotonic() < deadline:
        left = [pid for pid in _helper_pids(helper) if pid in pids]
        if not left:
            return []
        time.sleep(0.05)
    return [pid for pid in _helper_pids(helper) if pid in pids]


def _way_out(bwrap: Path, helper: Path) -> WorkerEgress:
    """The way out a local root's config gives one worker, built the way the
    run daemon builds it."""
    watch = EgressWatch(
        sandbox=SandboxConfig(
            bwrap=bwrap, egress=SandboxEgress(helper=helper, resolver=TEST_RESOLVER)
        )
    )
    way_out = watch.worker(watch.check())
    assert way_out is not None
    return way_out


def _started_worker(
    tmp_path: Path, bwrap: Path, helper: Path, script_text: str
) -> tuple[subprocess.Popen[bytes], Path, int]:
    """One worker started through the launcher with a way out, its home, and
    the lock descriptor the caller still has to close."""
    worktree, home, script, lock_fd = _worker_dirs(tmp_path, script_text)
    proc = launcher.start_worker(
        script=script,
        worktree=worktree,
        home_dir=home,
        lock_fd=lock_fd,
        sandbox=launcher.local_launch(
            SandboxConfig(bwrap=bwrap), _way_out(bwrap, helper)
        ),
    )
    return proc, home, lock_fd


def test_sandbox_resolver_is_rendered_from_the_plan(
    egress_runs_env: LocalRunsEnv,
) -> None:
    """A worker's `/etc/resolv.conf` is the file romper rendered from the way
    out this root configured: the resolver, the two-try options, and no search
    line, so a short name the host's own resolver would complete resolves to
    nothing. It is bound from memory, so no file of this root holds it."""
    runs_env = egress_runs_env
    _seed_probe_marker(
        runs_env, [{"name": "resolv", "kind": "text", "path": "/etc/resolv.conf"}]
    )

    run_id = _completed_run(runs_env, "SYNTHETIC-EGRESS-RESOLVER")

    assert _probe_report(runs_env, run_id) == {"resolv": RENDERED_RESOLV_CONF}
    assert "search" not in RENDERED_RESOLV_CONF
    assert _files_holding(runs_env.local_root, RENDERED_RESOLV_CONF.encode()) == set()


def test_a_worker_with_a_way_out_writes_nowhere_but_the_four_mounts(
    egress_runs_env: LocalRunsEnv,
) -> None:
    """A way out mounts two things under `/etc`, so a worker with one has that
    directory where a worker without one has nothing. It is no part of the
    writable set B12 names, so nothing can be added to it, to the directory
    the certificates are under, or to the certificates themselves. The mode of
    neither directory is what refuses the write: bubblewrap made both, which
    makes them the worker's own, so each mode is widened first. A way out adds
    no writable mount either, so the whole set is the same four as without
    one."""
    runs_env = egress_runs_env
    _seed_probe_marker(
        runs_env,
        [
            {"name": "chmod-etc", "kind": "chmod", "path": "/etc"},
            {"name": "etc", "kind": "write", "path": "/etc/romper-egress-write"},
            {"name": "chmod-ssl", "kind": "chmod", "path": "/etc/ssl"},
            {"name": "ssl", "kind": "write", "path": "/etc/ssl/romper-egress-write"},
            {
                "name": "certs",
                "kind": "write",
                "path": "/etc/ssl/certs/romper-egress-write",
            },
            {"name": "root", "kind": "write", "path": "/romper-egress-write"},
            {"name": "writable", "kind": "writable"},
        ],
    )

    run_id = _completed_run(runs_env, "SYNTHETIC-EGRESS-ETC-READ-ONLY")

    assert _probe_report(runs_env, run_id) == {
        "chmod-etc": "EROFS",
        "etc": "EROFS",
        "chmod-ssl": "EROFS",
        "ssl": "EROFS",
        "certs": "EROFS",
        "root": "EROFS",
        "writable": " ".join(WRITABLE_MOUNTS),
    }


def test_egress_helper_ends_with_the_worker(
    sandbox_binary: Path, egress_binary: Path, tmp_path: Path
) -> None:
    """The helper's lifetime is the launch's. It holds the read end of a pipe
    the launcher owns, so the worker's own exit ends it, with no pid file and
    nothing to sweep."""
    proc, _, lock_fd = _started_worker(
        tmp_path, sandbox_binary, egress_binary, WAIT_SCRIPT
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline() == b"ready\n", "the worker never ran"
        running = _helper_pids(egress_binary)
        assert running, "no helper was started beside the worker"

        proc.stdin.write(b"\n")
        proc.stdin.flush()
        assert proc.wait(timeout=HELPER_EXIT_GRACE_SECONDS) == 0
        assert _wait_until_gone(running, egress_binary) == []
    finally:
        os.close(lock_fd)
        _reap(proc)


def test_egress_helper_ends_when_its_launcher_is_killed(
    sandbox_binary: Path, egress_binary: Path, tmp_path: Path
) -> None:
    """A launcher that is killed outright takes the helper with it: nothing
    it closes on the way out is what ends the helper, so a worker's way out
    cannot outlive the launch even when the launch is never cleaned up."""
    proc, _, lock_fd = _started_worker(
        tmp_path, sandbox_binary, egress_binary, WAIT_SCRIPT
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline() == b"ready\n", "the worker never ran"
        running = _helper_pids(egress_binary)
        assert running, "no helper was started beside the worker"

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=HELPER_EXIT_GRACE_SECONDS)
        assert _wait_until_gone(running, egress_binary) == []
    finally:
        os.close(lock_fd)
        _reap(proc)


def test_a_helper_that_fails_never_lets_the_worker_run(
    sandbox_binary: Path, tmp_path: Path
) -> None:
    """A helper that exits instead of configuring the namespace fails the
    launch, and the worker never runs at all. bubblewrap takes the end of the
    launcher's block pipe as its release, so the launcher kills the sandbox
    before it closes anything: a worker with no way out is never let go."""
    proc, home, lock_fd = _started_worker(
        tmp_path, sandbox_binary, FAILING_HELPER, MARKER_SCRIPT
    )
    try:
        out, _ = proc.communicate(timeout=HELPER_EXIT_GRACE_SECONDS)
    finally:
        os.close(lock_fd)
        _reap(proc)

    assert proc.returncode == EX_UNAVAILABLE, (proc.returncode, out)
    assert not (home / WORKER_RAN_MARKER).exists(), "the worker ran with no way out"


def test_plan_change_during_a_turn_fails_it_at_once(
    unserved_runs_env: LocalRunsEnv,
    sandbox_binary: Path,
    egress_binary: Path,
    run_daemon,
    tmp_path: Path,
) -> None:
    """While a worker runs, the daemon keeps asking whether the rules that
    judge its traffic still enforce the plan this root has. A difference ends
    the turn there: no interrupt is sent, so none of the grace a cancelled
    turn gets is spent, the turn queued behind it is stopped for the same
    reason, and the next launch is refused rather than started."""
    runs_env = unserved_runs_env
    observer = tmp_path / "plan-change.jsonl"
    changed = tmp_path / "plan-changed"
    _seed_gate(runs_env)
    _start_egress_daemon(
        runs_env,
        sandbox_binary,
        egress_binary,
        run_daemon,
        run_under=_fault_launcher("plan_changes_mid_turn", observer, changed),
    )
    run_id = _gated_run(runs_env)
    _queue(runs_env, run_id, P2, 2)

    # The control: the plan is read over and over while the turn is held, and
    # a turn whose rules still enforce it keeps running.
    assert _observer_lines(observer) == [
        {"fault": "plan_changes_mid_turn", "stale": False}
    ]
    assert _shown(runs_env, run_id)["state"] == "running"

    changed.write_text("the host gained a route\n", encoding="utf-8")
    started = time.monotonic()
    settled = _settled(runs_env, run_id)
    spent = time.monotonic() - started

    assert (settled["state"], _finished(runs_env, run_id)["reason"]) == (
        "failed",
        "egress_stale",
    )
    assert _turn_states(_shown(runs_env, run_id)) == [
        (1, "failed", "egress_stale"),
        (2, "stopped", "egress_stale"),
    ]
    assert spent < CANCEL_GRACE_SECONDS, "the turn waited out a cancel grace"
    assert not (_worktree(runs_env, run_id) / INTERRUPTS_LOG).exists(), (
        "the worker was asked to end the turn instead of being stopped"
    )
    assert _observer_lines(observer)[-1] == {
        "fault": "plan_changes_mid_turn",
        "stale": True,
    }

    # A root whose rules do not enforce its plan starts no new worker either.
    refused = _start_background_run(runs_env, "SYNTHETIC-EGRESS-AFTER-CHANGE")
    assert _settled(runs_env, refused)["state"] == "failed"
    assert _finished(runs_env, refused)["reason"] == "egress_stale"
    assert not (runs_env.state_dir / "runs" / refused).exists()

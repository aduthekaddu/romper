"""The worker inside bubblewrap: no host network, nothing outside its worktree.

The fixture's probe mode is what these tests read. A marker file in the
checkout lists targets, the fixture tries each one and writes the errno name it
got into a result file, and that file is part of the run's snapshot. The
control test runs the same probe with no sandbox, so a probe that can never
reach anything cannot pass for isolation.
"""

import fcntl
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, RunDaemon
from test_runs_core_e2e import (
    FIXTURE_TURNS_FILE,
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _create_args,
    _fixture_observer_launcher,
    _git_store,
    _observer_lines,
    _run_git,
    _run_git_bytes,
    _run_id_args,
    _seed_hold_scratch_repo,
    _wait_for_hold_ready,
)

from romper.runs import launcher
from romper.runs.egress import WorkerEgress

pytest_plugins = ["test_runs_core_e2e"]

PROBE_MARKER = "fixture-probe.json"
PROBE_REPORT = "fixture-probe-result.json"
# The whole writable set of a sandbox, in the order a writable probe sorts it:
# shared memory, the run's home, the private Codex home, the temporary
# directory and the run's checkout. A worker with a way out has the same set
# as one without.
WRITABLE_MOUNTS = ("/dev/shm", "/home/run", "/run/codex", "/tmp", "/work")
# The sandbox binary these tests run workers inside, and whether a host that
# cannot run it fails instead of skipping. CI sets both.
SANDBOX_BINARY_ENV = "ROMPER_TEST_BWRAP"
REQUIRE_SANDBOX_ENV = "ROMPER_REQUIRE_BWRAP"
SENTINEL_TEXT = "SYNTHETIC-SANDBOX-SENTINEL-UNREACHABLE\n"
# Every option a run's sandbox binary must list, as bubblewrap's help spells
# them. --file-label is listed as real bubblewrap lists it, so a help without
# --file still holds that text.
COMPLETE_HELP = (
    "--bind-fd FD DEST",
    "--disable-userns",
    "--unshare-net",
    "--file FD DEST",
    "--file-label LABEL",
    "--perms OCTAL",
    "--symlink SRC DEST",
    "--ro-bind-data FD DEST",
)
DRAIN_TIMEOUT_SECONDS = 15.0


def _sandbox_unavailable() -> str | None:
    """Why this host cannot run a worker in the sandbox, or None when it can."""
    if sys.platform != "linux":
        return "the run sandbox needs Linux user namespaces, and this is not Linux"
    configured = os.environ.get(SANDBOX_BINARY_ENV)
    if not configured:
        return f"{SANDBOX_BINARY_ENV} is unset, so this host names no sandbox binary"
    binary = Path(configured)
    if not binary.is_file() or binary.is_symlink() or not os.access(binary, os.X_OK):
        return f"{SANDBOX_BINARY_ENV} does not name an executable file: {binary}"
    probe = subprocess.run(
        [str(binary), "--unshare-user", "--unshare-net", "--ro-bind", "/", "/", "true"],
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
    )
    if probe.returncode != 0:
        return (
            f"{binary} cannot create a user namespace on this host: "
            f"rc={probe.returncode} {probe.stderr.strip()}"
        )
    return None


@pytest.fixture(scope="session")
def sandbox_binary() -> Path:
    """The sandbox binary, or the one named skip these tests take without it."""
    reason = _sandbox_unavailable()
    if reason is not None:
        if os.environ.get(REQUIRE_SANDBOX_ENV) == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return Path(os.environ[SANDBOX_BINARY_ENV])


def _add_sandbox_config(runs_env: LocalRunsEnv, bwrap: Path) -> None:
    """Add the local-only [runs.sandbox] table, so the daemon that reads this
    config runs every worker of the root inside that binary."""
    with runs_env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n[runs.sandbox]\nbwrap = {json.dumps(str(bwrap))}\n")


def _start_sandbox_daemon(
    runs_env: LocalRunsEnv,
    bwrap: Path,
    run_daemon,
    *,
    run_under: list[str] | None = None,
) -> RunDaemon:
    _add_sandbox_config(runs_env, bwrap)
    daemon = run_daemon(
        runs_env.local_root, runs_env.config_path, launcher=run_under or ()
    )
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


@pytest.fixture
def sandbox_runs_env(
    unserved_runs_env: LocalRunsEnv, sandbox_binary: Path, run_daemon
) -> LocalRunsEnv:
    """A local root whose daemon runs every worker inside the sandbox."""
    _start_sandbox_daemon(unserved_runs_env, sandbox_binary, run_daemon)
    return unserved_runs_env


def _seed_probe_marker(runs_env: LocalRunsEnv, targets: list[dict[str, object]]) -> str:
    """Commit the probe marker into the approved repository, so the worker
    checkout holds it and the fixture probes those targets."""
    marker = runs_env.scratch_repo / PROBE_MARKER
    marker.write_text(
        json.dumps({"targets": targets}, sort_keys=True) + "\n", encoding="utf-8"
    )
    _run_git(runs_env.scratch_repo, "add", PROBE_MARKER, ceiling=runs_env.local_root)
    _run_git(
        runs_env.scratch_repo,
        "commit",
        "--quiet",
        "-m",
        "Seed fixture probe marker",
        ceiling=runs_env.local_root,
    )
    return _run_git(
        runs_env.scratch_repo, "rev-parse", "HEAD", ceiling=runs_env.local_root
    ).stdout.strip()


def _abstract_listener(name: str) -> socket.socket:
    """A listening socket on an abstract address, which belongs to the network
    namespace it was bound in."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind("\0" + name)
    sock.listen(2)
    sock.setblocking(False)
    return sock


def _loopback_listener() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(2)
    sock.setblocking(False)
    return sock, sock.getsockname()[1]


def _accepted(sock: socket.socket) -> int:
    """How many connections this listener can accept now. A connection the
    kernel put on the backlog is still there to accept after the run."""
    count = 0
    while True:
        try:
            connection, _ = sock.accept()
        except OSError:
            return count
        connection.close()
        count += 1


def _probe_report(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    """The report the worker wrote, read from the run's snapshot rather than
    from the checkout, so only a verified snapshot can satisfy it."""
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    revision = _git_store(
        runs_env, snapshots_git, "rev-parse", "refs/romper/latest"
    ).strip()
    snapshot_files = _git_store(
        runs_env, snapshots_git, "ls-tree", "--name-only", "-r", revision
    ).splitlines()
    assert PROBE_REPORT in snapshot_files, snapshot_files
    raw = _run_git_bytes(
        runs_env.local_root,
        "--git-dir",
        str(snapshots_git),
        "cat-file",
        "blob",
        f"{revision}:{PROBE_REPORT}",
        ceiling=runs_env.local_root,
    )
    report = json.loads(raw)
    assert isinstance(report, dict), report
    return report


def test_probe_reaches_host_endpoints_without_sandbox(runs_env: LocalRunsEnv) -> None:
    """The control for every isolation test here: with no sandbox the worker
    shares the host network namespace, so the probe connects to an abstract
    socket and to a loopback listener, and each listener sees its connection."""
    abstract_name = f"romper-test-{runs_env.base_sha[:12]}"
    abstract = _abstract_listener(abstract_name)
    loopback, port = _loopback_listener()
    try:
        _seed_probe_marker(
            runs_env,
            [
                {"name": "abstract", "kind": "abstract", "address": abstract_name},
                {
                    "name": "loopback",
                    "kind": "tcp",
                    "address": "127.0.0.1",
                    "port": port,
                },
            ],
        )

        result, payload = _cli_payload(
            runs_env, _create_args(runs_env, "SYNTHETIC-PROBE-CONTROL", "--wait")
        )

        assert result.returncode == 0, _cli_output(result)
        assert payload.get("state") == "completed", payload
        assert payload.get("snapshot_status") == "verified", payload
        run_id = payload.get("run_id")
        assert isinstance(run_id, str) and run_id, payload
        assert _probe_report(runs_env, run_id) == {
            "abstract": "connected",
            "loopback": "connected",
        }
        assert _accepted(abstract) == 1
        assert _accepted(loopback) == 1
    finally:
        abstract.close()
        loopback.close()


def _host_ipv4() -> str | None:
    """This host's own non-loopback IPv4 address, from the route to a
    documentation address. A connectionless socket sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))
        except OSError:
            return None
        address = sock.getsockname()[0]
    return (
        None if not isinstance(address, str) or address.startswith("127.") else address
    )


def _read_targets(
    runs_env: LocalRunsEnv, sentinel: Path, run_dir: Path
) -> list[dict[str, object]]:
    """Every path outside the worker's own checkout that a run of this root
    holds: the approved repository, a file elsewhere under the local root, the
    test user's home, and an earlier run's snapshot store, database and audit
    log."""
    return [
        {
            "name": "repo",
            "kind": "read",
            "path": str(runs_env.scratch_repo / "README.md"),
        },
        {"name": "sentinel", "kind": "read", "path": str(sentinel)},
        {"name": "home", "kind": "read", "path": str(Path.home())},
        {
            "name": "snapshots",
            "kind": "read",
            "path": str(run_dir / "snapshots.git" / "HEAD"),
        },
        {
            "name": "database",
            "kind": "read",
            "path": str(runs_env.state_dir / "runs.sqlite3"),
        },
        {"name": "audit", "kind": "read", "path": str(runs_env.audit_log)},
    ]


def _write_sentinel(runs_env: LocalRunsEnv) -> Path:
    sentinel_dir = runs_env.local_root / "sentinel"
    sentinel_dir.mkdir(mode=0o700)
    sentinel = sentinel_dir / "sentinel.txt"
    sentinel.write_text(SENTINEL_TEXT, encoding="utf-8")
    sentinel.chmod(0o600)
    return sentinel


def _completed_run(runs_env: LocalRunsEnv, prompt: str) -> str:
    result, payload = _cli_payload(runs_env, _create_args(runs_env, prompt, "--wait"))
    assert result.returncode == 0, _cli_output(result)
    assert payload.get("state") == "completed", payload
    assert payload.get("snapshot_status") == "verified", payload
    run_id = payload.get("run_id")
    assert isinstance(run_id, str) and run_id, payload
    return run_id


def _snapshot_bytes(runs_env: LocalRunsEnv, snapshots_git: Path) -> bytes:
    """Every object in a run's snapshot store, so a test can look for text
    that must never have been captured."""
    return _run_git_bytes(
        runs_env.local_root,
        "--git-dir",
        str(snapshots_git),
        "cat-file",
        "--batch-all-objects",
        "--batch",
        ceiling=runs_env.local_root,
    )


def test_probe_reads_paths_outside_the_worktree_without_sandbox(
    runs_env: LocalRunsEnv,
) -> None:
    """The control for the isolation tests below: with no sandbox the worker
    opens every one of those paths, so a refusal there is the sandbox's work."""
    sentinel = _write_sentinel(runs_env)
    first_run = _completed_run(runs_env, "SYNTHETIC-READ-CONTROL-FIRST")
    run_dir = runs_env.state_dir / "runs" / first_run
    _seed_probe_marker(runs_env, _read_targets(runs_env, sentinel, run_dir))

    run_id = _completed_run(runs_env, "SYNTHETIC-READ-CONTROL")

    assert _probe_report(runs_env, run_id) == {
        "repo": "read",
        "sentinel": "read",
        "home": "read",
        "snapshots": "read",
        "database": "read",
        "audit": "read",
    }


def test_probe_reports_what_a_text_target_holds(runs_env: LocalRunsEnv) -> None:
    """A text target reports the file's own bytes, not just that it opened.

    A worker's resolver file is rendered in memory and bound into its sandbox,
    so its contents can be read back no other way, and the egress tests compare
    them with what romper rendered.
    """
    sentinel = _write_sentinel(runs_env)

    _seed_probe_marker(
        runs_env,
        [
            {"name": "text", "kind": "text", "path": str(sentinel)},
            {"name": "open", "kind": "read", "path": str(sentinel)},
            {"name": "missing", "kind": "text", "path": str(sentinel) + ".absent"},
        ],
    )
    run_id = _completed_run(runs_env, "SYNTHETIC-TEXT-PROBE")

    assert _probe_report(runs_env, run_id) == {
        "text": SENTINEL_TEXT,
        "open": "read",
        "missing": "ENOENT",
    }


def test_sandbox_refuses_new_user_namespaces(
    sandbox_runs_env: LocalRunsEnv, sandbox_binary: Path
) -> None:
    # The minimal wrapper supplies CI's AppArmor profile. It leaves the
    # user namespace limit alone so the same command can run outside romper.
    control = subprocess.run(
        [
            str(sandbox_binary),
            "--unshare-user",
            "--ro-bind",
            "/",
            "/",
            "--",
            "/usr/bin/unshare",
            "-U",
            "/usr/bin/true",
        ],
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
    )
    assert control.returncode == 0, control.stderr

    _seed_probe_marker(sandbox_runs_env, [{"name": "userns", "kind": "userns"}])
    run_id = _completed_run(sandbox_runs_env, "SYNTHETIC-SANDBOX-USERNS")

    assert _probe_report(sandbox_runs_env, run_id) == {
        "userns": "exit 1: unshare: unshare failed: No space left on device"
    }


def test_bwrap_worker_has_no_host_network(sandbox_runs_env: LocalRunsEnv) -> None:
    """A sandboxed worker has its own network namespace, so the abstract
    sockets and the listeners of the host it runs on are out of its reach."""
    runs_env = sandbox_runs_env
    abstract_name = f"romper-test-{runs_env.base_sha[:12]}"
    abstract = _abstract_listener(abstract_name)
    loopback, port = _loopback_listener()
    host_address = _host_ipv4()
    try:
        targets = [
            {"name": "abstract", "kind": "abstract", "address": abstract_name},
            {"name": "loopback", "kind": "tcp", "address": "127.0.0.1", "port": port},
        ]
        expected = {"abstract": "ECONNREFUSED", "loopback": "ECONNREFUSED"}
        if host_address is not None:
            targets.append(
                {"name": "host", "kind": "tcp", "address": host_address, "port": port}
            )
            expected["host"] = "ENETUNREACH"
        _seed_probe_marker(runs_env, targets)

        run_id = _completed_run(runs_env, "SYNTHETIC-SANDBOX-NETWORK")

        assert _probe_report(runs_env, run_id) == expected
        assert _accepted(abstract) == 0
        assert _accepted(loopback) == 0
    finally:
        abstract.close()
        loopback.close()


def test_bwrap_worker_cannot_see_outside_its_worktree(
    sandbox_runs_env: LocalRunsEnv,
) -> None:
    """The sandbox mounts the run's own checkout and home and nothing else of
    the root, so every other path of the run store is simply not there."""
    runs_env = sandbox_runs_env
    sentinel = _write_sentinel(runs_env)
    first_run = _completed_run(runs_env, "SYNTHETIC-SANDBOX-READ-FIRST")
    first_dir = runs_env.state_dir / "runs" / first_run
    _seed_probe_marker(runs_env, _read_targets(runs_env, sentinel, first_dir))

    run_id = _completed_run(runs_env, "SYNTHETIC-SANDBOX-READ")

    assert _probe_report(runs_env, run_id) == {
        "repo": "ENOENT",
        "sentinel": "ENOENT",
        "home": "ENOENT",
        "snapshots": "ENOENT",
        "database": "ENOENT",
        "audit": "ENOENT",
    }
    for run in (first_run, run_id):
        snapshots_git = runs_env.state_dir / "runs" / run / "snapshots.git"
        assert SENTINEL_TEXT.encode("utf-8") not in _snapshot_bytes(
            runs_env, snapshots_git
        )
    assert sentinel.read_text(encoding="utf-8") == SENTINEL_TEXT


def test_bwrap_worker_cannot_write_outside_its_worktree(
    sandbox_runs_env: LocalRunsEnv,
) -> None:
    """A sandboxed worker writes into its own checkout and nowhere else: the
    system directories it can read are read-only, and the host paths it cannot
    see stay as they are."""
    runs_env = sandbox_runs_env
    usr_target = Path("/usr/romper-sandbox-write-probe.txt")
    repo_target = runs_env.scratch_repo / "romper-sandbox-write-probe.txt"
    assert not usr_target.exists() and not repo_target.exists()
    _seed_probe_marker(
        runs_env,
        [
            {"name": "usr", "kind": "write", "path": str(usr_target)},
            {"name": "repo", "kind": "write", "path": str(repo_target)},
        ],
    )

    run_id = _completed_run(runs_env, "SYNTHETIC-SANDBOX-WRITE")

    assert _probe_report(runs_env, run_id) == {"usr": "EROFS", "repo": "ENOENT"}
    assert not usr_target.exists() and not usr_target.is_symlink()
    assert not repo_target.exists() and not repo_target.is_symlink()
    # The worker's own edits still land, so the refusals above are not a worker
    # that could write nothing at all.
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    revision = _git_store(
        runs_env, snapshots_git, "rev-parse", "refs/romper/latest"
    ).strip()
    assert _git_store(
        runs_env,
        snapshots_git,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "--name-status",
        "-r",
        revision + "^",
        revision,
    ).splitlines() == [
        "M\tREADME.md",
        "A\tfixture-output.txt",
        f"A\t{PROBE_REPORT}",
        f"A\t{FIXTURE_TURNS_FILE}",
    ]


def test_bwrap_worker_writes_nowhere_but_the_five_mounts(
    sandbox_runs_env: LocalRunsEnv,
) -> None:
    """The writable set of a sandbox is its checkout, its home, its temporary
    directory, its Codex home and its shared memory, and nothing else.
    bubblewrap makes the sandbox root and the directories a mount needs
    itself, and a directory it made is the worker's own, so a mode on one is
    no guard: the worker is asked to widen the mode of `/etc` before it writes
    there, and to write at the root and in each directory bubblewrap made for
    a mount. The last target reports every mount a directory can be made in,
    so a writable mount no target names is caught as well."""
    runs_env = sandbox_runs_env
    _seed_probe_marker(
        runs_env,
        [
            {"name": "chmod-etc", "kind": "chmod", "path": "/etc"},
            {"name": "etc", "kind": "write", "path": "/etc/romper-sandbox-write"},
            {"name": "root", "kind": "write", "path": "/romper-sandbox-write"},
            {"name": "home", "kind": "write", "path": "/home/romper-sandbox-write"},
            {"name": "run", "kind": "write", "path": "/run/romper-sandbox-write"},
            {"name": "opt", "kind": "write", "path": "/opt/romper-sandbox-write"},
            {"name": "dev", "kind": "write", "path": "/dev/romper-sandbox-write"},
            {"name": "writable", "kind": "writable"},
        ],
    )

    run_id = _completed_run(runs_env, "SYNTHETIC-SANDBOX-WRITABLE-SET")

    assert _probe_report(runs_env, run_id) == {
        # A worker without a way out has no /etc at all.
        "chmod-etc": "ENOENT",
        "etc": "ENOENT",
        "root": "EROFS",
        "home": "EROFS",
        "run": "EROFS",
        "opt": "EROFS",
        "dev": "EROFS",
        "writable": " ".join(WRITABLE_MOUNTS),
    }


def test_bwrap_worker_shares_memory_while_dev_stays_read_only(
    sandbox_runs_env: LocalRunsEnv,
) -> None:
    """A worker's ordinary programs need POSIX shared memory: a
    multiprocessing lock, a pool built on one, a browser and many test runners
    all open a semaphore or a segment under `/dev/shm`. So that directory is a
    tmpfs of its own, and the worker can take a lock and write a file there,
    while `/dev` around it is still read-only."""
    runs_env = sandbox_runs_env
    _seed_probe_marker(
        runs_env,
        [
            {"name": "lock", "kind": "lock"},
            {"name": "shm", "kind": "write", "path": "/dev/shm/romper-sandbox-write"},
            {"name": "dev", "kind": "write", "path": "/dev/romper-sandbox-write"},
        ],
    )

    run_id = _completed_run(runs_env, "SYNTHETIC-SANDBOX-SHARED-MEMORY")

    assert _probe_report(runs_env, run_id) == {
        "lock": "locked",
        "shm": "wrote",
        "dev": "EROFS",
    }


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_process_exited(pid: int, *, timeout: float = DRAIN_TIMEOUT_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while _process_alive(pid):
        assert time.monotonic() < deadline, f"sandbox process {pid} is still alive"
        time.sleep(0.05)


def _wait_worker_lock_free(
    run_dir: Path, *, timeout: float = DRAIN_TIMEOUT_SECONDS
) -> None:
    """Wait for the run's worker lock to be free. It is held through an
    inherited descriptor, so it is free only once every process that could
    still write to the run directory is gone."""
    lock_path = run_dir / "worker.lock"
    deadline = time.monotonic() + timeout
    while True:
        lock_fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            assert time.monotonic() < deadline, f"{lock_path} is still held"
        finally:
            os.close(lock_fd)
        time.sleep(0.05)


def test_bwrap_stop_drains_sandboxed_worker_tree(
    unserved_runs_env: LocalRunsEnv,
    sandbox_binary: Path,
    run_daemon,
    tmp_path: Path,
) -> None:
    """A stop drains a sandboxed worker and its children. The worker's own PIDs
    belong to the sandbox PID namespace, so the proof is the bwrap process the
    daemon started and the run's worker lock."""
    runs_env = unserved_runs_env
    observer = tmp_path / "sandbox-launch.jsonl"
    _start_sandbox_daemon(
        runs_env,
        sandbox_binary,
        run_daemon,
        run_under=_fixture_observer_launcher(observer),
    )
    _seed_hold_scratch_repo(runs_env)
    result, payload = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-SANDBOX-STOP")
    )
    assert result.returncode == 0, _cli_output(result)
    run_id = payload.get("run_id")
    assert isinstance(run_id, str) and run_id, payload
    run_dir = runs_env.state_dir / "runs" / run_id
    inside = _wait_for_hold_ready(runs_env, run_id)
    [launch] = _observer_lines(observer)
    sandbox_pid = launch.get("pid")
    assert isinstance(sandbox_pid, int) and sandbox_pid > 0, launch
    assert str(launch.get("argv", [""])[0]) == str(sandbox_binary), launch
    # The worker reports the PIDs of its own namespace, not of this host.
    assert inside["worker_pid"] not in (sandbox_pid, os.getpid())
    assert _process_alive(sandbox_pid)

    stop_result, stop_payload = _cli_payload(
        runs_env, _run_id_args(runs_env, "stop", run_id)
    )

    assert stop_result.returncode == 0, _cli_output(stop_result)
    assert stop_payload.get("state") == "stopped", stop_payload
    assert stop_payload.get("snapshot_status") == "verified", stop_payload
    _wait_process_exited(sandbox_pid)
    _wait_worker_lock_free(run_dir)


def _sandbox_stub(tmp_path: Path, *options: str) -> Path:
    """A stand-in for the sandbox binary whose help lists the options it was
    given and nothing else."""
    stub = tmp_path / "stub-bwrap"
    listed = "".join(
        f'printf "    %s   Bind something\\n" "{opt}"\n' for opt in options
    )
    stub.write_text("#!/usr/bin/env bash\n" + listed, encoding="utf-8")
    stub.chmod(0o755)
    return stub


def test_daemon_starts_with_a_complete_sandbox_binary(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """The control for the refusals: a binary whose help lists every option
    the daemon needs lets the daemon serve the root."""
    runs_env = unserved_runs_env
    stub = _sandbox_stub(tmp_path, *COMPLETE_HELP)
    _add_sandbox_config(runs_env, stub)

    daemon = run_daemon(runs_env.local_root, runs_env.config_path)

    assert daemon.notify == "READY=1", daemon.output()


@pytest.mark.parametrize(
    "options",
    [("--unshare-net",), ("--bind-fd FD DEST",), ()],
    ids=["no-bind-fd", "no-unshare-net", "neither"],
)
def test_daemon_refuses_sandbox_binary_without_bind_fd(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
    options: tuple[str, ...],
) -> None:
    """A sandbox binary that cannot mount a directory from a descriptor, or
    cannot unshare the network, is no sandbox: the daemon refuses to serve the
    root and creates nothing."""
    runs_env = unserved_runs_env
    stub = _sandbox_stub(tmp_path, *options)
    _add_sandbox_config(runs_env, stub)

    daemon = run_daemon(runs_env.local_root, runs_env.config_path)

    assert daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == 1, daemon.output()
    assert daemon.notified == [], daemon.output()
    payload = json.loads(daemon.stdout())
    assert isinstance(payload, dict), daemon.output()
    assert payload.get("error") == "sandbox_unavailable", payload
    assert not runs_env.state_dir.exists()


def _option_pairs(argv: list[str], option: str) -> list[tuple[str, str]]:
    return [
        (argv[index + 1], argv[index + 2])
        for index, part in enumerate(argv)
        if part == option
    ]


def test_argv_matches_the_o4_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    links = {
        "/bin": "usr/bin",
        "/sbin": "usr/sbin",
        "/lib": "usr/lib",
        "/lib64": "usr/lib64",
    }
    launch = launcher.WorkerLaunch(
        bwrap=Path("/usr/bin/bwrap"),
        egress=WorkerEgress(helper=Path("/usr/bin/slirp4netns"), resolv_conf=b""),
    )
    with monkeypatch.context() as recorded_host:
        recorded_host.setattr(launcher.os.path, "islink", links.__contains__)
        recorded_host.setattr(launcher.os, "readlink", links.__getitem__)
        argv = launcher.worker_argv(
            launch,
            script=Path("/opt/fixture.py"),
            worktree_fd=11,
            home_fd=12,
            auth_fd=13,
            resolv_fd=14,
            code_mode_host=Path("/opt/code-mode-host"),
        )

    # C15's c15-codemode/o4/argv-turn{1,2}.txt, with synthetic paths and
    # descriptors. Its host identity wrapper and Codex command are replaced
    # by the corresponding parts of a local fixture launch.
    netns_launcher = Path(launcher.__file__).with_name("_netns_launcher.py")
    assert argv == [
        "/usr/bin/python3",
        "-I",
        "-B",
        str(netns_launcher),
        *shlex.split("""
            --helper /usr/bin/slirp4netns
            --helper-flag --configure
            --helper-flag --disable-host-loopback
            --helper-flag --disable-dns
            --keep-fd 11 --keep-fd 12 --keep-fd 13 --keep-fd 14
            -- /usr/bin/bwrap
            --unshare-user --disable-userns --unshare-ipc --unshare-pid
            --unshare-net --unshare-uts --unshare-cgroup-try
            --die-with-parent --new-session --clearenv
            --setenv HOME /home/run --setenv TMPDIR /tmp
            --setenv PATH /usr/bin:/bin --setenv LC_ALL C
            --ro-bind /usr /usr
            --symlink usr/bin /bin --symlink usr/sbin /sbin
            --symlink usr/lib /lib --symlink usr/lib64 /lib64
            --proc /proc --dev /dev --tmpfs /dev/shm --tmpfs /tmp
            --setenv CODEX_HOME /run/codex
            --setenv CODEX_SQLITE_HOME /home/run/codex-state
            --bind-fd 11 /work --bind-fd 12 /home/run
            --ro-bind /opt/fixture.py /opt/romper-fixture/codex_fixture.py
            --perms 0700 --tmpfs /run/codex
            --dir /home/run/codex-sessions
            --symlink /home/run/codex-sessions /run/codex/sessions
            --ro-bind /opt/code-mode-host /opt/codex/codex-code-mode-host
            --perms 0600 --file 13 /run/codex/auth.json
            --tmpfs /etc --dir /etc/ssl
            --ro-bind-data 14 /etc/resolv.conf
            --ro-bind /etc/ssl/certs /etc/ssl/certs
            --remount-ro /etc --remount-ro /dev --remount-ro /
            --chdir /work
            -- /usr/bin/python3 -I -B /opt/romper-fixture/codex_fixture.py
        """),
    ]


def test_sandbox_argv_unshares_every_namespace_and_mounts_usr_alone() -> None:
    """The argv every sandboxed process of a run shares. This is the contract
    with bubblewrap, so it is spelled out here and proved by the tests above
    where a real binary reads it."""
    binary = Path("/opt/romper/libexec/romper-run-bwrap")
    argv = launcher.sandbox_argv(binary)

    assert argv[0] == str(binary)
    assert set(argv[1 : argv.index("--setenv")]) == {
        "--unshare-user",
        "--disable-userns",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
    }
    assert _option_pairs(argv, "--setenv") == [
        ("HOME", "/home/run"),
        ("TMPDIR", "/tmp"),
        ("PATH", "/usr/bin:/bin"),
        ("LC_ALL", "C"),
    ]
    # Only /usr, read-only, plus the usrmerge links this host has. No /etc, so
    # no host resolver, no certificates and no account files reach a worker.
    assert _option_pairs(argv, "--ro-bind") == [("/usr", "/usr")]
    assert {link for _, link in _option_pairs(argv, "--symlink")} <= set(
        launcher.USRMERGE_LINKS
    )
    # /dev/shm is a plain directory inside the /dev bubblewrap makes, so a
    # tmpfs of its own is what keeps it writable once /dev is remounted.
    assert argv[-8:] == [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/dev/shm",
        "--tmpfs",
        "/tmp",
    ]
    assert "/etc" not in argv
    # The run's own directories are mounted by the caller that holds them.
    assert not {"--bind", "--bind-fd", "--ro-bind-fd", "--chdir"} & set(argv)

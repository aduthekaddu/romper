"""The worker inside bubblewrap: no host network, nothing outside its worktree.

The fixture's probe mode is what these tests read. A marker file in the
checkout lists targets, the fixture tries each one and writes the errno name it
got into a result file, and that file is part of the run's snapshot. The
control test runs the same probe with no sandbox, so a probe that can never
reach anything cannot pass for isolation.
"""

import json
import socket

from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _create_args,
    _git_store,
    _run_git,
    _run_git_bytes,
)

pytest_plugins = ["test_runs_core_e2e"]

PROBE_MARKER = "fixture-probe.json"
PROBE_REPORT = "fixture-probe-result.json"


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
        except (BlockingIOError, OSError):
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

"""Each sandboxed worker gets a private Codex home that ends with its sandbox.

The fixture's codex-home mode is what these tests read. A marker in the
checkout makes each turn write what Codex keeps in its home: a credential file
and a copy renamed into place, an installation id, a session rollout and a
database. The first three hold a sentinel that must never reach a disk path.
The control test runs the same turn with no sandbox, so a sentinel that cannot
reach the disk at all cannot pass for a private home.
"""

import hashlib
import json
import os
import secrets
import shutil
import stat
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS
from test_runs_core_e2e import (
    FIXTURE_TURNS_FILE,
    LocalRunsEnv,
    _cli_output,
    _fixture_observer_launcher,
    _observer_lines,
)
from test_runs_resume_e2e import _resume
from test_runs_resume_thread_e2e import _seed_marker
from test_runs_sandbox_e2e import (
    COMPLETE_HELP,
    _add_sandbox_config,
    _completed_run,
    _sandbox_stub,
    _snapshot_bytes,
    _start_sandbox_daemon,
)

from romper.runs import RunError, SandboxConfig, launcher
from romper.runs._codex_fixture import (
    CODEX_HOME_MARKER_FILE,
    CODEX_HOME_REPORT_FILE,
    CODEX_HOME_SENTINEL,
    CODEX_STATE_CONTENT,
)

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

P1 = "SYNTHETIC-PRIVATE-HOME-FIRST-PROMPT"
P2 = "SYNTHETIC-PRIVATE-HOME-SECOND-PROMPT"
CODEX_HOME_MOUNT = "/run/codex"
# How many passes a walk of a served root gets before its files are called
# unstable.
WALK_ATTEMPTS = 5
# What the launcher-level worker reports about itself: its open descriptors,
# the credential file bwrap wrote, and the mount of its Codex home.
REPORT_SCRIPT = """\
import hashlib
import json
import os
import stat

fds = []
for name in os.listdir("/proc/self/fd"):
    try:
        fds.append([int(name), os.readlink(f"/proc/self/fd/{name}")])
    except OSError:
        pass
with open("/proc/self/mountinfo", encoding="utf-8") as handle:
    mounts = {
        line.split()[4]: line.split(" - ")[1].split()[0] for line in handle
    }
info = os.stat("/run/codex/auth.json")
with open("/run/codex/auth.json", "rb") as handle:
    digest = hashlib.sha256(handle.read()).hexdigest()
print(json.dumps({
    "fds": sorted(fds),
    "auth": {"mode": stat.S_IMODE(info.st_mode), "sha256": digest},
    "codex_home": {
        "mode": stat.S_IMODE(os.stat("/run/codex").st_mode),
        "fstype": mounts.get("/run/codex"),
    },
}))
"""


def _one_walk_holding(root: Path, needle: bytes) -> set[str]:
    """One pass of `_files_holding`. Raises FileNotFoundError when a file it
    listed is gone before it is read."""
    found = set()
    for current, dirs, files in os.walk(root):
        for name in files:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                continue
            if needle in path.read_bytes():
                found.add(str(path.relative_to(root)))
        dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
    return found


def _files_holding(root: Path, needle: bytes) -> set[str]:
    """Every regular file under this directory whose bytes hold the needle, by
    its path under the directory. No link is followed.

    SQLite deletes the store's `-wal` and `-shm` as the last connection to it
    closes, so a pass over a root a daemon serves can lose a file it listed.
    That pass read an incomplete set, so the walk starts again: what this
    answers is which files hold the needle, not which the walk could open.
    """
    for _ in range(WALK_ATTEMPTS):
        try:
            return _one_walk_holding(root, needle)
        except FileNotFoundError:
            continue
    raise AssertionError(f"{root} kept changing under {WALK_ATTEMPTS} walks")


def _tree(root: Path) -> list[str]:
    """Every path under this directory, with no link followed."""
    paths = []
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            paths.append(str((Path(current) / name).relative_to(root)))
    return sorted(paths)


def _run_dir(runs_env: LocalRunsEnv, run_id: str) -> Path:
    return runs_env.state_dir / "runs" / run_id


def _codex_home_report(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    """What the worker of the last turn said about its Codex home."""
    path = _run_dir(runs_env, run_id) / "worktree" / CODEX_HOME_REPORT_FILE
    report: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    return report


def _thread_id(runs_env: LocalRunsEnv, run_id: str) -> str:
    """The thread the run's first worker opened, from the checkout's turn log."""
    path = _run_dir(runs_env, run_id) / "worktree" / FIXTURE_TURNS_FILE
    first = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    return str(first["thread_id"])


def test_codex_home_lands_in_the_run_home_without_the_sandbox(
    runs_env: LocalRunsEnv,
) -> None:
    """The control for the sandbox tests: with no sandbox the Codex home is
    `$HOME/.codex`, inside the run home on disk, so the credential, its copy
    and the installation id are all there after the turn."""
    _seed_marker(runs_env, CODEX_HOME_MARKER_FILE, "codex home\n")

    run_id = _completed_run(runs_env, P1)

    home = _run_dir(runs_env, run_id) / "home"
    thread = _thread_id(runs_env, run_id)
    assert _codex_home_report(runs_env, run_id) == {
        "codex_home": str(home / ".codex"),
        "sessions_read": [],
    }
    run_path = f"state/runs/{run_id}/home/.codex"
    assert _files_holding(runs_env.local_root, CODEX_HOME_SENTINEL) == {
        f"{run_path}/auth.json",
        f"{run_path}/x",
        f"{run_path}/installation_id",
    }
    assert _tree(home) == [
        ".codex",
        ".codex/auth.json",
        ".codex/installation_id",
        ".codex/sessions",
        f".codex/sessions/rollout-{thread}.jsonl",
        ".codex/state.sqlite",
        ".codex/x",
        ".fixture-thread.json",
    ]


def test_codex_home_files_end_with_the_sandbox(
    sandbox_runs_env: LocalRunsEnv,
) -> None:
    """In the sandbox the Codex home is a tmpfs at /run/codex, so the
    credential, its renamed copy and the installation id end with the sandbox.
    Only the session rollout and the database stay, in the run home."""
    runs_env = sandbox_runs_env
    _seed_marker(runs_env, CODEX_HOME_MARKER_FILE, "codex home\n")

    run_id = _completed_run(runs_env, P1)

    run_dir = _run_dir(runs_env, run_id)
    assert _files_holding(runs_env.local_root, CODEX_HOME_SENTINEL) == set()
    assert CODEX_HOME_SENTINEL not in _snapshot_bytes(
        runs_env, run_dir / "snapshots.git"
    )
    assert _codex_home_report(runs_env, run_id) == {
        "codex_home": CODEX_HOME_MOUNT,
        "sessions_read": [],
    }
    thread = _thread_id(runs_env, run_id)
    home = run_dir / "home"
    assert _tree(home) == [
        ".fixture-thread.json",
        "codex-sessions",
        f"codex-sessions/rollout-{thread}.jsonl",
        "codex-state",
        "codex-state/state.sqlite",
    ]
    assert (home / "codex-state" / "state.sqlite").read_bytes() == CODEX_STATE_CONTENT


def test_sessions_persist_across_turns(sandbox_runs_env: LocalRunsEnv) -> None:
    """The second turn's worker, a new process in a new sandbox, reads the
    rollout the first turn left through /run/codex/sessions."""
    runs_env = sandbox_runs_env
    _seed_marker(runs_env, CODEX_HOME_MARKER_FILE, "codex home\n")
    run_id = _completed_run(runs_env, P1)

    resumed = _resume(runs_env, run_id, P2, "--wait")

    assert resumed.returncode == 0, _cli_output(resumed)
    assert _codex_home_report(runs_env, run_id) == {
        "codex_home": CODEX_HOME_MOUNT,
        "sessions_read": [{"turn": 1}],
    }
    thread = _thread_id(runs_env, run_id)
    rollout = (
        _run_dir(runs_env, run_id)
        / "home"
        / "codex-sessions"
        / f"rollout-{thread}.jsonl"
    )
    assert [
        json.loads(line) for line in rollout.read_text(encoding="utf-8").splitlines()
    ] == [{"turn": 1}, {"turn": 2}]
    assert _files_holding(runs_env.local_root, CODEX_HOME_SENTINEL) == set()


def _dir_state(path: Path) -> dict[str, object]:
    """A directory's mode, its modification time and every entry's bytes."""
    info = path.lstat()
    return {
        "mode": stat.S_IMODE(info.st_mode),
        "mtime_ns": info.st_mtime_ns,
        "entries": {entry.name: entry.read_bytes() for entry in path.iterdir()},
    }


@pytest.mark.parametrize("escape", ["absolute", "relative-to-bwrap-oldroot"])
def test_worker_links_in_the_run_home_stay_inside_the_sandbox(
    unserved_runs_env: LocalRunsEnv,
    sandbox_binary: Path,
    run_daemon,
    tmp_path: Path,
    escape: str,
) -> None:
    """A worker that replaced `codex-sessions` in its run home with a link to a
    directory outside the run root reaches nothing with it. bwrap makes the
    sessions directory and its link inside the sandbox, so the link resolves in
    the sandbox's own view, and the daemon names no host path in the home. The
    relative link aims at where bwrap keeps the host root while it builds the
    sandbox."""
    runs_env = unserved_runs_env
    observer = tmp_path / "launches.jsonl"
    _start_sandbox_daemon(
        runs_env,
        sandbox_binary,
        run_daemon,
        run_under=_fixture_observer_launcher(observer),
    )
    _seed_marker(runs_env, CODEX_HOME_MARKER_FILE, "codex home\n")
    run_id = _completed_run(runs_env, P1)
    run_dir = _run_dir(runs_env, run_id)
    sessions = run_dir / "home" / "codex-sessions"
    assert sessions.is_dir() and not sessions.is_symlink(), _tree(run_dir / "home")
    outside = tmp_path / "outside-sessions"
    outside.mkdir(mode=0o700)
    (outside / "keep.jsonl").write_bytes(b'{"keep": true}\n')
    before = _dir_state(outside)
    target = str(outside) if escape == "absolute" else f"../../../oldroot{outside}"
    shutil.rmtree(sessions)
    sessions.symlink_to(target)

    resumed = _resume(runs_env, run_id, P2, "--wait")

    # The turn runs or fails inside its own sandbox; either way it is the
    # run's own outcome.
    payload = json.loads(resumed.stdout)
    assert payload.get("state") in ("completed", "failed"), _cli_output(resumed)
    assert _dir_state(outside) == before
    assert os.readlink(sessions) == target
    launches = _observer_lines(observer)
    assert len(launches) == 2, launches
    for launch in launches:
        argv = [str(part) for part in launch["argv"]]
        assert not [
            part for part in argv if str(outside) in part or str(run_dir) in part
        ], argv


def _worker_dirs(
    tmp_path: Path, script_text: str = REPORT_SCRIPT
) -> tuple[Path, Path, Path, int]:
    """A checkout and a home for one launcher-level worker, the script it runs,
    and the lock descriptor the launcher passes it."""
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    for path in (worktree, home):
        path.mkdir(mode=0o700)
    script = tmp_path / "report.py"
    script.write_text(script_text, encoding="utf-8")
    lock_fd = os.open(tmp_path / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    return worktree, home, script, lock_fd


def test_file_credential_lives_only_in_the_sandbox(
    sandbox_binary: Path, tmp_path: Path
) -> None:
    """A credential handed to the launcher reaches the worker as
    /run/codex/auth.json, mode 0600, on the sandbox's own tmpfs. bwrap copies
    it from a memfd and closes that descriptor, so the worker holds no
    descriptor for it, and no file under the temporary root ever holds it."""
    sentinel = f"SYNTHETIC-CODEX-CREDENTIAL-{secrets.token_hex(16)}\n".encode()
    worktree, home, script, lock_fd = _worker_dirs(tmp_path)
    try:
        proc = launcher.start_worker(
            script=script,
            worktree=worktree,
            home_dir=home,
            lock_fd=lock_fd,
            sandbox=launcher.local_launch(SandboxConfig(bwrap=sandbox_binary)),
            auth_file=sentinel,
        )
        out, _ = proc.communicate(timeout=CLI_TIMEOUT_SECONDS)
    finally:
        os.close(lock_fd)

    assert proc.returncode == 0, out
    report = json.loads(out)
    assert report["auth"] == {
        "mode": 0o600,
        "sha256": hashlib.sha256(sentinel).hexdigest(),
    }
    assert report["codex_home"] == {"mode": 0o700, "fstype": "tmpfs"}
    # The lock descriptor the launcher passes on is there, so an inherited
    # descriptor would show; the memfd is not.
    assert [fd for fd, _ in report["fds"]] == sorted({0, 1, 2, lock_fd}), report
    assert not [link for _, link in report["fds"] if "memfd" in link], report
    assert _files_holding(tmp_path, sentinel) == set()


def test_file_credential_is_refused_without_the_sandbox(tmp_path: Path) -> None:
    """With no sandbox there is no private home to write a credential into, so
    the launcher refuses it rather than start a worker that would need one on
    disk."""
    sentinel = f"SYNTHETIC-CODEX-CREDENTIAL-{secrets.token_hex(16)}\n".encode()
    worktree, home, script, lock_fd = _worker_dirs(tmp_path)
    try:
        with pytest.raises(RunError) as refused:
            launcher.start_worker(
                script=script,
                worktree=worktree,
                home_dir=home,
                lock_fd=lock_fd,
                sandbox=None,
                auth_file=sentinel,
            )
    finally:
        os.close(lock_fd)

    assert refused.value.code == "sandbox_unavailable"
    assert _files_holding(tmp_path, sentinel) == set()


@pytest.mark.parametrize(
    "missing", ["--file", "--perms", "--symlink", "--ro-bind-data"]
)
def test_daemon_refuses_bwrap_without_the_private_home_options(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
    missing: str,
) -> None:
    """The private home needs a tmpfs with a mode, a file copied from a
    descriptor, a link and a read-only data file. A sandbox binary whose help
    lacks any one of those options is refused before the daemon creates
    anything, and the refusal names it."""
    runs_env = unserved_runs_env
    listed = [line for line in COMPLETE_HELP if line.split()[0] != missing]
    _add_sandbox_config(runs_env, _sandbox_stub(tmp_path, *listed))

    daemon = run_daemon(runs_env.local_root, runs_env.config_path)

    assert daemon.notify is None, daemon.output()
    assert daemon.proc.wait(timeout=CLI_TIMEOUT_SECONDS) == 1, daemon.output()
    assert daemon.notified == [], daemon.output()
    payload = json.loads(daemon.stdout())
    assert payload.get("error") == "sandbox_unavailable", payload
    assert missing in str(payload.get("message")), payload
    assert not runs_env.state_dir.exists()

"""How a host run's worker starts, and how its scope is stopped again.

Tier 1 cannot run the chain itself: the uid switch and the transient scope need
root on a real systemd host, and that is B19's Level 3 proof. What Tier 1 can
prove is everything around it: the argv the chain really is, the handover of
the two worker directories before a run is marked ready, and that recovery
stops the exact unit the launch recorded and fails a run closed when that unit
will not drain. The scope helper is driven through stub `systemctl` executables
on PATH and a temporary cgroup tree under the layout's own root, so no test
reads the host's systemd.
"""

import json
import os
import pwd
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from test_display_reserve import Units
from test_runs_host_layout import (
    BASE_REF,
    RUN_GID,
    RUN_USER,
    TRUSTED_UID,
    _host_layout,
    _host_root,
    _mkdir,
    _owner_and_mode,
    _seeded_repo,
)

from romper.display import RUN_KIND, DisplayManager, display_number
from romper.runs import (
    AgentConfig,
    RepoConfig,
    RunError,
    RunsConfig,
    daemon,
    driver,
    launcher,
    scopes,
    store,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.layout import HOME, WORKTREE, RunsLayout
from romper.runs.store import RunStore
from romper.runs.transitions import Action, TurnOutcome

FIXTURE = Path("/opt/romper/tools/fixture/codex_fixture.py")
WALKER = Path("/opt/romper/tools/walker/_snapshot_walker.py")
LIMITS = ["--max-files", "10", "--max-file-bytes", "20", "--max-depth", "3"]
INVOCATION = "0123456789abcdef0123456789abcdef"

# A stub systemctl: it logs every call, answers `show` from canned replies, and
# on `kill` either drains the cgroup or leaves it populated.
STUB_SYSTEMCTL = """
import json
import sys
from pathlib import Path

state = Path(__file__).resolve().parent.parent / "state"
args = sys.argv[1:]
with open(state / "systemctl.log", "a") as log:
    print(json.dumps(args), file=log)
cgroup = Path((state / "cgroup-root").read_text()) / "system.slice" / args[-1]
if args[0] == "show":
    sys.stdout.write((state / "show.reply").read_text())
elif args[0] == "kill":
    if (state / "drain-on-kill").exists():
        (cgroup / "cgroup.events").write_text("populated 0\\nfrozen 0\\n")
"""


def _mounts(argv: list[str], option: str) -> list[tuple[str, str]]:
    """Every (source, destination) pair one mount option carries."""
    return [
        (argv[at + 1], argv[at + 2])
        for at, part in enumerate(argv)
        if part == option and at + 2 < len(argv)
    ]


def _remounts(argv: list[str]) -> list[str]:
    """Every mount this argv remounts read-only, in the order it does."""
    return [
        argv[at + 1]
        for at, part in enumerate(argv)
        if part == "--remount-ro" and at + 1 < len(argv)
    ]


def _tmpfs(argv: list[str]) -> list[str]:
    """Every tmpfs this argv mounts, in the order it does."""
    return [
        argv[at + 1]
        for at, part in enumerate(argv)
        if part == "--tmpfs" and at + 1 < len(argv)
    ]


def _unit(run_id: str) -> str:
    return scopes.unit_name(run_id, 1)


def _show(unit: str, *, load="loaded", active="active", group=None, binds=None) -> str:
    return (
        f"LoadState={load}\nActiveState={active}\n"
        f"ControlGroup={f'/system.slice/{unit}' if group is None else group}\n"
        f"BindsTo={scopes.SERVICE if binds is None else binds}\n"
        f"InvocationID={INVOCATION}\n"
    )


class Systemd:
    """A stub `systemctl` on PATH, and a cgroup tree under the layout's root."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.state = _mkdir(root / "state", 0o755)
        self.bin = _mkdir(root / "bin", 0o755)
        self.cgroup_root = root.joinpath("sys", "fs", "cgroup")
        self.slice = self.cgroup_root / "system.slice"
        (self.state / "cgroup-root").write_text(str(self.cgroup_root))
        stub = self.bin / "systemctl"
        stub.write_text(f"#!{sys.executable}\n{STUB_SYSTEMCTL}")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")

    def scope(self, unit: str, *, populated: int, reply: str) -> None:
        cgroup = self.slice / unit
        cgroup.mkdir(exist_ok=True)
        (cgroup / "cgroup.events").write_text(f"populated {populated}\nfrozen 0\n")
        (self.state / "show.reply").write_text(reply)

    def drains_on_kill(self) -> None:
        (self.state / "drain-on-kill").touch()

    def calls(self) -> list[list[str]]:
        log = self.state / "systemctl.log"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]


def test_host_worker_runs_as_the_run_account_in_its_own_bound_scope(
    tmp_path: Path,
) -> None:
    root = _host_root(tmp_path)
    layout = _host_layout(root)
    try:
        scope = scopes.ScopeRecord(_unit("hostargv1"))
        argv = launcher.worker_argv(
            launcher.host_launch(layout, scope),
            script=FIXTURE,
            worktree_fd=7,
            home_fd=9,
        )
    finally:
        layout.close()

    # The chain, in order: the scope, the uid switch, the profiled sandbox.
    assert argv[0] == "systemd-run"
    assert f"--unit={scope.unit}" in argv
    assert f"--property=BindsTo={scopes.SERVICE}" in argv
    assert f"--property=Before={scopes.SERVICE}" in argv
    setpriv = argv.index("/usr/bin/setpriv")
    sandbox = argv.index(str(layout.sandbox_binary))
    # The ids come from the layout, which resolved the account once. A name
    # here would be resolved again by setpriv, and a `romper-run` group with
    # another id than the account's would leave the worker unable to reach the
    # directories the layout gave it.
    assert argv[setpriv:sandbox] == [
        "/usr/bin/setpriv",
        f"--reuid={pwd.getpwnam(RUN_USER).pw_uid}",
        f"--regid={RUN_GID}",
        "--clear-groups",
        "--inh-caps=-all",
        "--no-new-privs",
        "--",
    ]
    assert argv.index("--") < setpriv, "the scope hands the chain to setpriv"
    # The sandbox part: no network, the two run directories from descriptors
    # the daemon holds, the bundled fixture read-only, and nothing else.
    assert "--unshare-net" in argv[sandbox:]
    assert _mounts(argv, "--bind-fd") == [("7", "/work"), ("9", "/home/run")]
    assert _mounts(argv, "--ro-bind") == [
        ("/usr", "/usr"),
        (str(FIXTURE), "/opt/romper-fixture/codex_fixture.py"),
    ]
    # bubblewrap made the sandbox root and its /dev, which leaves both the
    # worker's to write into until they are remounted, after every mount.
    # /dev/shm is a plain directory inside that /dev, so it gets a tmpfs of
    # its own: a remount reaches one mount alone, which leaves it writable.
    assert _tmpfs(argv) == ["/dev/shm", "/tmp", "/run/codex"]
    assert _remounts(argv) == ["/dev", "/"]
    assert argv[-5:] == [
        "--",
        "/usr/bin/python3",
        "-I",
        "-B",
        "/opt/romper-fixture/codex_fixture.py",
    ]
    assert "/var/lib/romper" not in " ".join(argv), "no host path is mounted by name"


def test_host_walker_reads_the_checkout_read_only_in_the_same_sandbox(
    tmp_path: Path,
) -> None:
    root = _host_root(tmp_path)
    layout = _host_layout(root)
    try:
        worktree = layout.run_dir("hostargv2") / WORKTREE
        argv = launcher.walker_argv(
            layout,
            script=WALKER,
            worktree=worktree,
            worktree_fd=5,
            limits=LIMITS,
        )
        local = launcher.walker_argv(
            RunsLayout.local(_mkdir(tmp_path / "local", 0o700)),
            script=WALKER,
            worktree=worktree,
            worktree_fd=-1,
            limits=LIMITS,
        )
    finally:
        layout.close()

    # No scope: the walker is a child of the daemon and dies with it.
    assert "systemd-run" not in argv
    assert argv[0] == "/usr/bin/setpriv"
    assert "--die-with-parent" in argv
    assert _mounts(argv, "--ro-bind-fd") == [("5", "/work")]
    assert "--bind-fd" not in argv, "the walker never gets a writable mount"
    assert _mounts(argv, "--ro-bind") == [
        ("/usr", "/usr"),
        (str(WALKER), "/opt/romper-walker/walker.py"),
    ]
    # The walker runs in the worker's sandbox, so it shares its shared memory
    # and writes nowhere else either.
    assert _tmpfs(argv) == ["/dev/shm", "/tmp"]
    assert _remounts(argv) == ["/dev", "/"]
    assert _tmpfs(local) == []
    assert _remounts(local) == []
    assert argv[-(len(LIMITS) + 6) :] == [
        "/usr/bin/python3",
        "-I",
        "-B",
        "/opt/romper-walker/walker.py",
        "--root",
        "/work",
        *LIMITS,
    ]
    # A local root keeps 3A's walker: this interpreter, on the real path.
    assert local[0] == sys.executable
    assert local[local.index("--root") + 1] == str(worktree)


@pytest.mark.parametrize("label", ["a socket", "a socket below a directory"])
def test_host_launch_refuses_a_usr_tree_that_holds_a_unix_socket(
    tmp_path: Path, label: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/usr` is the one host directory the sandbox mounts, and a path name
    socket in it is reachable from inside: a Unix socket ignores the network
    namespace, and a read-only mount still carries its traffic. So the launch
    refuses a `/usr` that holds one, rather than mounting it."""
    root = _host_root(tmp_path)
    usr = _mkdir(root / "usr", 0o755)
    _mkdir(usr / "bin", 0o755)
    (usr / "bin" / "python3").write_text("#!/bin/sh\nexit 0\n")
    layout = _host_layout(root)
    try:
        # The control: a /usr with files and directories alone is mounted.
        launcher.check_sandbox_mounts(layout)

        holder = (
            usr
            if label == "a socket"
            else _mkdir(_mkdir(usr / "lib", 0o755) / "svc", 0o755)
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            # A socket address is short, so it is bound from its own directory.
            monkeypatch.chdir(holder)
            listener.bind("host.sock")
            monkeypatch.undo()
            with pytest.raises(RunError) as refusal:
                launcher.check_sandbox_mounts(layout)
        assert refusal.value.code == "sandbox_unavailable", refusal.value.message
        assert str(holder / "host.sock") in refusal.value.message
    finally:
        layout.close()


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a directory whatever its mode says"
)
@pytest.mark.parametrize(
    "label", ["a directory it cannot list", "a directory it cannot stat in"]
)
def test_host_launch_refuses_a_usr_tree_it_cannot_read(
    tmp_path: Path, label: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subtree this scan cannot read is a subtree that may hold a socket, so
    the launch refuses it instead of walking past it. Skipping it would let one
    unreadable directory carry a host endpoint into every worker sandbox."""
    root = _host_root(tmp_path)
    usr = _mkdir(root / "usr", 0o755)
    _mkdir(usr / "bin", 0o755)
    (usr / "bin" / "python3").write_text("#!/bin/sh\nexit 0\n")
    closed = _mkdir(_mkdir(usr / "lib", 0o755) / "svc", 0o755)
    layout = _host_layout(root)
    try:
        # The control: the same tree is mounted while the scan can read it.
        launcher.check_sandbox_mounts(layout)

        if label == "a directory it cannot list":
            # Nothing inside can be seen, a socket included.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                monkeypatch.chdir(closed)
                listener.bind("host.sock")
                monkeypatch.undo()
                closed.chmod(0o000)
                with pytest.raises(RunError) as refusal:
                    launcher.check_sandbox_mounts(layout)
        else:
            # The entries are listed, but reading what one is needs the
            # search bit this directory no longer gives.
            os.mkfifo(closed / "host.fifo")
            closed.chmod(0o400)
            with pytest.raises(RunError) as refusal:
                launcher.check_sandbox_mounts(layout)
        assert refusal.value.code == "sandbox_unavailable", refusal.value.message
        assert str(closed) in refusal.value.message
    finally:
        closed.chmod(0o755)
        layout.close()


def _recorded_scope(layout: RunsLayout, run_id: str) -> list[tuple[str | None, ...]]:
    """What the turns of one run name as their scope, read back from the
    database itself rather than through the code that wrote it."""
    uri = f"file:{layout.database}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        rows = conn.execute(
            "SELECT scope_unit, scope_invocation_id FROM turns WHERE run_id = ? "
            "ORDER BY seq",
            (run_id,),
        ).fetchall()
    return [tuple(row) for row in rows]


def _add_turn_row(layout: RunsLayout, run_id: str, *, seq: int) -> int:
    """Put one more queued turn in a run and return its turn_id. `resume`
    queues one through the store, but never on a run that is already active,
    so a test that needs one beside a running turn writes the row itself."""
    with sqlite3.connect(layout.database) as conn:
        cursor = conn.execute(
            "INSERT INTO turns (run_id, seq, state, created_at, prompt_length,"
            " prompt_sha256) VALUES (?, ?, 'queued', ?, 0, ?)",
            (run_id, seq, "2026-01-01T00:00:00+00:00", "0" * 64),
        )
        conn.commit()
    return int(cursor.lastrowid or 0)


def _worktree_ready(layout: RunsLayout, run_id: str) -> bool:
    uri = f"file:{layout.database}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        row = conn.execute(
            "SELECT worktree_ready FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
    return bool(row[0])


def _queued_host_run(layout: RunsLayout, run_id: str, base_sha: str) -> store.RunClaim:
    runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
    # Only a daemon's prepare step builds the store, and these tests drive the
    # driver with no daemon, so they build it here first.
    runs.prepare_store()
    runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent="codex",
        worktree=str(layout.run_dir(run_id) / WORKTREE),
        base_sha=base_sha,
        created_at="2026-01-01T00:00:00+00:00",
        prompt_digest=digest_text("SYNTHETIC-HOST-LAUNCH"),
    )
    claim = runs.claim_run(run_id)
    assert claim is not None
    return claim


def _finished_reasons(runs: RunStore, run_id: str) -> list[object]:
    return [
        event["payload"].get("reason")
        for event in runs.events_page(run_id, after_seq=0, limit=100)["events"]
        if event["type"] == "run.finished"
    ]


@pytest.fixture
def unchecked_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a run reach its launch on a machine that has no systemd and no
    installed sandbox. The check itself is proved by the test below and on the
    host; what these tests read is the order of what happens before it."""
    monkeypatch.setattr(launcher, "check_worker_launch", lambda layout: None)


def test_host_run_hands_its_worker_dirs_over_before_it_is_ready(
    tmp_path: Path, unchecked_launch: None
) -> None:
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = "hosthandover1"
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        driver.drive_claimed_run(
            layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
        )
        runs = RunStore(layout)
        run = runs.show_run(run_id)
        run_dir = layout.run_dir(run_id)
        assert run["state"] == "failed", "no worker can start without systemd here"
        # The handover happened, and it happened before the run was ready.
        assert _worktree_ready(layout, run_id) is True
        for name in (WORKTREE, HOME):
            assert _owner_and_mode(run_dir / name) == (
                layout.worker_uid,
                RUN_GID,
                0o700,
            )
        inside = run_dir / WORKTREE / ".git" / "HEAD"
        assert inside.stat().st_uid == layout.worker_uid, "the walk reached inside"
        # Everything else in the run directory stays root's and private.
        snapshots = _owner_and_mode(run_dir / "snapshots.git")
        assert (snapshots[0], snapshots[2]) == (TRUSTED_UID, 0o700)
        # The scope was named and recorded before the launch, and the launch
        # never reached a frame, so no invocation id was pinned.
        assert _recorded_scope(layout, run_id) == [(_unit(run_id), None)]
        assert runs.active_runs() == []
    finally:
        layout.close()


def test_launch_failure_with_an_undrained_scope_never_captures_the_checkout(
    tmp_path: Path, unchecked_launch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = "hostscopefail1"
    captured = []

    def refuse_launch(*args, **kwargs):
        raise RunError("worker_failed", "synthetic launch failure")

    def capture(*args, **kwargs):
        captured.append(True)
        raise RunError("git_failed", "synthetic snapshot refusal")

    monkeypatch.setattr(launcher, "host_launch", refuse_launch)
    monkeypatch.setattr(driver, "drain_scope", lambda *args: "still populated")
    monkeypatch.setattr(driver.worktree, "capture_snapshot", capture)
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        driver.drive_claimed_run(
            layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
        )
        runs = RunStore(layout)
        run = runs.show_run(run_id)
        assert captured == []
        assert _finished_reasons(runs, run_id) == [driver.SCOPE_UNDRAINED]
        assert (run["state"], run["snapshot_status"], run["resumable"]) == (
            "failed",
            "failed",
            False,
        )
        assert runs.active_counts() == {"codex": 1}
    finally:
        layout.close()


class _StubProc:
    """A launcher handle that has already exited."""

    def poll(self) -> int:
        return 0


class _StubSession:
    """A worker session that starts, says nothing, and fails its own close."""

    proc = _StubProc()

    def run_turn(self, **kwargs: object) -> TurnOutcome:
        return TurnOutcome.COMPLETED

    def verify_exited(self) -> None:
        return None

    def worker_counts(self) -> None:
        return None

    def close(self) -> None:
        raise OSError("synthetic close fault")


class _StubAdapter:
    def check_available(self, spec: object) -> None:
        return None

    def session(self, spec: object, context: object) -> _StubSession:
        return _StubSession()


@pytest.mark.parametrize("fault", ["launch", "close", "drain"])
def test_a_turn_that_cannot_prove_its_worker_gone_keeps_the_agents_slot(
    tmp_path: Path, unchecked_launch: None, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Every exit holds the run's slot unless this turn's own drain proved the
    worker gone.

    The three faults are the three ways out of the drive block that are not a
    `RunError`, so none of them reaches the undrained-scope failure: one from
    the launch, one from the teardown's own close, and one from the drain
    itself. None may free the slot while a process of the run can still be
    alive, because the next claim would then start a second worker of that
    agent beside it. The close fault also has to leave the drain run: it is
    the only thing that stops the scope.
    """
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = f"hostproof{fault}"
    drains: list[str] = []

    def undrained(*args: object) -> str:
        drains.append("asked")
        return "still populated"

    def refuse_drain(*args: object) -> str:
        drains.append("asked")
        raise OSError("synthetic drain fault")

    def refuse_launch(*args: object, **kwargs: object) -> None:
        raise OSError("synthetic launch fault")

    def fail_launch(*args: object, **kwargs: object) -> None:
        raise RunError("worker_failed", "synthetic launch failure")

    monkeypatch.setattr(
        driver, "drain_scope", refuse_drain if fault == "drain" else undrained
    )
    if fault == "launch":
        monkeypatch.setattr(launcher, "host_launch", refuse_launch)
    elif fault == "close":
        monkeypatch.setattr(launcher, "host_launch", lambda *args, **kwargs: None)
        monkeypatch.setattr(driver, "adapter_for", lambda spec: _StubAdapter())
    else:
        monkeypatch.setattr(launcher, "host_launch", fail_launch)
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        with pytest.raises(OSError):
            driver.drive_claimed_run(
                layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
            )
        runs = RunStore(layout)
        assert drains == ["asked"], "the drain runs on every way out"
        assert _finished_reasons(runs, run_id) == ["run_failed"]
        assert runs.show_run(run_id)["state"] == "failed"
        assert runs.active_counts() == {"codex": 1}, "the slot is held"
    finally:
        layout.close()


def test_host_run_is_ready_only_after_the_handover_is_proven(
    tmp_path: Path, unchecked_launch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A3's window, read from inside it.

    The test above reads the owners after the driver returned, which an order
    that writes the row first and clears it on the way out would also satisfy.
    This one watches the two steps themselves, because on a Tier 1 host the
    trusted user and the run account are one and the same, so the state the row
    promises looks the same before and after the handover. What the host run
    must never do is write the row first: a crash in between would leave a
    ready run whose checkout its own worker cannot write and the recovery
    walker cannot read.
    """
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = "hostready1"
    steps: list[str] = []
    at_ready: list[list[tuple[int, int, int]]] = []
    given, marked = RunsLayout.give_worker_dirs, store.RunStore.mark_worktree_ready

    def give_spy(self: RunsLayout, run_dir_fd: int, run_dir: Path) -> None:
        given(self, run_dir_fd, run_dir)
        steps.append("handover")

    def ready_spy(self: store.RunStore, ready_run_id: str) -> None:
        run_dir = layout.run_dir(ready_run_id)
        at_ready.append([_owner_and_mode(run_dir / name) for name in (WORKTREE, HOME)])
        steps.append("ready")
        marked(self, ready_run_id)

    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        monkeypatch.setattr(RunsLayout, "give_worker_dirs", give_spy)
        monkeypatch.setattr(store.RunStore, "mark_worktree_ready", ready_spy)
        driver.drive_claimed_run(
            layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
        )
        monkeypatch.undo()
        assert steps == ["handover", "ready"], steps
        handed = (layout.worker_uid, RUN_GID, 0o700)
        assert at_ready == [[handed, handed]], at_ready
    finally:
        monkeypatch.undo()
        layout.close()


def test_host_run_that_cannot_hand_over_its_worktree_stays_unready(
    tmp_path: Path, unchecked_launch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from romper.runs import worktree as worktree_mod

    prepare = worktree_mod.prepare_run_workspace

    def planted(run_dir_fd, run_dir, *args, **kwargs):
        result = prepare(run_dir_fd, run_dir, *args, **kwargs)
        os.mkfifo(run_dir / WORKTREE / "worker-pipe")
        return result

    monkeypatch.setattr(worktree_mod, "prepare_run_workspace", planted)

    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = "hosthandover2"
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        driver.drive_claimed_run(
            layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
        )
        runs = RunStore(layout)
        run = runs.show_run(run_id)
        run_dir = layout.run_dir(run_id)
        assert (run["state"], run["snapshot_status"]) == ("failed", "failed")
        assert _worktree_ready(layout, run_id) is False
        assert _finished_reasons(runs, run_id) == ["store_unavailable"]
        # Nothing was given away, and no worker scope was ever named.
        assert _owner_and_mode(run_dir / WORKTREE)[0] == TRUSTED_UID
        assert stat.S_ISFIFO((run_dir / WORKTREE / "worker-pipe").lstat().st_mode)
        assert _recorded_scope(layout, run_id) == [(None, None)]
    finally:
        layout.close()


def test_each_turn_records_one_worker_scope_and_only_when_it_is_ready(
    tmp_path: Path,
) -> None:
    root = _host_root(tmp_path)
    _, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = "hostonescope1"
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        runs = RunStore(layout)
        unit = _unit(run_id)

        # A run whose worktree is not ready has nothing for a worker to write.
        with pytest.raises(RunError) as early:
            runs.record_scope_unit(run_id=run_id, turn_id=claim.turn_id, unit=unit)
        assert early.value.code == "store_unavailable"
        assert _recorded_scope(layout, run_id) == [(None, None)]

        os.close(layout.open_run_dir(run_id, create=True))
        runs.mark_worktree_ready(run_id)
        runs.record_scope_unit(run_id=run_id, turn_id=claim.turn_id, unit=unit)
        # A second name for the same turn would leave the first unit with
        # nothing to stop it.
        with pytest.raises(RunError) as again:
            runs.record_scope_unit(
                run_id=run_id, turn_id=claim.turn_id, unit=scopes.unit_name(run_id, 2)
            )
        assert again.value.code == "store_unavailable"
        # A later turn names its own scope, because each turn runs its own
        # worker in its own unit, and a stop reads the scope of the turn the
        # daemon is driving.
        second = _add_turn_row(layout, run_id, seq=2)
        second_unit = scopes.unit_name(run_id, 2)
        runs.record_scope_unit(run_id=run_id, turn_id=second, unit=second_unit)
        assert _recorded_scope(layout, run_id) == [(unit, None), (second_unit, None)]
        with pytest.raises(RunError) as elsewhere:
            runs.record_scope_unit(
                run_id=run_id, turn_id=second, unit=scopes.unit_name(run_id, 3)
            )
        assert elsewhere.value.code == "store_unavailable"

        runs.record_scope_invocation_id(
            run_id=run_id, turn_id=claim.turn_id, invocation_id=INVOCATION
        )
        assert _recorded_scope(layout, run_id) == [
            (unit, INVOCATION),
            (second_unit, None),
        ]
    finally:
        layout.close()


def test_host_run_without_the_installed_sandbox_fails_before_its_workspace(
    tmp_path: Path,
) -> None:
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = "hostnosandbox1"
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        driver.drive_claimed_run(
            layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
        )
        runs = RunStore(layout)
        run = runs.show_run(run_id)
        assert (run["state"], run["snapshot_status"], run["resumable"]) == (
            "failed",
            "failed",
            False,
        )
        assert _finished_reasons(runs, run_id) == ["sandbox_unavailable"]
        assert not layout.run_dir(run_id).exists()
    finally:
        layout.close()


def _running_host_run(
    layout: RunsLayout, run_id: str, *, invocation: str | None
) -> None:
    """One run left as a crash leaves it: worktree ready, worker running, its
    scope recorded."""
    runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
    runs.prepare_store()
    runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent="codex",
        worktree=str(layout.run_dir(run_id) / WORKTREE),
        base_sha="0" * 40,
        created_at="2026-01-01T00:00:00+00:00",
        prompt_digest=digest_text("SYNTHETIC-HOST-RECOVERY"),
    )
    claim = runs.claim_run(run_id)
    assert claim is not None
    os.close(layout.open_run_dir(run_id, create=True))
    runs.mark_worktree_ready(run_id)
    runs.record_scope_unit(run_id=run_id, turn_id=claim.turn_id, unit=_unit(run_id))
    if invocation is not None:
        runs.record_scope_invocation_id(
            run_id=run_id, turn_id=claim.turn_id, invocation_id=invocation
        )
    runs.mark_running(
        run_id=run_id,
        turn_id=claim.turn_id,
        turn_seq=claim.turn_seq,
        delivery=claim.delivery,
        started_at="2026-01-01T00:00:01+00:00",
        base_sha="0" * 40,
        message_at="2026-01-01T00:00:01+00:00",
        prompt_digest=claim.prompt_digest,
    )


def _recover(layout: RunsLayout) -> RunStore:
    runs = RunStore(layout)
    daemon.recover(layout, runs, RunsAudit(layout))
    return runs


@pytest.mark.parametrize(
    "label", ["drained", "will not drain", "bound to another service"]
)
def test_host_recovery_stops_the_recorded_scope_and_fails_closed_when_it_will_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    systemd = Systemd(root, monkeypatch)
    layout = _host_layout(root)
    run_id = "hostrecover1"
    try:
        _running_host_run(layout, run_id, invocation=INVOCATION)
        unit = _unit(run_id)
        if label == "bound to another service":
            systemd.scope(unit, populated=1, reply=_show(unit, binds="other.service"))
        else:
            systemd.scope(unit, populated=1, reply=_show(unit))
        if label == "drained":
            systemd.drains_on_kill()

        runs = _recover(layout)
        run = runs.show_run(run_id)
        kills = [call for call in systemd.calls() if call[0] == "kill"]
        if label == "drained":
            # The scope drained, so the settle went on to the snapshot, which
            # no Tier 1 host can take: the run fails for that instead.
            assert kills == [["kill", "--kill-whom=all", "--signal=SIGTERM", unit]], (
                systemd.calls()
            )
            assert _finished_reasons(runs, run_id) != [driver.SCOPE_UNDRAINED]
        elif label == "will not drain":
            assert [call[2:] for call in kills] == [
                ["--signal=SIGTERM", unit],
                ["--signal=SIGKILL", unit],
            ]
            assert _finished_reasons(runs, run_id) == [driver.SCOPE_UNDRAINED]
            assert runs.active_counts() == {"codex": 1}
            systemd.scope(unit, populated=0, reply=_show(unit))
            daemon.recover(layout, runs, RunsAudit(layout))
            assert runs.active_counts() == {}
        else:
            assert kills == [], "a foreign scope is never signalled"
            assert _finished_reasons(runs, run_id) == [driver.SCOPE_UNDRAINED]
        assert run["state"] == "failed"
        assert run["resumable"] is False
        # Nothing lists or globs units, in any case.
        assert not [
            call
            for call in systemd.calls()
            if "list-units" in call or any("*" in part for part in call)
        ]
    finally:
        layout.close()


def test_a_settled_run_whose_scope_still_holds_a_process_keeps_its_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host says which settled runs may still have a worker, not the
    reason each of them settled with.

    A version with no column for an unproved worker left the reason it wrote
    and nothing else, and a reason cannot answer whether a process is alive: a
    turn could settle `run_failed`, or with any ordinary worker error, and
    leave a worker running. So a start reads the host instead. A run scope
    cgroup that still holds a process is a worker of that run that is still
    alive, whatever its row says, and the run keeps its agent's slot until the
    pass that proves that worker gone gives the slot back.

    Nothing is signalled by a name read this way: the scope says which rows to
    hold, and every stop still goes to the unit a launch recorded.
    """
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    systemd = Systemd(root, monkeypatch)
    layout = _host_layout(root)
    run_id = "hostlegacy1"
    try:
        _running_host_run(layout, run_id, invocation=INVOCATION)
        unit = _unit(run_id)
        systemd.scope(unit, populated=1, reply=_show(unit))
        runs = RunStore(layout)
        active = runs.read_active_run(run_id)
        assert active is not None
        # The row an earlier version left: settled with a reason that says
        # nothing about the worker, and its slot given straight back.
        driver.fail_run(
            runs, run_id, active.turn_id, "run_failed", driver.MonotonicClock()
        )
        assert runs.active_counts() == {}, "the version that settled it counted none"

        daemon.recover(layout, runs, RunsAudit(layout))

        assert runs.active_counts() == {"codex": 1}, "the live scope holds the slot"

        systemd.scope(unit, populated=0, reply=_show(unit))
        daemon.recover(layout, runs, RunsAudit(layout))

        assert runs.active_counts() == {}, "the scope emptied, so the slot is free"
        assert not [
            call
            for call in systemd.calls()
            if "list-units" in call or any("*" in part for part in call)
        ]
    finally:
        layout.close()


def _legacy_live_run(
    layout: RunsLayout,
    systemd: "Systemd",
    run_id: str,
    *,
    display: tuple[int, str] | None,
) -> None:
    """A run an earlier version settled with its worker still alive: its own
    scope still holds a process and its slot was given straight back. With a
    display, its number and generation, its row still names the screen that
    worker may be drawing on."""
    _running_host_run(layout, run_id, invocation=INVOCATION)
    unit = _unit(run_id)
    systemd.scope(unit, populated=1, reply=_show(unit))
    runs = RunStore(layout)
    active = runs.read_active_run(run_id)
    assert active is not None
    if display is not None:
        with sqlite3.connect(layout.database) as conn:
            conn.execute(
                "UPDATE runs SET gui = 1, display = ?, display_generation = ? "
                "WHERE run_id = ?",
                (*display, run_id),
            )
    driver.fail_run(runs, run_id, active.turn_id, "run_failed", driver.MonotonicClock())
    assert runs.active_counts() == {}, "the version that settled it counted none"


def _legacy_scope(systemd: "Systemd", run_id: str) -> Path:
    return systemd.slice / _unit(run_id)


@pytest.mark.parametrize("fault", ["unlistable", "missing", "not cgroup v2"])
def test_a_start_that_cannot_list_the_run_scopes_proves_no_run_gone(
    fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing of the run scopes that could not be read is no answer at all.

    The listing is what says which settled runs may still have a worker, so a
    slice this root cannot list answered with no live run, and the start then
    treated a run whose scope still holds a process as one whose worker is
    gone: it stopped the display that worker may still be drawing on. A start
    that cannot read the listing has proved nothing, so it changes no settled
    row and stops no display until one reads.
    """
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    systemd = Systemd(root, monkeypatch)
    layout = _host_layout(root)
    run_id = "hostlegacy2"
    try:
        units = Units()
        displays = DisplayManager(
            directory=tmp_path / "displays", runner=units, x11=tmp_path, locks=tmp_path
        )
        monkeypatch.setattr(driver, "display_manager", lambda: displays)
        held = displays.start_reserved(displays.reserve(kind=RUN_KIND))
        screen = (display_number(held.display), held.generation)
        _legacy_live_run(layout, systemd, run_id, display=screen)
        runs = RunStore(layout)
        away = systemd.cgroup_root / "away"
        if fault == "unlistable":
            # Searchable, so the scope's own events stay readable, but not
            # listable: the one read the listing needs is the one that fails.
            systemd.slice.chmod(0o300)
        elif fault == "missing":
            systemd.slice.rename(away)
        else:
            # A slice that lists and has no `cgroup.events` of its own: another
            # cgroup version, whose scopes say nothing this root can read.
            events = systemd.slice / "cgroup.events"
            kept = events.read_text()
            events.unlink()
            _legacy_scope(systemd, run_id).rename(away)

        daemon.recover(layout, runs, RunsAudit(layout))

        assert units.units[held.unit] == "active", (
            "a worker nothing proved gone keeps the display it may be drawing on"
        )
        assert runs.named_displays() == {screen}

        if fault == "missing":
            away.rename(systemd.slice)
        elif fault == "not cgroup v2":
            away.rename(_legacy_scope(systemd, run_id))
            events.write_text(kept)
        systemd.slice.chmod(0o755)
        daemon.recover(layout, runs, RunsAudit(layout))

        assert runs.active_counts() == {"codex": 1}, "the live scope holds the slot"
        assert units.units[held.unit] == "active"
        assert runs.named_displays() == {screen}
    finally:
        if systemd.slice.exists():
            systemd.slice.chmod(0o755)
        layout.close()


def _queue_waiting_run(layout: RunsLayout, runs: RunStore, run_id: str) -> None:
    runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent="codex",
        worktree=str(layout.run_dir(run_id) / WORKTREE),
        base_sha="0" * 40,
        created_at="2026-01-01T00:00:02+00:00",
        prompt_digest=digest_text("SYNTHETIC-HOST-WAITING"),
    )


def _claim_loop(
    layout: RunsLayout,
    runs: RunStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    polls: int = 2,
) -> tuple[list[str], Callable[[], None]]:
    """The runs the daemon's claim loop started, in order, and a call that
    drives that loop for that many polls. Nothing is launched: a claimed run stays
    `starting`, which holds its slot as a launch would."""
    started: list[str] = []
    threads: dict = {}

    class Serving:
        def serving(self) -> bool:
            return True

    def loop() -> None:
        shutdown = daemon.Shutdown(60.0)
        polled = 0

        def sleep(_seconds: float) -> None:
            nonlocal polled
            polled += 1
            if polled == polls:
                shutdown.requested = True

        monkeypatch.setattr(daemon.time, "sleep", sleep)
        daemon._claim_until_stopped(
            layout,
            runs,
            RunsAudit(layout),
            RunsConfig({}, None),
            threads,
            shutdown,
            Serving(),
        )
        for thread in list(threads.values()):
            thread.join(timeout=10)

    def drive(_layout, _repo, claim, **_kwargs) -> None:
        started.append(claim.run_id)

    monkeypatch.setattr(daemon, "_notify", lambda _: None)
    monkeypatch.setattr(driver, "drive_claimed_run", drive)
    return started, loop


def test_a_slow_proof_pass_leaves_the_claim_loop_its_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next pass is due a second after the last one ended. Counted from its
    start, a pass that spent its budget was due again at once, and the loop did
    little else for as long as one display would not stop (3E-W-11)."""
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    Systemd(root, monkeypatch)
    layout = _host_layout(root)
    passes: list[float] = []

    def slow_pass(*_args: object, **_named: object) -> None:
        passes.append(time.monotonic())
        threading.Event().wait(daemon.WORKER_PROOF_SECONDS + 0.1)

    try:
        runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
        runs.prepare_store()
        monkeypatch.setattr(daemon, "_release_proven_workers", slow_pass)
        _, loop = _claim_loop(layout, runs, monkeypatch, polls=4)

        loop()

        assert len(passes) == 1
    finally:
        layout.close()


def test_the_claim_loop_claims_nothing_until_a_listing_of_the_scopes_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A daemon that cannot read the run scopes claims no run until a listing
    reads, and then holds every slot that listing names first.

    One worker per agent is the default, so a run of an agent whose earlier
    run's worker is still alive waits until that worker is proved gone. A
    daemon that cannot list the scopes cannot know which agents those are, so
    it starts nothing: a claim there would put a second worker beside a live
    one. The claim loop asks again on every proof pass, and the first listing
    that reads holds the slots it names before anything is claimed.
    """
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    systemd = Systemd(root, monkeypatch)
    layout = _host_layout(root)
    legacy = "hostlegacy3"
    waiting = "hostwaiting3"
    try:
        _legacy_live_run(layout, systemd, legacy, display=None)
        runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
        _queue_waiting_run(layout, runs, waiting)

        started, loop = _claim_loop(layout, runs, monkeypatch)
        systemd.slice.chmod(0o300)
        daemon.recover(layout, runs, RunsAudit(layout))

        loop()
        assert started == [], "no listing read, so nothing is claimed"
        assert runs.show_run(waiting)["state"] == "queued"

        systemd.slice.chmod(0o755)
        loop()
        assert started == [], "the listing names the live worker, which holds the slot"
        assert runs.active_counts() == {"codex": 1}

        systemd.scope(_unit(legacy), populated=0, reply=_show(_unit(legacy)))
        loop()
        assert started == [waiting], "the worker is proved gone, so its slot is free"
    finally:
        systemd.slice.chmod(0o755)
        layout.close()


@pytest.mark.parametrize("limit", [1, 2])
def test_a_run_resumed_before_a_listing_reads_keeps_its_live_workers_slot(
    limit: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume does not hide the worker an earlier turn left alive.

    The service answers while the scopes cannot be listed, so a client may
    resume a settled run whose worker is still alive. Its row is queued by the
    time a listing reads. Holding only settled rows then left that worker
    uncounted, and the loop started another run of the agent beside it. The
    resumed run is held like any other the listing names, and it is not
    claimed itself while its own earlier worker lives, whatever the limit.
    """
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    systemd = Systemd(root, monkeypatch)
    layout = _host_layout(root)
    legacy, waiting = "hostlegacy4", "hostwaiting4"
    try:
        _legacy_live_run(layout, systemd, legacy, display=None)
        with sqlite3.connect(layout.database) as conn:
            conn.execute("UPDATE runs SET state = 'interrupted', resumable = 1")
        runs = RunStore(
            layout,
            scheduler=RunsConfig(
                repos={},
                sandbox=None,
                agents={"codex": AgentConfig("codex", max_concurrent=limit)},
                max_concurrent=limit,
            ),
        )
        started, loop = _claim_loop(layout, runs, monkeypatch)
        systemd.slice.chmod(0o300)
        daemon.recover(layout, runs, RunsAudit(layout))
        runs.queue_turn(
            run_id=legacy,
            action=Action.RESUME,
            prompt="SYNTHETIC-HOST-RESUME",
            prompt_digest=digest_text("SYNTHETIC-HOST-RESUME"),
            created_at="2026-01-01T00:00:02+00:00",
        )
        _queue_waiting_run(layout, runs, waiting)

        systemd.slice.chmod(0o755)
        loop()

        # One slot is the live worker's, so only a second slot is free.
        assert started == [waiting][: limit - 1]
        assert [held.run_id for held in runs.held_workers()] == [legacy]

        systemd.scope(_unit(legacy), populated=0, reply=_show(_unit(legacy)))
        loop()
        assert legacy in started, "its worker is proved gone, so it may start"
    finally:
        systemd.slice.chmod(0o755)
        layout.close()


def test_a_resumed_run_waits_for_the_thread_of_its_last_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One thread at a time has a run, and what a client queued stays queued.

    A turn settles its run first, and then its thread gives back the display
    and the worker lock. A client that resumes in between finds a settled run,
    and the loop claimed it at once: the second thread met a row that still
    named the display, or a lock still taken, and failed the run. The run now
    waits for the thread. When that thread ends, the run it leaves is queued,
    which is not a run it dropped, so the message queued behind the resume is
    not cancelled.
    """
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    Systemd(root, monkeypatch)
    layout = _host_layout(root)
    run_id = "hostresumed5"
    settled, let_go = threading.Event(), threading.Event()
    first: list[threading.Thread] = []
    turns: list[list[str]] = []
    try:
        runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
        runs.prepare_store()
        _queue_waiting_run(layout, runs, run_id)

        def drive(_layout, _repo, claim, **_kwargs) -> None:
            with sqlite3.connect(layout.database) as conn:
                states = conn.execute("SELECT state FROM turns ORDER BY seq")
                turns.append([str(row[0]) for row in states])
                if len(turns) > 1:
                    return
                first.append(threading.current_thread())
                conn.execute(
                    "UPDATE runs SET state = 'interrupted', resumable = 1, "
                    "snapshot_status = 'verified'"
                )
                conn.execute("UPDATE turns SET state = 'interrupted'")
            for action in (Action.RESUME, Action.MESSAGE):
                runs.queue_turn(
                    run_id=run_id,
                    action=action,
                    prompt=f"SYNTHETIC-HOST-{action}",
                    prompt_digest=digest_text(f"SYNTHETIC-HOST-{action}"),
                    created_at="2026-01-01T00:00:03+00:00",
                )
            settled.set()
            let_go.wait(timeout=20)

        shutdown = daemon.Shutdown(60.0)
        threads: dict[str, threading.Thread] = {}
        polls = 0
        while_held: list[bool] = []

        def sleep(_seconds: float) -> None:
            nonlocal polls
            polls += 1
            assert settled.wait(timeout=20)
            shutdown.requested = polls == 5

        def live_runs(threads: dict[str, threading.Thread]) -> set[str]:
            if polls == 2 and not let_go.is_set():
                # Two passes met the queued run beside its live thread. That
                # thread ends here, between a pass's claims and its settle of
                # the runs whose thread has ended.
                while_held.append(threads.get(run_id) is first[0])
                let_go.set()
                first[0].join(timeout=20)
            return listed(threads)

        class Serving:
            def serving(self) -> bool:
                return True

        listed = daemon.live_runs
        monkeypatch.setattr(daemon, "live_runs", live_runs)
        monkeypatch.setattr(daemon.time, "sleep", sleep)
        monkeypatch.setattr(daemon, "_notify", lambda _: None)
        monkeypatch.setattr(driver, "drive_claimed_run", drive)
        daemon._claim_until_stopped(
            layout,
            runs,
            RunsAudit(layout),
            RunsConfig({}, None),
            threads,
            shutdown,
            Serving(),
        )
        for thread in list(threads.values()):
            thread.join(timeout=20)

        assert while_held == [True], "a second thread started beside the first"
        assert turns == [["queued"], ["interrupted", "queued", "queued"]]
    finally:
        let_go.set()
        layout.close()


def test_a_local_worker_that_outlives_a_failed_handshake_keeps_its_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch that fails after its worker started still has a worker.

    The session never came back, so the driver had no process to ask about,
    and a drain with no process to ask about answers proved. The slot came
    free beside a worker the adapter had failed to end.
    """
    from romper.runs.adapters import codex

    root = tmp_path / "local-root"
    root.mkdir(0o700)
    repo, base_sha = _seeded_repo(root)
    layout = RunsLayout.local(root)
    run_id = "localhandshake1"
    workers: list[subprocess.Popen[bytes]] = []

    def silent_worker(**_kwargs: object) -> subprocess.Popen[bytes]:
        workers.append(
            subprocess.Popen(
                [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                start_new_session=True,
            )
        )
        return workers[-1]

    monkeypatch.setattr(launcher, "start_worker", silent_worker)
    monkeypatch.setattr(codex, "FIXTURE_TIMEOUT_SECONDS", 0.3)
    # A process the kernel will not end yet, which no signal of ours can show.
    monkeypatch.setattr(codex, "_reap_process_group", lambda proc: None)
    monkeypatch.setattr(driver, "SCOPE_GRACE_SECONDS", 0.2)
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        driver.drive_claimed_run(
            layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
        )
        runs = RunStore(layout)
        assert len(workers) == 1 and workers[0].poll() is None
        assert runs.show_run(run_id)["state"] == "failed"
        assert runs.active_counts() == {"codex": 1}, "a live worker keeps its slot"
    finally:
        for worker in workers:
            worker.kill()
            worker.communicate()
        layout.close()


def test_host_recovery_only_reads_the_unit_the_launch_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _host_root(tmp_path)
    _mkdir(_mkdir(_mkdir(root / "var", 0o755) / "log", 0o755) / "romper", 0o700)
    systemd = Systemd(root, monkeypatch)
    layout = _host_layout(root)
    run_id = "hostrecover2"
    try:
        _running_host_run(layout, run_id, invocation=INVOCATION)
        unit = _unit(run_id)
        systemd.scope(unit, populated=1, reply=_show(unit))
        systemd.drains_on_kill()
        _recover(layout)
        assert {call[-1] for call in systemd.calls()} == {unit}
    finally:
        layout.close()


def test_a_local_run_has_no_scope_and_asks_systemd_nothing(tmp_path: Path) -> None:
    layout = RunsLayout.local(_mkdir(tmp_path / "local", 0o700))
    try:
        runs = RunStore(layout)
        assert (
            driver.start_scope(layout, runs, run_id="local1", turn_id=1, turn_seq=1)
            is None
        )
        assert driver.drain_scope(layout, None, None) is None
    finally:
        layout.close()

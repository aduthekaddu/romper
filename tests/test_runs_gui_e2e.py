"""A run that asks for a screen gets one display, and no run can reach another's.

The display a GUI run gets is reserved before it exists, recorded on the run's
row before its unit starts, and released once, by the run that holds it. What
the worker sees of X is one socket inside its own `/tmp` and one cookie, so the
two sandbox tests here are the decider for `DISPLAY=:<N>`: the first proves a
worker reaches its own display, and the second proves the same worker reaches
neither a sibling's socket nor its abstract address.
"""

import contextlib
import errno
import json
import os
import secrets
import signal
import socket as socket_module
import sqlite3
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS
from test_display_reserve import Units
from test_runs_core_e2e import LocalRunsEnv, _cli_payload, _run_git
from test_runs_host_launch import _claim_loop
from test_runs_host_layout import _host_layout, _host_logs_dir, _host_root
from test_runs_sandbox_e2e import (
    REQUIRE_SANDBOX_ENV,
    SANDBOX_BINARY_ENV,
    _sandbox_unavailable,
)

from romper import display as display_module
from romper.display import DisplayManager
from romper.runs import (
    AgentConfig,
    GuiConfig,
    RepoConfig,
    RunError,
    RunsConfig,
    launcher,
    parse_runs_table,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.driver import MonotonicClock
from romper.runs.launcher import DisplayLease
from romper.runs.layout import RunsLayout
from romper.runs.store import RunStore
from romper.runs.transitions import Action

pytest_plugins = ["test_runs_core_e2e"]

REPOS = {"scratch": {"path": "/repos/scratch", "base_ref": "refs/heads/main"}}
PROMPT = "draw something"
# A screen small enough to start in a test and large enough for xdpyinfo to
# report a size at all.
TEST_SCREEN = "320x240x24"
XVFB_READY_SECONDS = 20.0
# The abstract address every X server binds beside its filesystem socket. A
# worker in its own network namespace owns its own abstract namespace, so this
# address reaches nothing of the host.
SOCKET_LISTING = "import os\nprint(*sorted(os.listdir('/tmp/.X11-unix')))\n"
ABSTRACT_PROBE = (
    "import socket, sys\n"
    "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
    "try:\n"
    "    s.connect('\\0/tmp/.X11-unix/X' + sys.argv[1])\n"
    "except OSError as error:\n"
    "    print(error.errno)\n"
    "else:\n"
    "    print('connected')\n"
)


class FakeDisplays:
    """The one allocator, as the run path uses it: a reservation, a unit start
    that makes the display's socket and cookie, and a stop that checks what the
    caller holds. It records every call, so a test can read the order."""

    def __init__(self, root: Path, *, uid: int | None = None) -> None:
        self.x11 = root / ".X11-unix"
        self.x11.mkdir(parents=True)
        self.runtime = root / "runtime"
        self.runtime.mkdir()
        self.uid = os.geteuid() if uid is None else uid
        self.sessions: dict[str, display_module.DisplaySession] = {}
        self.calls: list[tuple[str, object]] = []
        self.sockets: list[socket_module.socket] = []
        self.on_start = None
        # Whether `systemctl stop` refuses. The real manager raises before it
        # removes the record, so a refused stop leaves the display held.
        self.fail_stop = False
        # The invocation the display's unit is running, as systemd reports it.
        self.invocation = "b" * 32

    def reserve(self, *, kind, display=None, env=None):
        assert kind == display_module.RUN_KIND
        number = 78 + len(self.sessions)
        name = display or f":{number}"
        record = display_module.DisplaySession(
            name,
            display_module.display_unit(name, kind),
            str(self.runtime),
            str(self.runtime / f"Xauthority{display_module.display_number(name)}"),
            None,
            secrets.token_hex(16),
            kind,
        )
        self.sessions[name] = record
        self.calls.append(("reserve", (name, env)))
        return record

    def records(self, kind):
        return [one for one in self.sessions.values() if one.kind == kind]

    def record(self, display):
        return self.sessions.get(display)

    def start_reserved(self, record):
        self.calls.append(("start", record.display))
        if self.on_start is not None:
            self.on_start(record)
        number = display_module.display_number(record.display)
        listener = socket_module.socket(socket_module.AF_UNIX)
        listener.bind(str(self.x11 / f"X{number}"))
        listener.listen(1)
        self.sockets.append(listener)
        Path(record.authority).write_bytes(b"cookie")
        Path(record.authority).chmod(0o600)
        return record

    def unit_invocation_id(self, unit):
        self.calls.append(("invocation", unit))
        return self.invocation

    def unit_is_active(self, unit, invocation_id):
        return True

    def stop(self, display, *, expected_generation=None, kind=None, timeout=None):
        record = self.sessions.get(display)
        if record is None:
            raise ValueError("display is not managed by romper")
        if kind is not None and record.kind != kind:
            raise ValueError(f"{display} is not a {kind} display")
        if expected_generation is not None and record.generation != expected_generation:
            raise ValueError(f"{display} is not the display the caller was given")
        self.calls.append(("stop", display))
        if self.fail_stop:
            raise ValueError("display lifecycle command failed")
        del self.sessions[display]

    def close(self) -> None:
        for listener in self.sockets:
            listener.close()


@pytest.fixture
def displays(tmp_path, monkeypatch):
    from romper.runs import driver

    fake = FakeDisplays(tmp_path / "displays")
    monkeypatch.setattr(driver, "display_manager", lambda: fake)
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def gui_runs_env(unserved_runs_env: LocalRunsEnv) -> LocalRunsEnv:
    """A root with no daemon, whose base is the scratch repository's own head.

    The name is its own because another test module registers this one in
    `pytest_plugins`, which makes every fixture here session-wide: `runs_env`
    would then take the name of the core module's served root and hand every
    later test a root with no daemon.
    """
    env = unserved_runs_env
    # The cgroup v2 slice every host has, which a recorder's end is read from.
    system = RunsLayout.local(env.local_root).cgroup_root / "system.slice"
    system.mkdir(parents=True)
    (system / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    base_sha = _run_git(
        env.scratch_repo, "rev-parse", "HEAD", ceiling=env.local_root
    ).stdout.strip()
    return replace(env, base_sha=base_sha)


@pytest.fixture
def gui_store(gui_runs_env: LocalRunsEnv):
    layout = RunsLayout.local(gui_runs_env.local_root)
    runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
    runs.prepare_store()
    try:
        yield layout, runs, gui_runs_env
    finally:
        layout.close()


def _gui_run(layout: RunsLayout, runs: RunStore, env: LocalRunsEnv) -> str:
    run_id = secrets.token_hex(8)
    created = runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent="codex",
        worktree=str(layout.run_dir(run_id) / "worktree"),
        base_sha=env.base_sha,
        created_at=MonotonicClock().now(),
        prompt_digest=digest_text(PROMPT),
        gui=True,
    )
    assert created.claimed
    return run_id


def _row(runs: RunStore, run_id: str) -> tuple[int, int | None, str | None]:
    with runs._read_conn() as conn:
        row = conn.execute(
            "SELECT gui, display, display_generation FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    return int(row["gui"]), row["display"], row["display_generation"]


def _enable_gui(env: LocalRunsEnv, size: str = "1280x800") -> None:
    with env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(f'\n[runs.gui]\nenabled = true\nsize = "{size}"\n')


def _create_gui(env: LocalRunsEnv, *, gui: bool = True) -> dict[str, object]:
    _, payload = _cli_payload(
        env,
        [
            "run",
            "create",
            "--repo",
            "scratch",
            "--agent",
            "codex",
            "--prompt",
            PROMPT,
            *(["--gui"] if gui else []),
            "--json",
            "--config",
            str(env.config_path),
            "--local-root",
            str(env.local_root),
        ],
    )
    return payload


def test_the_gui_table_is_off_by_default_and_checks_its_keys() -> None:
    assert parse_runs_table({"repos": REPOS}) is not None
    with pytest.raises(RunError) as unknown:
        parse_runs_table({"repos": REPOS, "gui": {"enabled": True, "stream": 1}})
    assert unknown.value.code == "invalid_config"
    for table in ({"enabled": "yes"}, {"size": "huge"}, {"size": 1280}):
        with pytest.raises(RunError) as err:
            parse_runs_table({"repos": REPOS, "gui": table})
        assert err.value.code == "invalid_config"
        assert "runs.gui" in str(err.value)


def test_gui_run_without_the_config_gate_refuses_gui_unavailable(
    gui_runs_env: LocalRunsEnv,
) -> None:
    """A screen is a second kind of resource on the host, so the request alone
    is not enough: a root that never configured one refuses before anything is
    stored or audited as a create."""
    refused = _create_gui(gui_runs_env)
    assert refused["error"] == "gui_unavailable", refused
    audit = gui_runs_env.audit_log.read_text(encoding="utf-8")
    assert "gui_unavailable" in audit
    assert '"outcome":"denied"' in audit
    _enable_gui(gui_runs_env)
    # With the gate open the request still refuses, because this root is a
    # local one and has no display unit either way. A headless request on the
    # same root passes every screen check and refuses for the only other
    # reason this root has: no daemon owns its runs.
    assert _create_gui(gui_runs_env)["error"] == "gui_unavailable"
    assert _create_gui(gui_runs_env, gui=False)["error"] == "daemon_unavailable"


def test_a_local_root_refuses_a_gui_run_before_anything_is_stored(
    gui_runs_env: LocalRunsEnv,
) -> None:
    """A display is a systemd unit running as the run account, which a local
    root has neither of, so the request is refused where it was asked for.

    Before this, a local root with the gate open stored the run, let the daemon
    claim it and build its worktree, and refused `gui_unavailable` at the
    acquire, which no audit record of the create said anything about.
    """
    _enable_gui(gui_runs_env)
    refused = _create_gui(gui_runs_env)
    assert refused["error"] == "gui_unavailable", refused
    assert "local root" in str(refused["message"]), refused
    denied = [
        json.loads(line)
        for line in gui_runs_env.audit_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [one["reason"] for one in denied] == ["gui_unavailable"]
    assert denied[0]["outcome"] == "denied"
    assert denied[0]["action"] == "create"


def _reserve(manager, env: LocalRunsEnv, *, key: str, gui: bool):
    return manager._reserve_run(
        repo=RepoConfig(
            slug="scratch", path=env.scratch_repo, base_ref="refs/heads/main"
        ),
        agent="codex",
        worker="codex",
        prompt=PROMPT,
        audit_time=MonotonicClock().now(),
        idempotency_key=key,
        actor="local-cli",
        gui=gui,
    )


def test_a_release_whose_stop_failed_keeps_the_display_on_the_row(
    displays, gui_store
) -> None:
    """A display the stop could not end stays this run's, so something asks
    again.

    The row is the only record that asks for the stop: the manager removes the
    display's own record only after `systemctl stop` returns, so clearing the
    row after a refused stop leaves a server running and a number taken that
    nothing names. Before this, the row was cleared whatever the stop did.
    """
    from romper.runs import driver

    layout, runs, env = gui_store
    run_id = _gui_run(layout, runs, env)
    lease = driver.acquire_display(
        layout, runs, run_id=run_id, gui=GuiConfig(enabled=True)
    )
    displays.fail_stop = True
    assert not driver.release_display(
        runs, run_id=run_id, number=lease.display, generation=lease.generation
    )
    assert _row(runs, run_id) == (1, lease.display, lease.generation)
    assert displays.records(display_module.RUN_KIND) == [
        displays.sessions[f":{lease.display}"]
    ]

    # The next release ends it, and only then does the row stop naming it.
    displays.fail_stop = False
    assert driver.release_display(
        runs, run_id=run_id, number=lease.display, generation=lease.generation
    )
    assert _row(runs, run_id) == (1, None, None)
    assert displays.records(display_module.RUN_KIND) == []


def test_an_acquire_that_could_not_undo_its_start_leaves_the_row_to_say_so(
    displays, gui_store
) -> None:
    """A display this run was given and could not give back is still named by
    its row, so the run's settle and the next start both find it."""
    from romper.runs import driver

    layout, runs, env = gui_store
    run_id = _gui_run(layout, runs, env)

    def fail(record):
        displays.fail_stop = True
        raise OSError("the display unit did not start")

    displays.on_start = fail
    with pytest.raises(OSError):
        driver.acquire_display(layout, runs, run_id=run_id, gui=GuiConfig(enabled=True))
    record = displays.sessions[":78"]
    assert _row(runs, run_id) == (1, 78, record.generation)
    assert displays.records(display_module.RUN_KIND) == [record]


def test_a_screen_is_part_of_what_an_idempotency_key_asked_for(
    gui_store, monkeypatch
) -> None:
    """One key cannot name two different requests, and a screen is part of the
    request: a GUI create that reuses a headless key is a conflict, not a
    replay of the headless run. A retry of the headless request itself still
    replays, because its identity did not change.
    """
    from romper.runs.manager import LocalRunManager

    layout, _, env = gui_store
    monkeypatch.setattr(LocalRunManager, "_require_daemon", lambda _: None)
    manager = LocalRunManager(layout)
    first = _reserve(manager, env, key="one-key", gui=False)
    assert not first.replayed
    retried = _reserve(manager, env, key="one-key", gui=False)
    assert retried.replayed
    assert retried.run["run_id"] == first.run["run_id"]

    with pytest.raises(RunError) as conflict:
        _reserve(manager, env, key="one-key", gui=True)
    assert conflict.value.code == "idempotency_conflict"
    # The other way round is a conflict too, and the GUI run is its own run.
    with_screen = _reserve(manager, env, key="other-key", gui=True)
    assert not with_screen.replayed
    assert _reserve(manager, env, key="other-key", gui=True).replayed
    with pytest.raises(RunError) as reversed_conflict:
        _reserve(manager, env, key="other-key", gui=False)
    assert reversed_conflict.value.code == "idempotency_conflict"
    assert with_screen.run["run_id"] != first.run["run_id"]


def test_a_headless_request_keeps_the_identity_it_was_stored_with() -> None:
    """A key a store already holds was bound to a headless digest, so that
    digest cannot move: a screen is a field the payload carries only when the
    request asked for one."""
    from romper.runs.manager import _create_request_digest

    repo = RepoConfig(
        slug="scratch", path=Path("/repos/scratch"), base_ref="refs/heads/main"
    )
    assert (
        _create_request_digest(repo=repo, agent="codex", prompt=PROMPT)
        == "3578f84fb651ceea9840bd9cf804f40bc8879a0a6ff407ef4139aace3a21c5e3"
    )
    assert _create_request_digest(
        repo=repo, agent="codex", prompt=PROMPT, gui=True
    ) != _create_request_digest(repo=repo, agent="codex", prompt=PROMPT)


def test_a_launch_is_held_to_the_socket_and_cookie_it_checked(
    displays, gui_store
) -> None:
    """A worker is given the display's own socket and cookie, not two names.

    The invocation check runs before a launch, and then bubblewrap resolves
    the socket's path and the cookie is read from its path, so a unit that
    was replaced between the two steps would have handed the worker whatever
    answered to those names. The lease carries the descriptors the acquire
    checked, which is the data shape the plan's 3.5 asks for (`xauth_fd`).
    """
    from romper.runs import driver

    layout, runs, env = gui_store
    run_id = _gui_run(layout, runs, env)
    lease = driver.acquire_display(
        layout, runs, run_id=run_id, gui=GuiConfig(enabled=True)
    )
    socket_path = displays.x11 / "X78"
    first = socket_path.stat().st_ino
    cookie = Path(lease.authority).read_bytes()

    # The display's unit is replaced under both names: a new socket at the
    # same path, and a new cookie file where the old one was.
    socket_path.unlink()
    listener = socket_module.socket(socket_module.AF_UNIX)
    listener.bind(str(socket_path))
    listener.listen(1)
    displays.sockets.append(listener)
    # The helper removes the old cookie before it writes a new one, so a
    # restarted unit leaves another file under the same name.
    Path(lease.authority).unlink()
    Path(lease.authority).write_bytes(b"another unit's cookie")
    assert socket_path.stat().st_ino != first

    # The cookie the worker is given is the one the acquire read, and the
    # socket it binds is the one the acquire checked.
    cookie_fd = launcher.display_cookie_fd(lease)
    try:
        assert os.pread(cookie_fd, len(cookie) + 32, 0) == cookie
        argv = launcher.display_argv(lease, cookie_fd)
        assert str(socket_path) not in argv
        assert f"/proc/self/fd/{lease.socket_fd}" in argv
        assert os.fstat(lease.socket_fd).st_ino == first
    finally:
        os.close(cookie_fd)
    lease.close()


def test_display_record_written_before_the_unit_starts(displays, gui_store) -> None:
    from romper.runs import driver

    layout, runs, env = gui_store
    run_id = _gui_run(layout, runs, env)
    seen: list[tuple[int, int | None, str | None]] = []
    displays.on_start = lambda record: seen.append(_row(runs, run_id))
    assert _row(runs, run_id) == (1, None, None)
    lease = driver.acquire_display(
        layout, runs, run_id=run_id, gui=GuiConfig(enabled=True)
    )
    assert seen == [(1, 78, lease.generation)]
    assert [name for name, _ in displays.calls][:2] == ["reserve", "start"]
    assert lease.display == 78
    assert lease.socket == displays.x11 / "X78"
    assert _row(runs, run_id) == (1, 78, lease.generation)


def test_the_display_unit_is_asked_for_the_configured_size(displays, gui_store):
    from romper.runs import driver

    layout, runs, env = gui_store
    run_id = _gui_run(layout, runs, env)
    driver.acquire_display(
        layout, runs, run_id=run_id, gui=GuiConfig(enabled=True, size="800x600")
    )
    assert displays.calls[0] == (
        "reserve",
        (":78", {"ROMPER_RUN_DISPLAY_SIZE": "800x600"}),
    )


def test_display_is_released_once_and_only_by_its_run(displays, gui_store) -> None:
    from romper.runs import daemon, driver

    layout, runs, env = gui_store
    run_id = _gui_run(layout, runs, env)
    lease = driver.acquire_display(
        layout, runs, run_id=run_id, gui=GuiConfig(enabled=True)
    )
    other = _gui_run(layout, runs, env)
    stolen = driver.acquire_display(
        layout, runs, run_id=other, gui=GuiConfig(enabled=True)
    )

    # The generation the row holds is the one the display was reserved with, so
    # a run that names another run's number stops nothing.
    with pytest.raises(ValueError):
        displays.stop(
            f":{stolen.display}",
            expected_generation=lease.generation,
            kind=display_module.RUN_KIND,
        )

    assert driver.release_display(
        runs, run_id=run_id, number=lease.display, generation=lease.generation
    )
    assert _row(runs, run_id) == (1, None, None)
    assert ("stop", ":78") in displays.calls
    # Released once: the second release has no row to clear and stops nothing.
    before = list(displays.calls)
    assert not driver.release_display(
        runs, run_id=run_id, number=lease.display, generation=lease.generation
    )
    assert displays.calls == before

    # A daemon that ends while the other run holds its display settles that
    # run on its next start, and the display goes with it.
    daemon._release_recorded_display(runs, runs.read_active_run(other))
    assert ("stop", ":79") in displays.calls
    assert _row(runs, other) == (1, None, None)


def test_a_launch_is_refused_when_the_display_changed_under_the_run(
    displays, gui_store
) -> None:
    """A turn binds its display's socket again, so the unit must still be
    running the invocation that made it."""
    from romper.runs import driver

    layout, runs, env = gui_store
    run_id = _gui_run(layout, runs, env)
    lease = driver.acquire_display(
        layout, runs, run_id=run_id, gui=GuiConfig(enabled=True)
    )
    driver.check_display_live(lease)
    displays.invocation = "e" * 32
    with pytest.raises(RunError) as refused:
        driver.check_display_live(lease)
    assert refused.value.code == "display_unavailable"


@pytest.fixture
def host_displays(tmp_path, monkeypatch):
    """A host root with no daemon, and the one allocator with a state
    directory, an X11 directory and a systemd of this test's own."""
    from romper.runs import driver

    x11 = tmp_path / "x11" / ".X11-unix"
    x11.mkdir(parents=True)
    manager = DisplayManager(
        directory=tmp_path / "displays", runner=Units(), x11=x11, locks=x11.parent
    )
    monkeypatch.setattr(driver, "display_manager", lambda: manager)
    root = _host_root(tmp_path)
    logs = _host_logs_dir(root, log_mode=0o755)
    layout = _host_layout(root)
    try:
        runs = RunStore(
            layout,
            scheduler=RunsConfig(
                repos={},
                sandbox=None,
                agents={"codex": AgentConfig("codex", max_concurrent=2)},
            ),
        )
        runs.prepare_store()
        yield layout, runs, manager, logs / "runs-audit.jsonl"
    finally:
        layout.close()


def _claimed_gui_run(layout: RunsLayout, runs: RunStore) -> str:
    run_id = secrets.token_hex(8)
    runs.create_run(
        run_id=run_id,
        repo="scratch",
        agent="codex",
        worktree=str(layout.run_dir(run_id) / "worktree"),
        base_sha="a" * 40,
        created_at=MonotonicClock().now(),
        prompt_digest=digest_text(PROMPT),
        gui=True,
    )
    assert runs.claim_run(run_id) is not None
    return run_id


def _killed_inside_acquire(layout, runs, run_id: str, victim, name: str) -> None:
    """Give this run a display in a child process, and kill the child with
    SIGKILL the moment it calls `victim.<name>`: the state a daemon killed at
    that point leaves, with no handler of its own left to run."""
    from romper.runs import driver

    child = os.fork()
    if child == 0:
        try:
            setattr(victim, name, lambda *_, **__: os.kill(os.getpid(), signal.SIGKILL))
            driver.acquire_display(
                layout, runs, run_id=run_id, gui=GuiConfig(enabled=True)
            )
        finally:
            os._exit(1)
    _, status = os.waitpid(child, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL


def _released(audit_log: Path) -> list[tuple[str, int]]:
    """Who released which run display, as the audit records it. A log that
    does not exist is a daemon that recorded nothing at all."""
    if not audit_log.exists():
        return []
    records = [json.loads(line) for line in audit_log.read_text().splitlines()]
    return [
        (record["actor"], record["display"])
        for record in records
        if record["action"] == "release_display"
    ]


def test_a_display_record_no_active_run_names_is_released_at_the_next_start(
    host_displays,
) -> None:
    """A run display belongs to an active run only. A run's display record is
    its lease, and it is written before the run's row names it. A daemon killed
    between the two leaves a record no row names and nothing else would
    release, so the next start releases it, records that in the audit, and the
    number is free again. A record an active run names is that run's own: it
    survives a start whose stop came before that run's settle, and goes with
    the settle, after its worker is gone."""
    from romper.runs import daemon

    layout, runs, manager, audit_log = host_displays
    orphaned = _claimed_gui_run(layout, runs)
    held = _claimed_gui_run(layout, runs)
    _killed_inside_acquire(layout, runs, orphaned, runs, "record_display")
    _killed_inside_acquire(layout, runs, held, manager, "start_reserved")
    assert _row(runs, orphaned) == (1, None, None)
    assert _row(runs, held)[1] == 79

    # The flag the stop's handler sets, without the timers it starts.
    stop = daemon.Shutdown(60.0)
    stop.requested = True
    daemon.recover(layout, runs, RunsAudit(layout), shutdown=stop)

    left = manager.records(display_module.RUN_KIND)
    assert _row(runs, held)[1] == 79
    assert [record.display for record in left] == [":79"]
    assert _released(audit_log) == [("daemon", 78)]

    daemon.recover(layout, runs, RunsAudit(layout))

    assert _row(runs, held) == (1, None, None)
    assert manager.reserve(kind=display_module.RUN_KIND).display == ":78"
    assert _released(audit_log) == [("daemon", 78)]


def test_a_settled_run_s_display_is_released_at_the_next_start(
    host_displays,
) -> None:
    """A run display belongs to an active run only. A daemon killed after a
    turn settled its run and before the run's own thread released the display
    leaves a settled row that still names it, so the next start stops the
    display, records that in the audit and clears the row, and the number is
    free again."""
    from romper.runs import daemon, driver

    layout, runs, manager, audit_log = host_displays
    run_id = _claimed_gui_run(layout, runs)
    record = manager.reserve(kind=display_module.RUN_KIND)
    runs.record_display(run_id=run_id, display=78, generation=record.generation)
    manager.start_reserved(record)
    turn_id = runs.read_active_run(run_id).turn_id
    driver.fail_run(runs, run_id, turn_id, "worker_failed", MonotonicClock())
    assert runs.read_active_run(run_id) is None
    assert manager.runner.units[record.unit] == "active"

    daemon.recover(layout, runs, RunsAudit(layout))

    assert manager.runner.units[record.unit] == "inactive"
    assert manager.records(display_module.RUN_KIND) == []
    assert _row(runs, run_id) == (1, None, None)
    assert manager.reserve(kind=display_module.RUN_KIND).display == ":78"
    assert _released(audit_log) == [("daemon", 78)]


def test_a_settled_run_keeps_its_display_until_its_worker_is_proved_gone(
    host_displays,
) -> None:
    """A display stays held for as long as its worker may still be alive.

    A run that settled with a worker nothing proved gone keeps its agent's
    slot, and the pass that proves the exit is what gives the slot back. A
    worker that may be alive may still be drawing, so its display is the same
    question and gets the same answer: the start that cannot prove the worker
    gone leaves the display running and the row naming exactly the one to end
    (entry 43), and the pass that frees the slot releases it.

    Releasing it earlier stops the server a live worker is drawing on and
    hands that number to the next run, which would then share a screen with a
    process of the run before it.
    """
    from romper.runs import daemon, driver

    layout, runs, manager, audit_log = host_displays
    run_id = _claimed_gui_run(layout, runs)
    record = manager.reserve(kind=display_module.RUN_KIND)
    runs.record_display(run_id=run_id, display=78, generation=record.generation)
    manager.start_reserved(record)
    turn_id = runs.read_active_run(run_id).turn_id
    run_dir_fd = layout.open_run_dir(run_id, create=True)
    lock_fd = driver.take_worker_lock(layout, run_dir_fd)
    try:
        driver.fail_run(
            runs,
            run_id,
            turn_id,
            driver.SCOPE_UNDRAINED,
            MonotonicClock(),
            worker_held=True,
        )
        assert runs.active_counts() == {"codex": 1}, "the slot is held"

        daemon.recover(layout, runs, RunsAudit(layout))

        # The worker still holds the run's lock, so nothing proved it gone.
        assert runs.active_counts() == {"codex": 1}
        assert manager.runner.units[record.unit] == "active"
        assert _row(runs, run_id) == (1, 78, record.generation)
        assert _released(audit_log) == []
    finally:
        os.close(lock_fd)
        os.close(run_dir_fd)

    daemon.recover(layout, runs, RunsAudit(layout))

    # The lock is free, so one pass proves the worker gone, releases the
    # display it drew on and gives the slot back. The number is free again.
    assert runs.active_counts() == {}
    assert manager.runner.units[record.unit] == "inactive"
    assert _row(runs, run_id) == (1, None, None)
    assert manager.reserve(kind=display_module.RUN_KIND).display == ":78"
    # The release is this run's own, as its settle's would have been, so the
    # audit's line for a display no run named is not written for it.
    assert _released(audit_log) == []


def _resumed_gui_run(layout, runs, manager, *, live: bool) -> tuple[str, str, Path]:
    """A run whose first turn had a screen and that a client has resumed since:
    queued again, its row naming display 78 still. `live` says whether a
    process is left in the scope of that first turn, which then holds the slot.
    Answers the run, the display's unit and the scope's cgroup."""
    from romper.runs import driver

    run_id = _claimed_gui_run(layout, runs)
    record = manager.reserve(kind=display_module.RUN_KIND)
    runs.record_display(run_id=run_id, display=78, generation=record.generation)
    manager.start_reserved(record)
    turn_id = runs.read_active_run(run_id).turn_id
    unit = f"romper-run-{run_id}-1.scope"
    runs.mark_worktree_ready(run_id)
    runs.record_scope_unit(run_id=run_id, turn_id=turn_id, unit=unit)
    scope = layout.cgroup_root / "system.slice" / unit
    scope.mkdir()
    (scope / "cgroup.events").write_text(f"populated {int(live)}\nfrozen 0\n")
    driver.fail_run(
        runs, run_id, turn_id, "worker_failed", MonotonicClock(), worker_held=live
    )
    with sqlite3.connect(layout.database) as conn:
        conn.execute("UPDATE runs SET state = 'interrupted', resumable = 1")
    runs.queue_turn(
        run_id=run_id,
        action=Action.RESUME,
        prompt=PROMPT,
        prompt_digest=digest_text(PROMPT),
        created_at=MonotonicClock().now(),
    )
    return run_id, record.unit, scope


@pytest.mark.parametrize("by", ["a start", "a start with no listing", "a stop"])
def test_a_resumed_run_keeps_the_display_its_last_worker_may_draw_on(
    host_displays, by: str
) -> None:
    """A resume does not give away the screen of a worker still alive.

    A resumed run is queued, and the turn it waits with has no scope and no
    worker of its own. So a start and a stop that asked that turn about its
    worker read that there was none, and stopped the display under the worker
    the turn before it left. The row says the slot is held, and the pass that
    proves that worker gone is what gives both back (entries 54 and 55).
    """
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    run_id, unit, scope = _resumed_gui_run(layout, runs, manager, live=True)
    if by == "a stop":
        stop = daemon.Shutdown(60.0)
        stop.deadline = time.monotonic() + 60.0
        daemon.shut_down(layout, runs, RunsAudit(layout), {}, stop)
    else:
        unlisted = by == "a start with no listing"
        scope.parent.chmod(0o300 if unlisted else 0o755)
        try:
            daemon.recover(layout, runs, RunsAudit(layout))
        finally:
            scope.parent.chmod(0o755)

    assert manager.runner.units[unit] == "active"
    assert _row(runs, run_id)[1] == 78
    assert [held.run_id for held in runs.held_workers()] == [run_id]
    assert runs.show_run(run_id)["state"] == "queued"

    (scope / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    daemon.recover(layout, runs, RunsAudit(layout))

    assert manager.runner.units[unit] == "inactive"
    assert _row(runs, run_id) == (1, None, None)
    assert runs.held_workers() == []


@pytest.mark.parametrize("listed_at", ["the start", "the claim loop"])
def test_a_resumed_run_whose_worker_is_gone_starts_with_no_display_left(
    host_displays, monkeypatch, listed_at: str
) -> None:
    """The other half: a daemon killed before it released a run's display, and
    a client that resumed the run since. Its worker is gone, so the display
    goes back before the run is claimed, because a run whose row still names
    one cannot be given another and would fail at its launch. A start that
    could not list the scopes releases nothing, so the claim loop does it once
    a listing reads. A record no row names goes the same way."""
    from romper.runs import daemon, driver

    layout, runs, manager, _ = host_displays
    run_id, unit, scope = _resumed_gui_run(layout, runs, manager, live=False)
    orphan = manager.reserve(kind=display_module.RUN_KIND)
    manager.start_reserved(orphan)
    unlisted = listed_at == "the claim loop"
    scope.parent.chmod(0o300 if unlisted else 0o755)
    try:
        daemon.recover(layout, runs, RunsAudit(layout))
    finally:
        scope.parent.chmod(0o755)
    assert (_row(runs, run_id)[1] == 78) is unlisted

    _, loop = _claim_loop(layout, runs, monkeypatch)
    at_launch = []

    def drive(_layout, _repo, claim, **_kwargs) -> None:
        at_launch.append((claim.run_id, _row(runs, run_id), manager.runner.units[unit]))

    monkeypatch.setattr(driver, "drive_claimed_run", drive)
    loop()

    assert at_launch == [(run_id, (1, None, None), "inactive")]
    assert manager.runner.units[orphan.unit] == "inactive"
    assert manager.records(display_module.RUN_KIND) == []


def _refuse_first_stop(manager) -> list[list[str]]:
    """Make the first `systemctl stop` fail, as a busy systemd does, and answer
    the list that names it. The manager keeps the display's record then."""
    units = manager.runner
    refused: list[list[str]] = []

    def run(argv, **kwargs):
        if argv[:2] == ["systemctl", "stop"] and not refused:
            refused.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, "")
        return units(argv, **kwargs)

    manager.runner = run
    return refused


def test_a_resumed_run_waits_for_a_display_that_would_not_stop(
    host_displays, monkeypatch
) -> None:
    """The pass that proves a worker gone frees its slot even when the display
    it drew on will not stop, because no process can spend any more. The run
    itself waits: the next pass asks for the stop again, and only a run whose
    row names no display is claimed (3E-T-2)."""
    from romper.runs import daemon, driver

    layout, runs, manager, _ = host_displays
    run_id, unit, scope = _resumed_gui_run(layout, runs, manager, live=True)
    systemd = manager.runner
    refused = _refuse_first_stop(manager)
    daemon.recover(layout, runs, RunsAudit(layout))
    assert runs.active_counts() == {"codex": 1}, "its worker is alive"
    (scope / "cgroup.events").write_text("populated 0\nfrozen 0\n")

    _, loop = _claim_loop(layout, runs, monkeypatch)
    monkeypatch.setattr(daemon, "WORKER_PROOF_SECONDS", 0.0)
    at_launch = []

    def drive(_layout, _repo, claim, **_kwargs) -> None:
        at_launch.append((claim.run_id, _row(runs, run_id), systemd.units[unit]))

    monkeypatch.setattr(driver, "drive_claimed_run", drive)
    loop()

    assert refused == [["systemctl", "stop", unit]]
    assert at_launch == [(run_id, (1, None, None), "inactive")]


def test_a_settled_run_s_display_is_asked_to_stop_again_by_the_next_pass(
    host_displays,
) -> None:
    """A display whose own run could not stop it goes without a restart.

    A settled run whose worker is gone holds no slot, so nothing but its row
    asks for the stop again. Every pass reads that row and holds no slot for
    it. A run whose own thread is still giving the display back is left to that
    thread, which holds the worker lock until it has (3E-T-2)."""
    from romper.runs import daemon, driver

    layout, runs, manager, _ = host_displays
    run_id = _claimed_gui_run(layout, runs)
    record = manager.reserve(kind=display_module.RUN_KIND)
    runs.record_display(run_id=run_id, display=78, generation=record.generation)
    manager.start_reserved(record)
    turn_id = runs.read_active_run(run_id).turn_id
    run_dir_fd = layout.open_run_dir(run_id, create=True)
    lock_fd = driver.take_worker_lock(layout, run_dir_fd)
    driver.fail_run(runs, run_id, turn_id, "worker_failed", MonotonicClock())
    systemd = manager.runner
    refused = _refuse_first_stop(manager)

    def one_pass() -> str:
        daemon._release_proven_workers(
            layout, runs, runs.read_daemon_work().held_workers, set()
        )
        assert runs.active_counts() == {}
        return systemd.units[record.unit]

    try:
        assert one_pass() == "active"
        assert refused == []
    finally:
        os.close(lock_fd)
        os.close(run_dir_fd)

    assert one_pass() == "active"
    assert refused == [["systemctl", "stop", record.unit]]
    assert _row(runs, run_id) == (1, 78, record.generation)

    assert one_pass() == "inactive"
    assert _row(runs, run_id) == (1, None, None)
    assert runs.read_daemon_work().held_workers == []


def test_a_display_stop_that_hangs_spends_only_what_its_pass_has_left(
    host_displays,
) -> None:
    """A stop systemd is slow to finish holds one pass for that pass's budget.

    The pass runs ahead of every claim and asks again each time, so a stop
    given its usual two minutes would keep every run of the host waiting, pass
    after pass. systemd goes on with the stop, and a later pass finds the
    display gone (3E-T-2)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    run_id, unit, _ = _resumed_gui_run(layout, runs, manager, live=False)
    systemd = manager.runner

    def hangs(argv, **kwargs):
        if argv[:2] == ["systemctl", "stop"]:
            time.sleep(min(kwargs["timeout"], 6.0))
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return systemd(argv, **kwargs)

    def one_pass() -> float:
        started = time.monotonic()
        daemon._release_proven_workers(
            layout, runs, runs.read_daemon_work().held_workers, set(), seconds=0.5
        )
        return time.monotonic() - started

    manager.runner = hangs
    took = one_pass()
    assert took < 3.0, f"the pass ran {took:.1f} s on a 0.5 s budget"
    assert _row(runs, run_id)[1] == 78

    manager.runner = systemd
    one_pass()
    assert systemd.units[unit] == "inactive"
    assert _row(runs, run_id) == (1, None, None)


def test_orphan_displays_that_will_not_stop_hold_a_start_for_one_pass(
    host_displays, monkeypatch
) -> None:
    """The pass over the displays no run names is bounded as a whole.

    It runs before a start serves and before the claim loop claims, and a stop
    given its usual two minutes for each display kept every run of the host
    waiting that long for each one. What the pass does not reach stays for the
    next start, as a display that would not stop does (3E-V-2)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    systemd = manager.runner
    for _ in range(3):
        manager.start_reserved(manager.reserve(kind=display_module.RUN_KIND))
    monkeypatch.setattr(daemon, "WORKER_PROOF_PASS_SECONDS", 0.5)

    def hangs(argv, **kwargs):
        if argv[:2] == ["systemctl", "stop"]:
            time.sleep(min(kwargs["timeout"], 2.0))
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return systemd(argv, **kwargs)

    manager.runner = hangs
    started = time.monotonic()
    daemon.recover(layout, runs, RunsAudit(layout))
    took = time.monotonic() - started
    assert took < 2.0, f"the start waited {took:.1f} s on a 0.5 s pass"
    assert len(manager.records(display_module.RUN_KIND)) == 3

    manager.runner = systemd
    daemon.recover(layout, runs, RunsAudit(layout))
    assert manager.records(display_module.RUN_KIND) == []


def test_an_orphan_display_that_will_not_stop_keeps_no_other_one(
    host_displays, monkeypatch
) -> None:
    """Each start reads the leftover displays in one order. A first one that
    spent the whole pass every time left the ones after it for ever, so each
    stop gets its share of the pass (3E-W-12)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    systemd = manager.runner
    stuck, stoppable = [
        manager.start_reserved(manager.reserve(kind=display_module.RUN_KIND))
        for _ in range(2)
    ]
    monkeypatch.setattr(daemon, "WORKER_PROOF_PASS_SECONDS", 2.0)

    def hangs(argv, **kwargs):
        if argv == ["systemctl", "stop", stuck.unit]:
            time.sleep(kwargs["timeout"])
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return systemd(argv, **kwargs)

    manager.runner = hangs
    daemon.recover(layout, runs, RunsAudit(layout))

    assert systemd.units[stoppable.unit] == "inactive"
    assert [one.display for one in manager.records(display_module.RUN_KIND)] == [
        stuck.display
    ]


def test_a_settled_run_s_row_names_its_display_until_the_start_stopped_it(
    host_displays,
) -> None:
    """The start stops a settled run's display before it forgets it. A row that
    was forgotten first named nothing when the stop failed, so a resume took a
    second display and nothing asked for the first until a restart
    (3E-W-12)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    run_id, unit, _ = _resumed_gui_run(layout, runs, manager, live=False)
    systemd = manager.runner
    refused = _refuse_first_stop(manager)

    daemon.recover(layout, runs, RunsAudit(layout))

    assert refused == [["systemctl", "stop", unit]]
    assert _row(runs, run_id)[1] == 78
    assert runs.claim_run(run_id) is None

    daemon._release_proven_workers(
        layout, runs, runs.read_daemon_work().held_workers, set()
    )

    assert systemd.units[unit] == "inactive"
    assert _row(runs, run_id) == (1, None, None)
    assert runs.claim_run(run_id) is not None


@pytest.mark.parametrize("record", ["no session", "a link"])
@pytest.mark.parametrize("live", [False, True], ids=["its worker gone", "held"])
def test_a_proof_pass_forgets_a_display_whose_record_it_cannot_read(
    host_displays, live, record
) -> None:
    """No stop of a display can be proved while its record cannot be read, so a
    row that went on naming one would keep a resumed run waiting for ever. The
    pass that finds the worker gone forgets it, and the number stays taken
    (entry 43). Only a start forgot it, before its claim loop had asked every
    held row, so a run whose worker was proved gone later waited for the next
    start (3E-Z-1)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    run_id, unit, scope = _resumed_gui_run(layout, runs, manager, live=live)
    lease = manager.directory / "78.json"
    if record == "a link":
        lease.symlink_to(lease.rename(manager.directory / "elsewhere"))
    else:
        lease.write_text("not a record\n", encoding="utf-8")
    daemon.recover(layout, runs, RunsAudit(layout))
    if live:
        assert _row(runs, run_id)[1] == 78, "its worker may still draw on it"
        (scope / "cgroup.events").write_text("populated 0\nfrozen 0\n")

    daemon._release_proven_workers(
        layout, runs, runs.read_daemon_work().held_workers, set()
    )

    assert manager.runner.units[unit] == "active"
    assert _row(runs, run_id) == (1, None, None)
    assert runs.claim_run(run_id) is not None


def test_a_read_that_fails_once_loses_no_display(host_displays, monkeypatch) -> None:
    """A record this host could not open for a moment is not a record nothing
    can read. The row went on that one failure and no later pass asked for the
    display, so its server ran until a restart (3E-AA-1)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    run_id, unit, _ = _resumed_gui_run(layout, runs, manager, live=False)
    systemd = manager.runner
    _refuse_first_stop(manager)

    def one_pass() -> None:
        daemon._release_proven_workers(
            layout, runs, runs.read_daemon_work().held_workers, set()
        )

    def out_of_descriptors(_display: str) -> None:
        raise OSError(errno.EMFILE, "too many open files")

    with monkeypatch.context() as patch:
        patch.setattr(manager, "record", out_of_descriptors)
        one_pass()
    assert systemd.units[unit] == "active"
    assert _row(runs, run_id)[1] == 78

    one_pass()
    assert systemd.units[unit] == "inactive"
    assert _row(runs, run_id) == (1, None, None)


def test_the_first_listing_forgets_a_held_run_s_unreadable_display(
    host_displays, monkeypatch
) -> None:
    """A start that could not list the scopes leaves a held run its slot and
    its display. The claim loop's first listing then proves the worker gone
    before it forgets what no stop can be proved of, in the order of a start.
    The other way round the row was skipped as held, and nothing looked at it
    again until a restart (3E-X-1)."""
    from romper.runs import daemon, driver

    layout, runs, manager, _ = host_displays
    run_id, _, scope = _resumed_gui_run(layout, runs, manager, live=True)
    daemon.recover(layout, runs, RunsAudit(layout))
    assert [held.run_id for held in runs.held_workers()] == [run_id]
    (scope / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    (manager.directory / "78.json").write_text("not a record\n", encoding="utf-8")

    _, loop = _claim_loop(layout, runs, monkeypatch)
    launched = []
    monkeypatch.setattr(
        driver,
        "drive_claimed_run",
        lambda _layout, _repo, claim, **_named: launched.append(claim.run_id),
    )
    loop()

    assert launched == [run_id]


def test_a_locked_store_holds_the_display_pass_no_longer_than_its_budget(
    host_displays, monkeypatch
) -> None:
    """The pass bounds its writes as it bounds its stops, because a start and
    every claim wait for both. Each write waited its own ten seconds for
    another writer's lock. A row it could not write goes on naming a display
    that has gone, and the next proof pass writes it (3E-Y-2)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    run_id, unit, _ = _resumed_gui_run(layout, runs, manager, live=False)
    monkeypatch.setattr(daemon, "WORKER_PROOF_PASS_SECONDS", 0.5)

    with contextlib.closing(
        sqlite3.connect(layout.database, isolation_level=None)
    ) as other:
        other.execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        daemon._release_unnamed_displays(layout, runs, RunsAudit(layout))
        took = time.monotonic() - began
    assert took < 2.0, f"the pass waited {took:.1f} s with a 0.5 s budget"
    assert manager.runner.units[unit] == "inactive"
    assert _row(runs, run_id)[1] == 78

    daemon._release_proven_workers(
        layout, runs, runs.read_daemon_work().held_workers, set()
    )
    assert _row(runs, run_id) == (1, None, None)


def test_a_settle_s_display_stop_fits_inside_the_daemon_s_own_stop(
    host_displays,
) -> None:
    """A display that will not stop is not waited for past the time a stopping
    daemon gives its threads. A settle that waited the command's two minutes
    spent the whole stop on one display, and every later run was left active.
    The row goes on naming it, so a later pass asks again (3E-X-2)."""
    from romper.runs import daemon

    layout, runs, manager, _ = host_displays
    run_id = _claimed_gui_run(layout, runs)
    record = manager.reserve(kind=display_module.RUN_KIND)
    runs.record_display(run_id=run_id, display=78, generation=record.generation)
    manager.start_reserved(record)
    systemd = manager.runner
    waits: list[float] = []

    def hangs(argv, **kwargs):
        if argv[:2] == ["systemctl", "stop"]:
            waits.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return systemd(argv, **kwargs)

    manager.runner = hangs
    daemon._settle_run(
        layout,
        runs,
        RunsAudit(layout),
        runs.read_active_run(run_id),
        reason=daemon.CRASH_REASON,
    )

    assert waits and max(waits) < daemon.SHUTDOWN_JOIN_SECONDS
    assert runs.read_active_run(run_id) is None
    assert _row(runs, run_id)[1] == 78


@pytest.fixture
def failed_launch(tmp_path, monkeypatch):
    """A claimed host run with a screen, and a call that drives it to a launch
    that fails. The test sets how its drain and its release answer."""
    from test_runs_host_layout import BASE_REF, _seeded_repo

    from romper.runs import driver, launcher

    fake = FakeDisplays(tmp_path / "fake-displays")
    monkeypatch.setattr(driver, "display_manager", lambda: fake)
    monkeypatch.setattr(launcher, "check_worker_launch", lambda layout: None)

    def fail_launch(*args: object, **kwargs: object) -> None:
        raise RunError("worker_failed", "synthetic launch failure")

    monkeypatch.setattr(launcher, "host_launch", fail_launch)
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    try:
        runs = RunStore(
            layout,
            scheduler=RunsConfig(
                repos={},
                sandbox=None,
                agents={"codex": AgentConfig("codex", max_concurrent=2)},
            ),
        )
        runs.prepare_store()
        run_id = secrets.token_hex(8)
        runs.create_run(
            run_id=run_id,
            repo="scratch",
            agent="codex",
            worktree=str(layout.run_dir(run_id) / "worktree"),
            base_sha=base_sha,
            created_at=MonotonicClock().now(),
            prompt_digest=digest_text(PROMPT),
            gui=True,
        )
        claim = runs.claim_run(run_id)
        assert claim is not None

        def drive() -> None:
            driver.drive_claimed_run(
                layout,
                RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF),
                claim,
                gui=GuiConfig(enabled=True),
            )

        yield layout, runs, run_id, fake, drive
    finally:
        fake.close()
        layout.close()


def test_a_turn_that_cannot_prove_its_worker_gone_keeps_its_display(
    failed_launch, monkeypatch
) -> None:
    """A turn's own teardown holds the display by that same rule.

    The teardown released the display on every way out of the turn, including
    the ways that hold the run's slot because the drain proved nothing. So the
    one rule is read in one place, `drain.proved`, for the slot and for the
    screen: the display the turn kept is the display the next start's proof
    pass releases.
    """
    from romper.runs import driver

    _, runs, run_id, fake, drive = failed_launch

    def refuse_drain(*args: object) -> str:
        raise OSError("synthetic drain fault")

    monkeypatch.setattr(driver, "drain_scope", refuse_drain)
    with pytest.raises(OSError):
        drive()

    assert runs.active_counts() == {"codex": 1}, "the slot is held"
    # The display is still running and the row still names exactly it.
    held = fake.records(display_module.RUN_KIND)
    assert [session.display for session in held] == [":78"]
    assert _row(runs, run_id) == (1, 78, held[0].generation)
    assert ("stop", ":78") not in fake.calls


def test_a_display_release_that_fails_keeps_no_file_of_the_run_open(
    failed_launch, monkeypatch
) -> None:
    """A store that refuses the release leaves the row naming the display, and
    nothing else of the turn behind. The turn's worker lock was closed only
    after a release that worked, so one refused write kept that lock in the
    daemon and every later resume of the run failed as if a worker still held
    it, until the daemon restarted (3E-T-3)."""
    from romper.runs import driver

    layout, _, run_id, _, drive = failed_launch

    def refuse_release(*args: object, **kwargs: object) -> bool:
        raise RunError("store_unavailable", "synthetic store fault")

    monkeypatch.setattr(driver, "drain_scope", lambda *args: None)
    monkeypatch.setattr(driver, "release_display", refuse_release)
    with pytest.raises(RunError, match="synthetic store fault"):
        drive()

    left_open = []
    for fd in Path("/proc/self/fd").iterdir():
        with contextlib.suppress(OSError):
            left_open.append(os.readlink(fd))
    run_dir = str(layout.run_dir(run_id))
    assert [name for name in left_open if name.startswith(run_dir)] == []


@pytest.mark.parametrize("fault", ["scope", "lock"])
def test_a_start_that_cannot_prove_a_worker_gone_keeps_its_display(
    host_displays, monkeypatch, fault: str
) -> None:
    """The settle a start writes holds the display by that same rule.

    Two verdicts say a worker may still be alive: a scope the drain could not
    empty, and a worker lock still held when the bounded grace ran out. Each
    settles the run with its slot held, and each has to leave the display
    where it is. The release used to run before either verdict was read.
    """
    from romper.runs import daemon, driver

    layout, runs, manager, audit_log = host_displays
    monkeypatch.setattr(daemon, "DRAIN_GRACE_SECONDS", 0.0)
    run_id = _claimed_gui_run(layout, runs)
    record = manager.reserve(kind=display_module.RUN_KIND)
    runs.record_display(run_id=run_id, display=78, generation=record.generation)
    manager.start_reserved(record)
    run = runs.read_active_run(run_id)
    lock_fd = None
    run_dir_fd = layout.open_run_dir(run_id, create=True)
    if fault == "scope":
        unit = f"romper-run-{run_id}-1.scope"
        runs.mark_worktree_ready(run_id)
        runs.record_scope_unit(run_id=run_id, turn_id=run.turn_id, unit=unit)
        scope = layout.cgroup_root / "system.slice" / unit
        scope.mkdir()
        (scope / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        monkeypatch.setattr(driver, "drain_scope", lambda *args: "still populated")
    else:
        lock_fd = driver.take_worker_lock(layout, run_dir_fd)
    try:
        daemon.recover(layout, runs, RunsAudit(layout))

        assert runs.active_counts() == {"codex": 1}, "the slot is held"
        assert manager.runner.units[record.unit] == "active"
        assert _row(runs, run_id) == (1, 78, record.generation)
        assert _released(audit_log) == []
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(run_dir_fd)


def test_a_display_its_settle_could_not_stop_is_released_at_the_same_start(
    host_displays,
) -> None:
    """A settle that cannot stop its run's display still clears the row, so
    the record is one no run names by then, and the release that follows the
    settles takes it at the same start."""
    from romper.runs import daemon

    layout, runs, manager, audit_log = host_displays
    run_id = _claimed_gui_run(layout, runs)
    _killed_inside_acquire(layout, runs, run_id, manager, "start_reserved")
    refused = _refuse_first_stop(manager)
    daemon.recover(layout, runs, RunsAudit(layout))

    unit = display_module.display_unit(":78", display_module.RUN_KIND)
    assert refused == [["systemctl", "stop", unit]]
    assert _row(runs, run_id) == (1, None, None)
    assert manager.records(display_module.RUN_KIND) == []
    assert _released(audit_log) == [("daemon", 78)]


@pytest.mark.parametrize(
    "damage", ["bytes no reader can parse", "a display number it cannot hold"]
)
def test_one_record_the_start_cannot_read_keeps_no_other_orphan(
    host_displays, damage
) -> None:
    """One record the daemon cannot read keeps its own number and no other.

    A record it cannot read is a number it cannot release safely, so that one
    stays for the next start (B9). Reading them one at a time is the whole
    point: a pass that reads the records as one list gives up on the first bad
    one and leaves every other orphan's number taken for good.
    """
    from romper.runs import daemon

    layout, runs, manager, audit_log = host_displays
    damaged = manager.reserve(kind=display_module.RUN_KIND)
    orphan = manager.reserve(kind=display_module.RUN_KIND)
    assert (damaged.display, orphan.display) == (":78", ":79")
    path = manager.directory / "78.json"
    record = json.loads(path.read_text())
    if damage == "bytes no reader can parse":
        path.write_text("{not json")
    else:
        path.write_text(json.dumps(record | {"display": ":1"}))

    daemon.recover(layout, runs, RunsAudit(layout))

    assert _released(audit_log) == [("daemon", 79)]
    assert manager.runner.units[orphan.unit] == "inactive"
    # The number nobody could read is still held, and its record is still
    # there to be read by a start that can. Every other record has gone.
    assert sorted(p.name for p in manager.directory.glob("*.json")) == ["78.json"]
    assert path.is_file()


@pytest.mark.parametrize(
    "damage",
    [
        "a field no record has",
        "a field every record has",
        "a generation of another type",
    ],
)
def test_a_record_of_another_shape_releases_every_other_number(
    host_displays, damage
) -> None:
    """A record whose shape this host cannot read releases every other number.

    The damaged record is read twice over: once as its own number's lease, and
    again by the stop of each healthy display, which rewrites the stream port
    set from every record in the directory. A shape error that escapes either
    read ends the release pass where it is, and every orphan after the damaged
    one keeps its number for good (B9). So one unreadable record keeps its own
    number and nothing else.
    """
    from romper.runs import daemon

    layout, runs, manager, audit_log = host_displays
    damaged = manager.reserve(kind=display_module.RUN_KIND)
    first = manager.reserve(kind=display_module.RUN_KIND)
    second = manager.reserve(kind=display_module.RUN_KIND)
    assert [damaged.display, first.display, second.display] == [":78", ":79", ":80"]
    path = manager.directory / "78.json"
    record = json.loads(path.read_text())
    if damage == "a field no record has":
        path.write_text(json.dumps(record | {"stream": 8781}))
    elif damage == "a field every record has":
        path.write_text(json.dumps({k: v for k, v in record.items() if k != "unit"}))
    else:
        path.write_text(json.dumps(record | {"generation": []}))

    daemon.recover(layout, runs, RunsAudit(layout))

    assert _released(audit_log) == [("daemon", 79), ("daemon", 80)]
    assert manager.runner.units[first.unit] == "inactive"
    assert manager.runner.units[second.unit] == "inactive"
    # The number nobody could read is still held, and its record is still
    # there to be read by a start that can. Every other record has gone.
    assert sorted(p.name for p in manager.directory.glob("*.json")) == ["78.json"]
    assert path.is_file()


def test_a_release_reads_its_own_displays_record_and_no_other(host_displays) -> None:
    """A release is decided by the record of the display it holds.

    The row is cleared only once that one record no longer names this run's
    display, so a record of another number that nothing can read decides
    nothing here, and this run's own unreadable record keeps its row for the
    next start (B9).
    """
    from romper.runs import driver

    layout, runs, manager, _ = host_displays
    run_id = _claimed_gui_run(layout, runs)
    # The state an acquire leaves: the record is the lease, and the row names
    # it. The unit start is the fixture's stand-in systemd, as the release is.
    mine = manager.reserve(kind=display_module.RUN_KIND)
    number = display_module.display_number(mine.display)
    runs.record_display(run_id=run_id, display=number, generation=mine.generation)
    manager.start_reserved(mine)
    stranger = manager.reserve(kind=display_module.RUN_KIND)
    assert (mine.display, stranger.display) == (":78", ":79")
    (manager.directory / "79.json").write_text("{not json")

    # This run's own record is damaged too: the stop runs, but nothing proves
    # the display is gone, so the row still names exactly what to stop.
    own = manager.directory / "78.json"
    kept = own.read_text()
    own.write_text("{not json")
    assert not driver.release_display(
        runs, run_id=run_id, number=number, generation=mine.generation
    )
    assert _row(runs, run_id) == (1, 78, mine.generation)

    # With its own record readable again, the stranger's damaged record still
    # decides nothing: the release reads one file.
    own.write_text(kept)
    assert driver.release_display(
        runs, run_id=run_id, number=number, generation=mine.generation
    )
    assert _row(runs, run_id) == (1, None, None)
    assert sorted(path.name for path in manager.directory.glob("*.json")) == ["79.json"]


def test_a_local_root_releases_no_display_record(host_displays, tmp_path) -> None:
    """A local root never reserves a run display, so no record is ever its own:
    the records belong to the host's daemon, whose rows this store cannot
    read, and a local start leaves every one of them where it is."""
    from romper.runs import daemon

    _, _, manager, _ = host_displays
    left = manager.reserve(kind=display_module.RUN_KIND)
    root = tmp_path / "local"
    root.mkdir(mode=0o700)
    layout = RunsLayout.local(root)
    try:
        runs = RunStore(layout)
        runs.prepare_store()
        daemon.recover(layout, runs, RunsAudit(layout))
    finally:
        layout.close()
    assert manager.records(display_module.RUN_KIND) == [left]


def _free_display(x11: Path) -> int:
    for number in range(120, 200):
        if (
            not (x11 / f"X{number}").exists()
            and not Path(f"/tmp/.X{number}-lock").exists()
        ):
            return number
    raise AssertionError("no display number is free on this host")


class Screen:
    """A real Xvfb of this test's own, with its own cookie file."""

    def __init__(self, number: int, proc: subprocess.Popen, authority: Path) -> None:
        self.number = number
        self.proc = proc
        self.authority = authority
        self.socket = Path(f"/tmp/.X11-unix/X{number}")


@pytest.fixture
def screen(tmp_path):
    """Start Xvfb displays for this test and stop each one by its exact pid."""
    started: list[Screen] = []

    def start() -> Screen:
        number = _free_display(Path("/tmp/.X11-unix"))
        authority = tmp_path / f"Xauthority{number}"
        authority.write_bytes(b"")
        subprocess.run(
            [
                "xauth",
                "-q",
                "-f",
                str(authority),
                "add",
                f":{number}",
                ".",
                os.urandom(16).hex(),
            ],
            check=True,
            timeout=CLI_TIMEOUT_SECONDS,
        )
        proc = subprocess.Popen(
            [
                "Xvfb",
                f":{number}",
                "-screen",
                "0",
                TEST_SCREEN,
                "-auth",
                str(authority),
                "-nolisten",
                "tcp",
                "-noreset",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        screen = Screen(number, proc, authority)
        started.append(screen)
        deadline = time.monotonic() + XVFB_READY_SECONDS
        while time.monotonic() < deadline:
            if screen.socket.exists():
                return screen
            assert proc.poll() is None, "Xvfb stopped before its socket appeared"
            time.sleep(0.05)
        raise AssertionError(f"Xvfb :{number} never created its socket")

    try:
        yield start
    finally:
        for screen in started:
            if screen.proc.poll() is None:
                os.kill(screen.proc.pid, signal.SIGTERM)
            screen.proc.wait(timeout=CLI_TIMEOUT_SECONDS)


def _in_sandbox(bwrap: Path, lease: DisplayLease, argv: list[str]):
    """Run one command inside the sandbox a GUI worker gets: its own `/tmp`
    holding the single bound socket, the single cookie, and nothing else."""
    cookie_fd = launcher.display_cookie_fd(lease)
    try:
        return subprocess.run(
            [
                *launcher.sandbox_argv(bwrap),
                *launcher.display_argv(lease, cookie_fd),
                *launcher.SANDBOX_REMOUNTS,
                "--",
                *argv,
            ],
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
            check=False,
            pass_fds=(cookie_fd, *launcher._leased_fds(lease)),
        )
    finally:
        os.close(cookie_fd)


def _lease(screen: Screen) -> DisplayLease:
    """The lease a daemon would hand a launch of this display, with the two
    descriptors its acquire checks. The test closes it."""
    return DisplayLease(
        display=screen.number,
        generation="c" * 32,
        socket=screen.socket,
        authority=screen.authority,
        invocation_id="d" * 32,
        socket_fd=os.open(screen.socket, os.O_PATH | os.O_NOFOLLOW),
        authority_fd=os.open(screen.authority, os.O_RDONLY | os.O_NOFOLLOW),
    )


@pytest.fixture
def xdpyinfo() -> str:
    """The client these tests ask a display with. The sandbox has the host's
    `/usr`, so the host has to have it."""
    path = "/usr/bin/xdpyinfo"
    if not Path(path).is_file():
        pytest.skip(f"this machine has no {path}")
    return path


@pytest.fixture(scope="session")
def bwrap() -> Path:
    """The sandbox binary these tests run a worker inside, read through the
    same gate the other sandbox tests use, so one host fact decides both."""
    reason = _sandbox_unavailable()
    if reason is not None:
        if os.environ.get(REQUIRE_SANDBOX_ENV) == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return Path(os.environ[SANDBOX_BINARY_ENV])


def test_gui_worker_connects_to_its_own_display(bwrap, screen, xdpyinfo) -> None:
    mine = screen()
    lease = _lease(mine)
    try:
        result = _in_sandbox(bwrap, lease, [xdpyinfo])
    finally:
        lease.close()
    assert result.returncode == 0, result.stderr
    assert "dimensions:" in result.stdout
    assert f":{mine.number}" in result.stdout


def test_gui_worker_cannot_reach_a_sibling_display(
    bwrap, screen, xdpyinfo, request
) -> None:
    mine = screen()
    sibling = screen()
    lease = _lease(mine)
    request.addfinalizer(lease.close)
    control = _in_sandbox(bwrap, lease, [xdpyinfo])
    assert control.returncode == 0, control.stderr

    # The worker's own `/tmp` is a fresh tmpfs holding exactly one socket, so
    # no path to the sibling's exists inside at all.
    listing = _in_sandbox(
        bwrap,
        lease,
        [launcher.SANDBOX_PYTHON, "-I", "-c", SOCKET_LISTING],
    )
    assert listing.returncode == 0, listing.stderr
    assert listing.stdout.split() == [f"X{mine.number}"]

    through_path = _in_sandbox(
        bwrap,
        lease,
        [xdpyinfo, "-display", f":{sibling.number}"],
    )
    assert through_path.returncode != 0
    assert "unable to open display" in through_path.stderr

    abstract = _in_sandbox(
        bwrap,
        lease,
        [
            launcher.SANDBOX_PYTHON,
            "-I",
            "-c",
            ABSTRACT_PROBE,
            str(sibling.number),
        ],
    )
    assert abstract.returncode == 0, abstract.stderr
    assert abstract.stdout.strip() == str(errno.ECONNREFUSED), abstract.stdout
    # The control runs last as well, so a sandbox that could reach nothing at
    # all cannot pass for isolation.
    assert _in_sandbox(bwrap, lease, [xdpyinfo]).returncode == 0

"""A GUI run's recording is a private artifact, and the web never serves one.

A run artifact is root-only in the run's own directory: the row names it and
the exact recorder unit before that unit starts, root opens the file
`O_EXCL|O_NOFOLLOW` at mode 0600 inside a 0700 directory, and ffmpeg writes to
the inherited descriptor dropped to the run account, never naming the path. At
the turn's settle the daemon stops that one unit, reads the file and writes
`complete` or `failed`; a recording that failed is the artifact's own failure
and never the run's.

The denial is the other half: the desktop recorder's directory is the only one
`romper/web/routes_recordings.py` reads, and a run artifact is written nowhere
near it and leaves no `Recording` record, so the web surfaces list and serve
nothing of a run.
"""

import ast
import contextlib
import errno
import hashlib
import json
import os
import pwd
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS
from starlette.testclient import TestClient
from test_runs_core_e2e import LocalRunsEnv
from test_runs_gui_e2e import _gui_run as _gui_run_row

from romper import record
from romper.runs import (
    Caller,
    GuiConfig,
    RepoConfig,
    RunError,
    SandboxConfig,
    Transport,
    artifacts,
    driver,
    operations,
)
from romper.runs import _run_capture as run_capture
from romper.runs.adapters import codex
from romper.runs.adapters.base import WorkerAbandoned
from romper.runs.driver import MonotonicClock
from romper.runs.launcher import DisplayLease
from romper.runs.layout import RunsLayout
from romper.runs.store import RunStore
from romper.web.server import create_app

pytest_plugins = [
    "test_runs_core_e2e",
    "test_runs_gui_e2e",
    "test_runs_rest_read_e2e",
]

BASE_REF = "refs/heads/main"
# Long enough for ffmpeg to put real frames in the file, short enough for a
# test. The stop is what ends the recording, not this cap.
RECORD_SECONDS = 30
# How long one capture is given to write something before it is stopped.
FRAMES_SECONDS = 2.5
# The account a host run's ffmpeg is dropped to. The part of the ownership test
# that uses it needs root, and says so when it cannot run.
RUN_USER = "romper-run"
PROBE = (
    "import sys\n"
    "try:\n"
    "    open(sys.argv[1], 'rb').read(1)\n"
    "except OSError as error:\n"
    "    print(error.errno)\n"
    "else:\n"
    "    print('read')\n"
)


class FakeRecorder:
    """The recorder unit, as the daemon uses it: a start that really runs
    romper's capture module in its own process group, and a stop that signals
    exactly the unit it was given. It records every call, so a test can read
    the order and prove nothing else was signalled.
    """

    def __init__(
        self,
        *,
        fail_start: bool = False,
        fail_late_start: bool = False,
        wait_for_bytes: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_start = fail_start
        # A start systemd accepted whose client failed anyway, which is what a
        # `systemd-run` timeout leaves behind: the unit runs and the caller
        # holds an error.
        self.fail_late_start = fail_late_start
        # A `systemctl stop` that refuses. The unit keeps running, as it does
        # on a host where the stop could not be carried out.
        self.fail_stop = False
        self.wait_for_bytes = wait_for_bytes
        self.procs: dict[str, subprocess.Popen] = {}
        self.on_start = None

    def start(self, recording: artifacts.Recording) -> None:
        self.calls.append(("start", recording.unit))
        if self.on_start is not None:
            self.on_start(recording)
        if self.fail_start:
            raise OSError("recorder unit did not start")
        self.procs[recording.unit] = subprocess.Popen(
            [sys.executable, "-I", "-m", run_capture.__name__],
            env=artifacts.capture_environment(recording),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if self.wait_for_bytes:
            self._wait_for_bytes(recording.path)
        if self.fail_late_start:
            raise subprocess.TimeoutExpired("systemd-run", 30)

    def active(self, unit: str, *, timeout: float | None = None) -> bool:
        proc = self.procs.get(unit)
        return proc is not None and proc.poll() is None

    @staticmethod
    def _wait_for_bytes(path: Path) -> None:
        """Return once the capture has written the file's first bytes.

        `systemd-run` returns with the unit running, so a turn long enough to
        hold a frame is the case a test of the settle is about. Without this
        wait a turn that ends in the same moment as it started would stop a
        capture that had written nothing, and the artifact would be failed for
        that reason instead of the one under test.
        """
        deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if path.is_file() and path.stat().st_size > 0:
                return
            time.sleep(0.05)

    def stop(self, unit: str, *, timeout: float | None = None) -> None:
        self.calls.append(("stop", unit))
        if self.fail_stop:
            raise ValueError("recorder unit failed to stop")
        proc = self.procs.pop(unit, None)
        if proc is None:
            return
        if proc.poll() is None:
            proc.send_signal(2)
        proc.wait(timeout=CLI_TIMEOUT_SECONDS)

    def close(self) -> None:
        self.fail_stop = False
        for unit in list(self.procs):
            self.stop(unit)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch):
    def build(**kwargs) -> FakeRecorder:
        fake = FakeRecorder(**kwargs)
        monkeypatch.setattr(artifacts, "recorder_units", lambda: fake)
        built.append(fake)
        return fake

    built: list[FakeRecorder] = []
    try:
        yield build
    finally:
        for fake in built:
            fake.close()


@pytest.fixture
def capture_tools() -> None:
    """The real capture needs a real X server and a real ffmpeg; this host's
    own `romper record` already needs both."""
    for tool in ("Xvfb", "ffmpeg", "ffprobe", "xauth"):
        if shutil.which(tool) is None:
            pytest.skip(f"this machine has no {tool}")


def _lease(number: int, authority: Path) -> DisplayLease:
    """A lease for the recorder alone, which reads its display by name. It
    carries no descriptors, so a launch handed this one is refused: a turn that
    starts a real worker takes its lease from `screen_lease`."""
    return DisplayLease(
        display=number,
        generation=secrets.token_hex(16),
        socket=Path(f"/tmp/.X11-unix/X{number}"),
        authority=authority,
        invocation_id="d" * 32,
    )


@pytest.fixture
def screen_lease():
    """The lease a daemon hands a launch of a real display, carrying the two
    descriptors its acquire checked. Each one is closed when the test ends."""
    leased: list[DisplayLease] = []

    def build(screen) -> DisplayLease:
        lease = DisplayLease(
            display=screen.number,
            generation=secrets.token_hex(16),
            socket=screen.socket,
            authority=screen.authority,
            invocation_id="d" * 32,
            socket_fd=os.open(screen.socket, os.O_PATH | os.O_NOFOLLOW),
            authority_fd=os.open(screen.authority, os.O_RDONLY | os.O_NOFOLLOW),
        )
        leased.append(lease)
        return lease

    try:
        yield build
    finally:
        for lease in leased:
            lease.close()


def _artifact_rows(runs: RunStore, run_id: str) -> list[dict[str, object]]:
    with runs._read_conn() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM artifacts WHERE run_id = ? ORDER BY created_at",
                (run_id,),
            ).fetchall()
        ]


def _only_row(runs: RunStore, run_id: str) -> dict[str, object]:
    rows = _artifact_rows(runs, run_id)
    assert len(rows) == 1, rows
    return rows[0]


def _one_turn(runs: RunStore, run_id: str) -> int:
    """This run's one turn, claiming it first when nothing has."""
    claim = runs.claim_run(run_id)
    if claim is not None:
        return claim.turn_id
    active = runs.read_active_run(run_id)
    assert active is not None
    return active.turn_id


def _record_one(
    layout: RunsLayout,
    runs: RunStore,
    run_id: str,
    lease: DisplayLease,
    *,
    seconds: int = RECORD_SECONDS,
) -> artifacts.Recording | None:
    run_dir_fd = _run_dir_fd(layout, run_id)
    try:
        return artifacts.start(
            layout,
            runs,
            run_dir_fd,
            run_id=run_id,
            turn_id=_one_turn(runs, run_id),
            turn_seq=1,
            screen=lease,
            gui=GuiConfig(enabled=True, size="320x240", max_recording_seconds=seconds),
            clock=MonotonicClock(),
        )
    finally:
        os.close(run_dir_fd)


def _run_dir_fd(layout: RunsLayout, run_id: str) -> int:
    """This run's directory, made on first use, as the daemon's own paths
    open it."""
    try:
        return layout.open_run_dir(run_id, create=False)
    except OSError:
        return layout.open_run_dir(run_id, create=True)


def _owner_and_mode(path: Path) -> tuple[int, int]:
    info = path.lstat()
    return info.st_uid, stat.S_IMODE(info.st_mode)


def test_a_gui_turn_produces_one_playable_artifact(
    capture_tools, screen, recorder, gui_store
) -> None:
    """The artifact a GUI turn leaves is one complete, playable file, and its
    row says exactly what the bytes on disk are."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    mine = screen()
    recorder(fail_start=False)

    recording = _record_one(layout, runs, run_id, _lease(mine.number, mine.authority))
    assert recording is not None
    assert _only_row(runs, run_id)["state"] == artifacts.STATE_RECORDING
    time.sleep(FRAMES_SECONDS)
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    row = _only_row(runs, run_id)
    assert row["state"] == artifacts.STATE_COMPLETE, row
    assert row["kind"] == artifacts.RECORDING
    assert row["media_type"] == "video/mp4"
    assert row["reason"] is None
    body = recording.path.read_bytes()
    assert row["bytes"] == len(body) > 0
    assert row["sha256"] == hashlib.sha256(body).hexdigest()
    assert record.valid_video(recording.path) is True

    # The run's own event log says one artifact was created, with its state.
    created = [
        event
        for event in runs.events_page(run_id, after_seq=0, limit=100)["events"]
        if event["type"] == "artifact.created"
    ]
    assert len(created) == 1, created
    assert created[0]["payload"]["artifact_id"] == recording.artifact_id
    assert created[0]["payload"]["state"] == artifacts.STATE_COMPLETE
    assert created[0]["payload"]["turn_seq"] == 1


def test_artifact_file_is_root_only(capture_tools, screen, recorder, gui_store) -> None:
    """The file is 0600 in a 0700 directory owned by the trusted user, so no
    other account on the host can open it."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    mine = screen()
    recorder(fail_start=False)

    recording = _record_one(layout, runs, run_id, _lease(mine.number, mine.authority))
    assert recording is not None
    time.sleep(FRAMES_SECONDS)
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    directory = recording.path.parent
    assert directory == layout.run_dir(run_id) / artifacts.ARTIFACTS
    assert _owner_and_mode(directory) == (os.geteuid(), 0o700)
    assert _owner_and_mode(recording.path) == (os.geteuid(), 0o600)
    assert not recording.path.is_symlink()

    # The control and the denial, which need the real two accounts: root reads
    # the file and a `romper-run` child cannot.
    if os.geteuid() != 0:
        pytest.skip(
            "the cross-account half of this test needs root and the "
            f"{RUN_USER} account; it is Level 3's"
        )
    try:
        pwd.getpwnam(RUN_USER)
    except KeyError:
        pytest.skip(f"this machine has no {RUN_USER} account")
    assert recording.path.read_bytes()[:1]
    probe = subprocess.run(
        [
            "setpriv",
            f"--reuid={RUN_USER}",
            f"--regid={RUN_USER}",
            "--clear-groups",
            "--no-new-privs",
            "--",
            sys.executable,
            "-I",
            "-c",
            PROBE,
            str(recording.path),
        ],
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "13", probe.stdout


def test_the_artifact_row_names_its_unit_before_that_unit_starts(
    recorder, gui_store
) -> None:
    """Invariant 3: the row and the exact unit name are committed before the
    recorder exists, so a crash in between leaves the next daemon the one unit
    to stop."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    fake = recorder(fail_start=True)
    seen: list[list[dict[str, object]]] = []
    fake.on_start = lambda recording: seen.append(_artifact_rows(runs, run_id))

    assert _artifact_rows(runs, run_id) == []
    recording = _record_one(layout, runs, run_id, _lease(91, Path("/nonexistent")))

    assert len(seen) == 1, seen
    written = seen[0][0]
    assert written["state"] == artifacts.STATE_RECORDING
    assert written["unit"] == f"romper-run-record-{written['artifact_id']}"
    assert written["display"] == 91
    assert written["bytes"] is None and written["sha256"] is None
    # The start failed, so the row the daemon wrote first is failed here and
    # the turn is given no recording at all.
    assert recording is None
    assert _only_row(runs, run_id)["state"] == artifacts.STATE_FAILED
    assert _only_row(runs, run_id)["reason"] == artifacts.RECORDER_UNAVAILABLE


def test_recorder_unit_is_stopped_by_name_and_an_unrelated_unit_survives(
    recorder, gui_store
) -> None:
    """A teardown stops the one unit the row names. Nothing is globbed, and no
    other recorder of the same prefix is touched."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    other_id = _gui_run_row(layout, runs, env)
    fake = recorder(fail_start=False)

    mine = _record_one(layout, runs, run_id, _lease(92, Path("/nonexistent")))
    theirs = _record_one(layout, runs, other_id, _lease(93, Path("/nonexistent")))
    assert mine is not None and theirs is not None
    assert mine.unit != theirs.unit

    artifacts.settle(runs, run_id=run_id, recording=mine, clock=MonotonicClock())

    assert ("stop", mine.unit) in fake.calls
    assert ("stop", theirs.unit) not in fake.calls
    assert not any("*" in unit or "?" in unit for _, unit in fake.calls), fake.calls
    assert _only_row(runs, other_id)["state"] == artifacts.STATE_RECORDING

    # The real unit manager names the same unit and nothing else.
    argv: list[list[str]] = []
    units = artifacts.RecorderUnits(
        runner=lambda command, **kwargs: (
            argv.append(list(command))
            or subprocess.CompletedProcess(command, 0, b"", b"")
        )
    )
    units.stop(theirs.unit)
    assert argv == [["systemctl", "stop", f"{theirs.unit}.service"]]


def test_a_recorder_is_started_in_the_slice_its_cgroup_is_read_from(
    tmp_path: Path,
) -> None:
    """A recorder is called gone when no cgroup is left under its name in
    `system.slice`, so the unit has to run there whatever slice this host gives
    a transient unit by default."""
    argv: list[list[str]] = []
    units = artifacts.RecorderUnits(
        runner=lambda command, **kwargs: (
            argv.append(list(command))
            or subprocess.CompletedProcess(command, 0, b"", b"")
        )
    )
    artifact_id = artifacts.new_artifact_id()
    units.start(
        artifacts.Recording(
            artifact_id=artifact_id,
            unit=artifacts.recorder_unit(artifact_id),
            name="turn.mp4",
            path=tmp_path / "turn.mp4",
            display=92,
            generation="g",
            authority=tmp_path / "authority",
            screen="1280x800x24",
            seconds=60,
            limit_bytes=1 << 20,
        )
    )
    [command] = argv
    assert command[0] == "systemd-run"
    assert f"--unit={artifacts.recorder_unit(artifact_id)}" in command
    assert "--slice=system.slice" in command


def test_the_recorder_units_state_is_read_by_name() -> None:
    """The real unit manager asks systemd about one unit it names in full, and
    reads the answer as the file's own question: is anything still writing
    it. A state this code does not know is not an answer."""
    argv: list[list[str]] = []
    answer = ["active"]

    def runner(command, **kwargs):
        argv.append(list(command))
        return subprocess.CompletedProcess(command, 0, f"{answer[0]}\n", "")

    units = artifacts.RecorderUnits(runner=runner)
    unit = artifacts.recorder_unit(artifacts.new_artifact_id())
    assert units.active(unit) is True
    assert argv == [
        [
            "systemctl",
            "show",
            "--property=ActiveState",
            "--value",
            f"{unit}.service",
        ]
    ]
    for state, running in (
        ("activating", True),
        ("deactivating", True),
        # A transient unit systemd never heard of, or that it collected after
        # the capture finished its own file, reads inactive.
        ("inactive", False),
        ("failed", False),
    ):
        answer[0] = state
        assert units.active(unit) is running, state
    answer[0] = "something-else"
    with pytest.raises(ValueError):
        units.active(unit)


def test_a_start_that_failed_late_leaves_no_recorder_behind(
    recorder, gui_store
) -> None:
    """A start the client gave up on may already have been accepted, so the
    row's own unit name is used to end it.

    Nothing reads a `failed` row again: the turn keeps no handle, and recovery
    reads only rows that still say `recording`. Before this, a `systemd-run`
    that timed out after systemd took the job left a recorder writing a file
    the row had already given up on.
    """
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    fake = recorder(fail_late_start=True, wait_for_bytes=True)

    recording = _record_one(layout, runs, run_id, _lease(95, Path("/nonexistent")))
    assert recording is None
    row = _only_row(runs, run_id)
    assert (row["state"], row["reason"]) == (
        artifacts.STATE_FAILED,
        artifacts.RECORDER_UNAVAILABLE,
    )
    unit = str(row["unit"])
    assert fake.calls == [("start", unit), ("stop", unit)]
    assert not fake.active(unit)


class StuckRecorder:
    """A recorder the settle cannot prove is gone, in the two shapes that
    happen: a stop that refused and left the unit active, and a systemd that
    could not be asked at all. It starts no process, because what the settle
    has to decide is what the row says about a file something may still be
    writing."""

    def __init__(self, *, unreadable: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.unreadable = unreadable

    def start(self, recording: artifacts.Recording) -> None:
        self.calls.append(("start", recording.unit))

    def stop(self, unit: str, *, timeout: float | None = None) -> None:
        self.calls.append(("stop", unit))
        if not self.unreadable:
            raise ValueError("recorder unit failed to stop")

    def active(self, unit: str, *, timeout: float | None = None) -> bool:
        if self.unreadable:
            raise OSError("systemd could not be asked")
        return True


def _write_playable(path: Path) -> None:
    """A real playable video at this path, mode 0600, as the recorder's own
    file is. It is made by ffmpeg from a generated source, so the file is a
    video by the same reader `valid_video` asks."""
    made = path.with_suffix(".source.mp4")
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=320x240:d=1:r=15",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", "-y", str(made),
        ],
        check=True,
        capture_output=True,
        timeout=CLI_TIMEOUT_SECONDS,
    )  # fmt: skip
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(made.read_bytes())
    made.unlink()


@pytest.mark.parametrize("unreadable", [False, True], ids=["still-active", "unknown"])
def test_a_stop_that_did_not_take_publishes_nothing_about_the_file(
    capture_tools, recorder, gui_store, monkeypatch, unreadable: bool
) -> None:
    """A recording is published only once its recorder is known to be gone.

    The capture writes a fragmented mp4, so a file can be playable while
    ffmpeg is still writing it, and the recorder's size and digest are read
    from the file rather than from the recorder. A stop that did not take
    therefore used to publish `complete` with the size and digest of a file
    that was still growing, and a client that checked the digest of the bytes
    it fetched would have found another one. A state systemd could not answer
    is the same answer: nothing is proved finished, so nothing is published.
    """
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    stuck = StuckRecorder(unreadable=unreadable)
    monkeypatch.setattr(artifacts, "recorder_units", lambda: stuck)

    recording = _record_one(layout, runs, run_id, _lease(95, Path("/nonexistent")))
    assert recording is not None
    _write_playable(recording.path)
    # The file a fetch would have been given is playable right now, which is
    # what made the old settle call it complete.
    assert record.valid_video(recording.path) is True
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    assert stuck.calls == [("start", recording.unit), ("stop", recording.unit)]
    row = _only_row(runs, run_id)
    assert (row["state"], row["reason"]) == (
        artifacts.STATE_FAILED,
        artifacts.RECORDER_UNAVAILABLE,
    ), row
    assert row["bytes"] is None and row["sha256"] is None


@pytest.mark.parametrize("unreadable", [False, True], ids=["still-active", "unknown"])
def test_a_recorder_no_stop_proved_gone_is_stopped_at_the_next_start(
    recorder, gui_store, monkeypatch, unreadable: bool
) -> None:
    """A recorder nobody proved gone keeps its claim on another stop.

    Whether a client may fetch the artifact and whether its recorder is still
    running are two facts about one row. A settle that cannot stop the unit
    answers the first by failing the artifact, and a start that then looks
    only at rows still recording never asks the second again: the recorder
    the settle could not stop is left writing to a display that the next run
    may be given. So the row keeps the claim until this host has seen the
    unit stop, whatever became of the artifact.
    """
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    stuck = StuckRecorder(unreadable=unreadable)
    monkeypatch.setattr(artifacts, "recorder_units", lambda: stuck)
    _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(95, Path("/nonexistent")))
    assert recording is not None
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())
    settled = _only_row(runs, run_id)
    assert (settled["state"], settled["reason"]) == (
        artifacts.STATE_FAILED,
        artifacts.RECORDER_UNAVAILABLE,
    ), settled

    daemon.recover(layout, runs, RunsAudit(layout))

    # The next start asked for that unit again, by the name the row holds:
    # once in the pass over every held claim, which runs before anything of
    # the start hands a display back, and once in this run's own settle, which
    # releases this run's display. A run settled by a shutdown or by a thread
    # that ended has no pass in front of it, so the settle keeps its own ask,
    # and a unit that will not stop is asked twice at one start.
    assert stuck.calls == [
        ("start", recording.unit),
        ("stop", recording.unit),
        ("stop", recording.unit),
        ("stop", recording.unit),
    ]
    # The artifact settled once and says what it said before: the stop that
    # was asked for again is the recorder's, not the artifact's.
    assert _only_row(runs, run_id) == settled


@pytest.mark.parametrize("unreadable", [False, True], ids=["still-active", "unknown"])
def test_a_recorder_claim_a_settled_run_holds_is_stopped_at_the_next_start(
    recorder, gui_store, monkeypatch, unreadable: bool
) -> None:
    """A claim outlives the run that made it, so the retry cannot need the run.

    The claim and the run's own row settle apart: a stop that could not be
    proved leaves the claim, and the run's row then goes terminal, in its own
    settle or in the start that settles what a crash left. A start that looked
    for claims among its active runs alone found none of those rows again, and
    the recorder it could not prove gone was left writing to a display the
    next run may be given. So every held claim is asked again, whatever became
    of the run that holds it.
    """
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit
    from romper.runs.transitions import Drain, Snapshot

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    stuck = StuckRecorder(unreadable=unreadable)
    monkeypatch.setattr(artifacts, "recorder_units", lambda: stuck)
    _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(96, Path("/nonexistent")))
    assert recording is not None
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())
    runs.settle_recovered_run(
        run_id=run_id,
        drain=Drain.FREE,
        snapshot=Snapshot.NOT_NEEDED,
        finished_at=MonotonicClock().now(),
    )
    settled = _only_row(runs, run_id)
    assert settled["recorder"] == "running", settled
    assert runs.active_runs() == []

    daemon.recover(layout, runs, RunsAudit(layout))

    # The next start asked for that unit again, by the name the row holds.
    assert stuck.calls == [
        ("start", recording.unit),
        ("stop", recording.unit),
        ("stop", recording.unit),
    ]
    # The artifact settled once and says what it said before.
    assert _only_row(runs, run_id) == settled


class EndedUnitRecorder(StuckRecorder):
    """A recorder whose unit systemd reports ended, `inactive` or `failed`,
    and whose stop returns. Whether a process of it is left is the recorder's
    own cgroup's answer, which the test writes."""

    def stop(self, unit: str, *, timeout: float | None = None) -> None:
        self.calls.append(("stop", unit))

    def active(self, unit: str, *, timeout: float | None = None) -> bool:
        return False


def test_a_recorder_whose_cgroup_still_holds_a_process_keeps_its_claim(
    capture_tools, gui_store, monkeypatch
) -> None:
    """A unit systemd calls ended is not a recorder proved gone.

    `inactive` and `failed` are what systemd decided about the unit. A stop
    whose final SIGKILL left a process behind ends the unit `failed` with that
    process still in its cgroup, writing to the file and drawing from the
    display. The claim dropped on the unit's state alone, so nothing asked for
    that recorder again and the next run could be given its display, and the
    settle read a file something may still be writing. The recorder's own
    cgroup is what answers, by the rule a run scope's drain already reads:
    gone, or `populated 0`.
    """
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    ended = EndedUnitRecorder()
    monkeypatch.setattr(artifacts, "recorder_units", lambda: ended)
    _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(94, Path("/nonexistent")))
    assert recording is not None
    _write_playable(recording.path)
    cgroup = layout.cgroup_root / "system.slice" / f"{recording.unit}.service"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.events").write_text("populated 1\nfrozen 0\n")

    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    settled = _only_row(runs, run_id)
    assert settled["recorder"] == "running", "a live cgroup keeps the claim"
    assert (settled["state"], settled["reason"]) == (
        artifacts.STATE_FAILED,
        artifacts.RECORDER_UNAVAILABLE,
    ), settled
    assert settled["bytes"] is None and settled["sha256"] is None

    daemon.recover(layout, runs, RunsAudit(layout))
    assert _only_row(runs, run_id)["recorder"] == "running"

    (cgroup / "cgroup.events").write_text("populated 0\nfrozen 0\n")
    daemon.recover(layout, runs, RunsAudit(layout))
    assert _only_row(runs, run_id)["recorder"] == "stopped", "the cgroup emptied"


def test_a_recorder_on_a_host_whose_slice_cannot_be_read_keeps_its_claim(
    capture_tools, gui_store, monkeypatch
) -> None:
    """A cgroup that is not there means the recorder is gone only where its
    slice is. With no cgroup v2 `system.slice` to look in, nothing was read."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    monkeypatch.setattr(artifacts, "recorder_units", EndedUnitRecorder)
    _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(94, Path("/nonexistent")))
    assert recording is not None
    _write_playable(recording.path)
    events = layout.cgroup_root / "system.slice" / "cgroup.events"
    events.unlink()

    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    assert _only_row(runs, run_id)["recorder"] == "running"

    events.write_text("populated 1\nfrozen 0\n")
    artifacts.release_held_recorders(runs)
    assert _only_row(runs, run_id)["recorder"] == "stopped"


def _hanging_systemd(argv, **kwargs):
    """A systemd that starts a unit and then answers nothing about it."""
    if argv[0] == "systemd-run":
        return subprocess.CompletedProcess(argv, 0, "", "")
    time.sleep(min(kwargs["timeout"], 3.0))
    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])


@pytest.mark.parametrize("by", ["a start", "the run's settle"])
def test_recorders_that_will_not_stop_are_not_waited_for_one_by_one(
    gui_store, monkeypatch, by
) -> None:
    """A pass over the recorders of earlier turns is bounded as a whole.

    A start asks before it serves, a settle of a dropped run holds the claim
    loop, and a stopping daemon has one minute for all its runs. Each recorder
    was given 90 s to stop and 30 s to say whether it had. Nothing waits for
    its file here, because the artifact fails either way, so the claim stays
    for the next start (3E-Z-3)."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    monkeypatch.setattr(
        artifacts,
        "recorder_units",
        lambda: artifacts.RecorderUnits(runner=_hanging_systemd),
    )
    for number in (94, 95, 96):
        assert _record_one(layout, runs, run_id, _lease(number, Path("/nonexistent")))
    monkeypatch.setattr(artifacts, "RECOVERY_SECONDS", 0.5, raising=False)

    began = time.monotonic()
    if by == "a start":
        artifacts.release_held_recorders(runs)
    else:
        artifacts.settle_recorded(
            runs, runs.read_active_run(run_id), clock=MonotonicClock()
        )
    took = time.monotonic() - began

    assert took < 2.5, f"the pass waited {took:.1f} s on a 0.5 s budget"
    rows = _artifact_rows(runs, run_id)
    assert [row["recorder"] for row in rows] == ["running"] * 3
    settled = artifacts.STATE_RECORDING if by == "a start" else artifacts.STATE_FAILED
    assert [row["state"] for row in rows] == [settled] * 3


def test_a_recorder_that_will_not_stop_keeps_no_other_one(
    gui_store, monkeypatch
) -> None:
    """Every start reads the claims in one order, so each stop gets its share
    of the pass: a first one that took all of it would leave the ones after it
    for ever (3E-Z-3). Three that hung did, because each was asked whether it
    had stopped after its stop had spent its share (3E-AA-2)."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    monkeypatch.setattr(
        artifacts,
        "recorder_units",
        lambda: artifacts.RecorderUnits(runner=_hanging_systemd),
    )
    recordings = [
        _record_one(layout, runs, run_id, _lease(number, Path("/nonexistent")))
        for number in (94, 95, 96, 97)
    ]
    # The pass reads the claims by time and then by id, and four recordings of
    # one moment may share a time.
    order = [row.unit for row in runs.held_recorders()]
    assert len(recordings) == len(order) == 4
    hung = {f"{unit}.service" for unit in order[:3]}

    def systemd(argv, **kwargs):
        if argv[-1] in hung:
            time.sleep(kwargs["timeout"])
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "inactive\n", "")

    monkeypatch.setattr(
        artifacts, "recorder_units", lambda: artifacts.RecorderUnits(runner=systemd)
    )
    artifacts.release_held_recorders(runs)

    left = {str(row["unit"]): row["recorder"] for row in _artifact_rows(runs, run_id)}
    assert [left[unit] for unit in order] == ["running"] * 3 + ["stopped"]


def test_every_recorder_pass_gets_on_however_small_its_shares_are(
    gui_store, monkeypatch
) -> None:
    """A stop that systemd answered is a stop, even past its share of the pass.

    With many claims, or few after some that hung, a share is shorter than one
    answer takes. Every answer then came too late to count, no claim went, and
    each start asked for the same ones in the same order (3E-BB-1)."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    monkeypatch.setattr(artifacts, "recorder_units", EndedUnitRecorder)
    for number in (94, 95, 96, 97):
        assert _record_one(layout, runs, run_id, _lease(number, Path("/nonexistent")))

    def slow_systemd(argv, **kwargs):
        time.sleep(0.15)
        return subprocess.CompletedProcess(argv, 0, "inactive\n", "")

    monkeypatch.setattr(
        artifacts,
        "recorder_units",
        lambda: artifacts.RecorderUnits(runner=slow_systemd),
    )
    monkeypatch.setattr(artifacts, "RECOVERY_SECONDS", 0.4)

    held = 4
    while held:
        artifacts.release_held_recorders(runs)
        left = len(runs.held_recorders())
        assert left < held, f"a pass over {held} claims dropped none"
        held = left


def test_a_locked_store_holds_the_recorder_pass_no_longer_than_its_budget(
    gui_store, monkeypatch
) -> None:
    """The pass bounds its writes as it bounds its stops. A claim it could not
    write stays, and the next start asks again (3E-AA-3)."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    monkeypatch.setattr(artifacts, "recorder_units", EndedUnitRecorder)
    assert _record_one(layout, runs, run_id, _lease(94, Path("/nonexistent")))
    monkeypatch.setattr(artifacts, "RECOVERY_SECONDS", 0.5)

    with contextlib.closing(
        sqlite3.connect(layout.database, isolation_level=None)
    ) as other:
        other.execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        artifacts.release_held_recorders(runs)
        took = time.monotonic() - began
    assert took < 2.0, f"the pass waited {took:.1f} s on a 0.5 s budget"
    assert _only_row(runs, run_id)["recorder"] == "running"

    artifacts.release_held_recorders(runs)
    assert _only_row(runs, run_id)["recorder"] == "stopped"


def test_a_recorder_that_did_not_start_is_not_waited_for(
    gui_store, monkeypatch
) -> None:
    """A recording that never began has no file to finish, so its turn does not
    wait a turn's ninety seconds for its unit to stop. The worker has not been
    started yet, and a daemon that is asked to stop waits for this thread
    (3E-AA-4)."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)

    def systemd(argv, **kwargs):
        if argv[0] == "systemd-run":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return _hanging_systemd(argv, **kwargs)

    monkeypatch.setattr(
        artifacts, "recorder_units", lambda: artifacts.RecorderUnits(runner=systemd)
    )
    monkeypatch.setattr(artifacts, "RECOVERY_SECONDS", 0.5)

    began = time.monotonic()
    recording = _record_one(layout, runs, run_id, _lease(94, Path("/nonexistent")))
    took = time.monotonic() - began

    assert recording is None
    assert took < 3.0, f"the turn waited {took:.1f} s for a recording it never had"
    row = _only_row(runs, run_id)
    assert (row["state"], row["recorder"]) == (artifacts.STATE_FAILED, "running")


def test_a_claim_dropped_before_its_artifact_settled_asks_for_no_second_stop(
    recorder, gui_store
) -> None:
    """A stop this host already saw take is not asked for again.

    The claim and the artifact are two writes, and a daemon can end between
    them: the row then says the recorder stopped and the artifact never
    settled. A start that read the recording rows and asked each one's unit to
    stop would ask for a unit this host has already seen go, which is one more
    systemd job for nothing, and a name that another romper could by then have
    given to another recorder. So the start reads the claim each row holds and
    asks only where one is held, and settles the artifact either way.
    """
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    fake = recorder()
    _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(97, Path("/nonexistent")))
    assert recording is not None
    # What a crash between the two writes leaves: this host saw the unit stop,
    # and the artifact row is still recording.
    runs.drop_recorder_claim(run_id=run_id, artifact_id=recording.artifact_id)
    assert _only_row(runs, run_id)["state"] == artifacts.STATE_RECORDING
    asked = list(fake.calls)

    daemon.recover(layout, runs, RunsAudit(layout))

    assert fake.calls == asked, "the recorder was already proved gone"
    settled = _only_row(runs, run_id)
    assert settled["state"] == artifacts.STATE_FAILED
    assert settled["reason"] == artifacts.DAEMON_RESTARTED


def test_a_claim_the_store_cannot_drop_fails_no_turn(
    recorder, gui_store, monkeypatch
) -> None:
    """A settle writes the claim before the artifact, and a store file that
    could not be read is an `OSError`. The artifact settles all the same, and
    the claim stays for one more stop (3E-W-9)."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    recorder()
    _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(97, Path("/nonexistent")))
    assert recording is not None

    def unread(**_named: object) -> None:
        raise OSError(errno.EIO, "synthetic read error")

    monkeypatch.setattr(runs, "drop_recorder_claim", unread)

    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    assert _only_row(runs, run_id)["state"] == artifacts.STATE_FAILED


def test_a_recorder_whose_start_failed_asks_for_no_second_stop(
    recorder, gui_store
) -> None:
    """A start that failed and saw its unit gone leaves no claim behind.

    systemd may take the job before the start fails, so the start stops the
    unit its row already names. Once this host has seen that unit is not
    running there is nothing left to stop, and the turn runs on unrecorded:
    the next start asks for nothing, however the artifact settled.
    """
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    fake = recorder(fail_start=True)
    _ready_workspace(layout, runs, env, run_id)

    assert _record_one(layout, runs, run_id, _lease(93, Path("/nonexistent"))) is None
    assert [name for name, _ in fake.calls] == ["start", "stop"]
    assert _only_row(runs, run_id)["reason"] == artifacts.RECORDER_UNAVAILABLE

    daemon.recover(layout, runs, RunsAudit(layout))

    assert [name for name, _ in fake.calls] == ["start", "stop"]


def test_a_recorder_a_settle_proved_gone_is_not_stopped_again(
    recorder, gui_store
) -> None:
    """A recorder this host saw stop is finished with.

    The claim the row keeps is for a unit nobody proved gone, so a settle
    that stopped its recorder and read it inactive leaves the next start
    nothing to ask for.
    """
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    fake = recorder(fail_start=False)
    _ready_workspace(layout, runs, env, run_id)
    # No display exists at this number, so the capture writes an empty file
    # and exits; what this test is about is the stop that follows.
    recording = _record_one(layout, runs, run_id, _lease(94, Path("/nonexistent")))
    assert recording is not None
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())
    assert not fake.active(recording.unit)

    daemon.recover(layout, runs, RunsAudit(layout))

    assert [name for name, _ in fake.calls] == ["start", "stop"]


def test_a_recording_that_wrote_nothing_is_failed_on_its_own_row(
    recorder, gui_store
) -> None:
    """A stop that finds no playable file is the artifact's failure: the row
    says failed with a reason, and it carries no size and no digest."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    recorder(fail_start=False)

    # No display exists at this number, so the capture writes an empty file and
    # exits; the settle reads it and refuses to call it complete.
    recording = _record_one(layout, runs, run_id, _lease(94, Path("/nonexistent")))
    assert recording is not None
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    row = _only_row(runs, run_id)
    assert row["state"] == artifacts.STATE_FAILED, row
    assert row["reason"] == artifacts.RECORDING_UNPLAYABLE
    assert row["bytes"] is None and row["sha256"] is None
    assert row["finished_at"] is not None


def test_daemon_restart_mid_recording_settles_the_artifact_failed_and_the_run_interrupted(
    recorder, gui_store
) -> None:
    """A daemon that ends while a recording runs leaves a row that names the
    unit. The next daemon stops that unit by name, fails the artifact, and the
    run settles interrupted on its own rules."""
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    fake = recorder(fail_start=False)

    _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(95, Path("/nonexistent")))
    assert recording is not None
    assert _only_row(runs, run_id)["state"] == artifacts.STATE_RECORDING

    daemon.recover(layout, runs, RunsAudit(layout))

    assert ("stop", recording.unit) in fake.calls
    row = _only_row(runs, run_id)
    assert row["state"] == artifacts.STATE_FAILED, row
    assert row["reason"] == artifacts.DAEMON_RESTARTED
    assert runs.show_run(run_id)["state"] == "interrupted"


def test_a_recording_its_run_outlived_is_settled_by_the_next_start(
    recorder, gui_store, monkeypatch
) -> None:
    """A store that refused one write leaves no recording unfinished for ever.

    The recorder had stopped and its row said so, the write that settles the
    artifact failed, and the run settled after it. A start read the claims and
    the active runs, and this row was neither, so a client saw a recording
    that never ended. The start settles it and adds no event to a run that has
    already ended (3E-V-3)."""
    from romper.runs import daemon
    from romper.runs.audit import RunsAudit

    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    fake = recorder(fail_start=False)
    claim = _ready_workspace(layout, runs, env, run_id)
    recording = _record_one(layout, runs, run_id, _lease(94, Path("/nonexistent")))
    assert recording is not None

    def refuses(**_kwargs: object) -> bool:
        raise RunError("store_unavailable", "synthetic refused write")

    with monkeypatch.context() as patch:
        patch.setattr(runs, "settle_artifact", refuses)
        artifacts.settle(
            runs, run_id=run_id, recording=recording, clock=MonotonicClock()
        )
    runs.fail_run(
        run_id=run_id,
        turn_id=claim.turn_id,
        reason="worker_failed",
        finished_at=MonotonicClock().now(),
        worker_held=False,
    )
    left = _only_row(runs, run_id)
    assert (left["state"], left["recorder"]) == (artifacts.STATE_RECORDING, "stopped")

    def events() -> list[str]:
        with runs._read_conn() as conn:
            rows = conn.execute(
                "SELECT type FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
            ).fetchall()
        return [str(row["type"]) for row in rows]

    before = events()
    daemon.recover(layout, runs, RunsAudit(layout))

    settled = _only_row(runs, run_id)
    assert settled["state"] == artifacts.STATE_FAILED, settled
    assert settled["reason"] == artifacts.DAEMON_RESTARTED
    assert events() == before
    assert [name for name, _ in fake.calls] == ["start", "stop"]


def test_a_turn_a_daemon_stop_ends_keeps_the_recording_it_made(
    capture_tools, bwrap, screen, screen_lease, recorder, displays, gui_store
) -> None:
    """A daemon asked to stop ends each turn itself, and that turn's own
    teardown stops the recorder and reads the file. So a restart leaves a
    recording that is `complete`; only a daemon that died leaves one `failed`.
    The host proof reads this row after a restart (3E-V-8)."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    mine = screen()
    lease = screen_lease(mine)
    displays.invocation = lease.invocation_id
    fake = recorder(fail_start=False, wait_for_bytes=True)

    with pytest.raises(WorkerAbandoned):
        _drive_one_turn(
            layout, runs, env, run_id, lease, bwrap, stopping=lambda: bool(fake.procs)
        )

    row = _only_row(runs, run_id)
    assert (row["state"], row["recorder"]) == (artifacts.STATE_COMPLETE, "stopped")


def test_a_failed_recording_does_not_fail_the_run(
    capture_tools, bwrap, screen, screen_lease, recorder, displays, gui_store
) -> None:
    """A turn whose recorder never started still runs, settles completed and
    keeps its snapshot. The artifact is failed on its own row."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    mine = screen()
    lease = screen_lease(mine)
    displays.invocation = lease.invocation_id
    recorder(fail_start=True)

    settled = _drive_one_turn(layout, runs, env, run_id, lease, bwrap)

    assert settled == "completed", runs.show_run(run_id)
    run = runs.show_run(run_id)
    assert run["state"] == "completed", run
    assert run["snapshot_status"] == "verified", run
    row = _only_row(runs, run_id)
    assert row["state"] == artifacts.STATE_FAILED, row
    assert row["reason"] == artifacts.RECORDER_UNAVAILABLE


def test_a_gui_turn_records_one_artifact_and_stops_it_at_the_settle(
    capture_tools, bwrap, screen, screen_lease, recorder, displays, gui_store
) -> None:
    """One recording per turn (O6): the driver starts one before the worker and
    stops that one at the settle, whatever the turn did."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    mine = screen()
    lease = screen_lease(mine)
    displays.invocation = lease.invocation_id
    fake = recorder(fail_start=False, wait_for_bytes=True)

    settled = _drive_one_turn(layout, runs, env, run_id, lease, bwrap)

    assert settled == "completed", runs.show_run(run_id)
    row = _only_row(runs, run_id)
    assert row["state"] == artifacts.STATE_COMPLETE, row
    assert [name for name, _ in fake.calls] == ["start", "stop"]
    assert record.valid_video(
        layout.run_dir(run_id) / artifacts.ARTIFACTS / str(row["name"])
    )


def _ready_workspace(
    layout: RunsLayout, runs: RunStore, env: LocalRunsEnv, run_id: str
):
    """Claim this run and build the checkout its worker would get, the way the
    daemon's own claimed-run path does. The claim it returns is what a turn
    is driven from."""
    from romper.runs import worktree

    claim = runs.claim_run(run_id)
    assert claim is not None
    run_dir = layout.run_dir(run_id)
    run_dir_fd = layout.open_run_dir(run_id, create=True)
    try:
        codex.ensure_codex_fixture_available()
        repo = RepoConfig(slug="scratch", path=env.scratch_repo, base_ref=BASE_REF)
        src_git_dir, _ = worktree.resolve_source_repo(layout, repo.path, repo.base_ref)
        worktree.validate_base_tree(src_git_dir, claim.base_sha, layout)
        worktree.prepare_run_workspace(
            run_dir_fd, run_dir, src_git_dir, repo.base_ref, claim.base_sha, layout
        )
        runs.mark_worktree_ready(run_id)
    finally:
        os.close(run_dir_fd)
    return claim


def _drive_one_turn(
    layout: RunsLayout,
    runs: RunStore,
    env: LocalRunsEnv,
    run_id: str,
    lease: DisplayLease,
    bwrap: Path,
    *,
    stopping: Callable[[], bool] | None = None,
) -> str:
    """Drive this run's one turn with a screen."""
    claim = _ready_workspace(layout, runs, env, run_id)
    run_dir_fd = layout.open_run_dir(run_id, create=False)
    lock_fd: int | None = None
    try:
        lock_fd = driver.take_worker_lock(layout, run_dir_fd)
        return driver.drive_turn(
            layout,
            runs,
            run_dir_fd,
            run_id=run_id,
            turn_id=claim.turn_id,
            turn_seq=claim.turn_seq,
            delivery=claim.delivery,
            base_sha=claim.base_sha,
            prompt=claim.prompt,
            prompt_digest=claim.prompt_digest,
            clock=MonotonicClock(claim.created_at),
            lock_fd=lock_fd,
            drain=driver.DrainProof(),
            sandbox=SandboxConfig(bwrap=bwrap),
            screen=lease,
            gui=GuiConfig(enabled=True, size="320x240", max_recording_seconds=30),
            stopping=stopping,
        )
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(run_dir_fd)


def test_run_recordings_are_absent_from_the_web_recordings_surfaces(
    recorder, gui_store, tmp_path: Path
) -> None:
    """The structural denial, both ways: after a GUI run the web surfaces list
    and serve nothing new, while a real desktop recording is still listed and
    still served."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    recorder(fail_start=False)
    recording = _record_one(layout, runs, run_id, _lease(96, Path("/nonexistent")))
    assert recording is not None
    recording.path.write_bytes(b"synthetic run recording")
    artifacts.settle(runs, run_id=run_id, recording=recording, clock=MonotonicClock())

    # A desktop recording of this host's own kind, in the one directory the web
    # reads, with the bytes a complete recording has.
    desktop_dir = tmp_path / "recordings"
    desktop_dir.mkdir(mode=0o750)
    recorder_desktop = record.Recorder(directory=desktop_dir)
    desktop = record.Recording(
        secrets.token_hex(16), ":77", "complete", time.time(), 10, 1024**2
    )
    recorder_desktop.save(desktop)
    (desktop_dir / f"{desktop.id}.mp4").write_bytes(b"synthetic desktop recording")

    # The run's artifact is written nowhere near the directory the web reads,
    # and the run recorder writes no `Recording` record for it at all.
    assert not recording.path.is_relative_to(record.DIRECTORY)
    assert not recording.path.is_relative_to(desktop_dir)
    assert sorted(path.name for path in desktop_dir.glob("*.json")) == [
        f"{desktop.id}.json"
    ]
    # The run recorder writes one file and no desktop `Recording` record, so
    # there is nothing for the web's reader to find wherever it looked.
    assert sorted(path.name for path in recording.path.parent.iterdir()) == [
        recording.name
    ]

    with TestClient(
        create_app(tmp_path / "usage.sqlite3", recordings=recorder_desktop),
        base_url="http://localhost",
    ) as client:
        listed = client.get("/romper/api/recordings")
        assert listed.status_code == 200
        assert [one["id"] for one in listed.json()] == [desktop.id]
        page = client.get("/romper/recordings")
        assert page.status_code == 200
        assert desktop.id in page.text
        assert recording.artifact_id not in page.text
        assert recording.path.name not in page.text

        served = client.get(f"/romper/recordings/{desktop.id}.mp4")
        assert served.status_code == 200
        assert served.content == b"synthetic desktop recording"

        for name in (recording.artifact_id, Path(recording.name).stem):
            refused = client.get(f"/romper/recordings/{name}.mp4")
            assert refused.status_code == 404, name
    assert recording.path.read_bytes() == b"synthetic run recording"


def test_a_run_token_reaches_no_desktop_recording(rest) -> None:
    """The other half of the denial: a run token is a key to run rows and to
    nothing of the desktop's.

    The two surfaces are two applications. The web pages are behind
    Cloudflare Access and read no run token at all, and the runs application
    serves one closed list of routes, which holds no recordings path for a
    token to reach.
    """
    from romper.runs.server import ROUTES
    from romper.runs.tokens import SCOPE_READ

    reader = rest.bearer("recordings-denied", scopes=(SCOPE_READ,), repos=("scratch",))
    for path in (
        "/romper/recordings",
        "/romper/api/recordings",
        f"/romper/recordings/{'a' * 32}.mp4",
        "/v1/recordings",
        f"/v1/recordings/{'a' * 32}.mp4",
    ):
        answered = rest.get(path, reader)
        assert answered.status_code == 404, (path, answered.text)
    assert not any("recording" in route.path for route in ROUTES)


def test_the_capture_module_opens_its_file_once_and_never_names_it_to_ffmpeg(
    tmp_path: Path,
) -> None:
    """Q12: root opens the artifact and passes the descriptor; ffmpeg writes to
    `pipe:1` and is given no path inside the artifacts directory."""
    path = tmp_path / "artifact.mp4"
    request = run_capture.CaptureRequest(
        path=path,
        display=":97",
        authority=tmp_path / "Xauthority",
        screen="320x240",
        seconds=5,
        limit_bytes=1024**2,
    )
    argv = run_capture.capture_argv(request)
    assert str(path) not in argv
    assert path.name not in " ".join(argv)
    assert argv[-1] == "pipe:1"
    assert "--fsize=1048576" in argv
    assert f"DISPLAY={request.display}" in argv
    assert f"XAUTHORITY={request.authority}" in argv

    # The file is created once, exclusively, and never followed through a link.
    path.write_bytes(b"already here")
    with pytest.raises(FileExistsError):
        run_capture.capture(request)
    assert path.read_bytes() == b"already here"


def test_a_stop_that_meets_an_ffmpeg_already_gone_is_no_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorder that passes a stop on to an ffmpeg that has gone has done
    its work, not failed.

    ffmpeg can finish between the moment this module reads whether it is
    running and the moment it passes the stop on, and the group of a process
    the kernel has reaped no longer exists. The stop was for ffmpeg, which
    stopped itself, so there is nothing left to signal: before this, the
    kernel's refusal came out of `capture` and left the unit failed, which
    the settle reads as a failed artifact.
    """
    request = run_capture.CaptureRequest(
        path=tmp_path / "artifact.mp4",
        display=":97",
        authority=tmp_path / "Xauthority",
        screen="320x240",
        seconds=5,
        limit_bytes=1024**2,
    )
    started = subprocess.Popen

    def ffmpeg_that_has_already_finished(argv, **kwargs):
        # A process of this recorder's own, in its own session as ffmpeg is,
        # that has exited and been reaped by the time the stop is passed on.
        proc = started(
            [sys.executable, "-c", "pass"],
            stdin=kwargs.get("stdin"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        proc.wait(timeout=CLI_TIMEOUT_SECONDS)
        os.kill(os.getpid(), signal.SIGTERM)
        return proc

    handlers = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    monkeypatch.setattr(
        run_capture.subprocess, "Popen", ffmpeg_that_has_already_finished
    )
    try:
        run_capture.capture(request)
    finally:
        signal.signal(signal.SIGINT, handlers[0])
        signal.signal(signal.SIGTERM, handlers[1])
    assert request.path.is_file()


def test_a_run_recorder_whose_ffmpeg_cannot_be_reaped_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill its encoder does not answer must not hold the recorder open.

    SIGKILL cannot be caught, and a process stuck in the kernel is still a
    process nothing can reap. A wait with no bound there keeps this unit
    active for as long as that lasts, and a settle waits on the unit, so the
    recorder's own bound is what ends it. `romper/record.py` holds the same
    bound for the desktop recorder.
    """

    class Unreapable:
        """ffmpeg as a process that never ends: running whenever it is asked,
        and a wait for it answers only a wait with a bound."""

        pid = 424_242

        def poll(self) -> None:
            return None

        def wait(self, timeout=None):
            assert timeout is not None, "the recorder waited for ffmpeg with no bound"
            raise subprocess.TimeoutExpired("ffmpeg", timeout)

    request = run_capture.CaptureRequest(
        path=tmp_path / "artifact.mp4",
        display=":97",
        authority=tmp_path / "Xauthority",
        screen="320x240",
        seconds=5,
        limit_bytes=1024**2,
    )
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        run_capture.os, "killpg", lambda pid, number: signals.append((pid, number))
    )
    monkeypatch.setattr(
        run_capture.subprocess, "Popen", lambda argv, **kwargs: Unreapable()
    )
    handlers = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))

    try:
        # The duration wait is the first one that cannot be answered, so the
        # recorder kills the group and then waits for what it killed.
        with pytest.raises(subprocess.TimeoutExpired):
            run_capture.capture(request)
    finally:
        signal.signal(signal.SIGINT, handlers[0])
        signal.signal(signal.SIGTERM, handlers[1])

    assert signals == [(Unreapable.pid, signal.SIGKILL)]


def test_the_capture_module_reads_its_whole_request_from_the_environment(
    tmp_path: Path,
) -> None:
    """The unit carries no secret and no argument: every input is one checked
    environment entry, and a missing or malformed one refuses."""
    request = run_capture.CaptureRequest(
        path=tmp_path / "artifact.mp4",
        display=":98",
        authority=tmp_path / "Xauthority",
        screen="320x240",
        seconds=7,
        limit_bytes=2 * 1024**2,
    )
    environment = run_capture.capture_environment(request)
    assert run_capture.CaptureRequest.from_environ(environment) == request
    for key in sorted(environment):
        short = {name: value for name, value in environment.items() if name != key}
        with pytest.raises(ValueError):
            run_capture.CaptureRequest.from_environ(short)
    for key, bad in (
        ("ROMPER_RUN_ARTIFACT", "relative.mp4"),
        ("ROMPER_RUN_DISPLAY", "localhost:98"),
        ("ROMPER_RUN_SCREEN", "huge"),
        ("ROMPER_RUN_SECONDS", "0"),
        ("ROMPER_RUN_BYTES", "-1"),
    ):
        with pytest.raises(ValueError):
            run_capture.CaptureRequest.from_environ({**environment, key: bad})


def _fixture_names(module: str) -> set[str]:
    """The fixtures one test module defines, read from its source."""
    tree = ast.parse(Path("tests", f"{module}.py").read_text(encoding="utf-8"))
    names = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            marker = decorator.func if isinstance(decorator, ast.Call) else decorator
            if isinstance(marker, ast.Attribute) and marker.attr == "fixture":
                names.add(node.name)
    return names


def test_the_plugins_this_file_registers_shadow_no_fixture() -> None:
    """`pytest_plugins` is session-wide: a module named there gives its
    fixtures to every test of the run, not only to this file.

    So two registered modules that define one name hand every later test
    whichever was registered last. That is how registering the GUI module
    here once gave every other run test a `runs_env` with no daemon, and 28
    tests that needed one failed in the full suite while each passed alone.
    """
    registered = {name: _fixture_names(name) for name in [*pytest_plugins, "conftest"]}
    shadowed = sorted(
        (one, other, sorted(registered[one] & registered[other]))
        for one in registered
        for other in registered
        if one < other and registered[one] & registered[other]
    )
    assert shadowed == []


def _artifact_writers(path: Path) -> list[int]:
    """The pids of this host that still hold this file open, read from /proc.

    A recorder that outlived the stop of its unit would still be writing the
    file the daemon has already read, so the size and digest the row published
    would name bytes a client can never fetch again.
    """
    wanted = path.stat()
    holders: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            for descriptor in (entry / "fd").iterdir():
                opened = descriptor.stat()
                if (opened.st_dev, opened.st_ino) == (wanted.st_dev, wanted.st_ino):
                    holders.append(int(entry.name))
                    break
        except OSError:
            continue
    return holders


def test_a_stop_in_the_moment_after_the_start_ends_the_recorder_cleanly(
    capture_tools, screen, tmp_path: Path
) -> None:
    """A stop can land in the moment the recorder opened its file, and the
    recorder still ends on its own terms.

    `systemctl stop` sends this process a SIGINT, and a turn can finish in the
    moment after its recording started. The artifact file appearing is what
    says this program is running: from then on a capture killed by that
    signal, rather than one that ends itself, leaves its unit failed and can
    leave the ffmpeg it had just forked writing a file the daemon has read.
    """
    mine = screen()
    artifact = tmp_path / "early-stop.mp4"
    request = run_capture.CaptureRequest(
        path=artifact,
        display=f":{mine.number}",
        authority=mine.authority,
        screen="320x240",
        seconds=RECORD_SECONDS,
        limit_bytes=artifacts.MAX_RECORDING_BYTES,
    )
    recorder_process = subprocess.Popen(
        [sys.executable, "-I", "-m", run_capture.__name__],
        env=run_capture.capture_environment(request),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
    while time.monotonic() < deadline and not artifact.exists():
        time.sleep(0.005)
    assert artifact.is_file(), "the capture never opened its file"
    recorder_process.send_signal(signal.SIGINT)

    assert recorder_process.wait(timeout=CLI_TIMEOUT_SECONDS) == 0
    assert _artifact_writers(artifact) == []


def test_the_media_type_comes_from_the_fixed_table(gui_store) -> None:
    """No artifact's content type is ever read from the file or from a
    request: one kind, one media type, one suffix."""
    assert set(artifacts.MEDIA_TYPES) == {artifacts.RECORDING}
    assert artifacts.MEDIA_TYPES[artifacts.RECORDING] == "video/mp4"
    assert artifacts.artifact_name("a" * 32) == f"{'a' * 32}.mp4"
    for bad in ("", "A" * 32, "a" * 31, "../a" * 8, "a" * 32 + "b"):
        with pytest.raises(ValueError):
            artifacts.artifact_name(bad)
        with pytest.raises(ValueError):
            artifacts.recorder_unit(bad)


def test_the_gui_table_takes_a_recording_cap() -> None:
    """The one bound an operator sets on a recording's length."""
    from romper.runs import parse_gui_table, parse_runs_table

    repos = {"scratch": {"path": "/repos/scratch", "base_ref": "refs/heads/main"}}
    table = {"repos": repos, "gui": {"enabled": True, "max_recording_seconds": 60}}
    assert parse_runs_table(table) is not None
    assert parse_gui_table(table).max_recording_seconds == 60
    assert GuiConfig().max_recording_seconds == artifacts.DEFAULT_RECORDING_SECONDS
    for bad in (0, -1, "60", 86401):
        with pytest.raises(RunError) as refused:
            parse_runs_table({"repos": repos, "gui": {"max_recording_seconds": bad}})
        assert refused.value.code == "invalid_config"
        with pytest.raises(RunError) as refused:
            parse_gui_table({"gui": {"max_recording_seconds": bad}})
        assert refused.value.code == "invalid_config"
        assert "runs.gui" in str(refused.value)


def test_the_artifacts_directory_is_never_handed_to_the_worker(gui_store) -> None:
    """The run account is given the worktree and the home, and the artifacts
    directory is not one of them, so a worker has no path to a recording."""
    source = Path("romper/runs/layout.py").read_text(encoding="utf-8")
    handover = source.split("def give_worker_dirs", 1)[1].split("\n    def ", 1)[0]
    assert "ARTIFACTS" not in handover and "artifacts" not in handover
    assert json.dumps(artifacts.ARTIFACTS) == '"artifacts"'


def _plant_artifact(
    env: LocalRunsEnv,
    run_id: str,
    *,
    state: str,
    body: bytes = b"synthetic artifact bytes",
) -> dict[str, object]:
    """Give a completed run one artifact, through the store's own writers and
    the recorder's own file rules, so the serving tests read a real row and a
    real root-only file.

    Only the daemon ever writes one in earnest; a local root gives a run no
    display at all, so a serving test plants what a host would have left.
    """
    layout = RunsLayout.local(env.local_root)
    try:
        runs = RunStore(layout)
        with runs._write_tx() as conn:
            conn.execute("UPDATE runs SET gui = 1 WHERE run_id = ?", (run_id,))
        ident = artifacts.new_artifact_id()
        name = artifacts.artifact_name(ident)
        runs.insert_artifact(
            artifact_id=ident,
            run_id=run_id,
            turn_id=None,
            kind=artifacts.RECORDING,
            name=name,
            media_type=artifacts.MEDIA_TYPES[artifacts.RECORDING],
            unit=artifacts.recorder_unit(ident),
            display=99,
            display_generation=secrets.token_hex(16),
            created_at=MonotonicClock().now(),
        )
        run_dir_fd = _run_dir_fd(layout, run_id)
        try:
            dir_fd = artifacts.open_artifacts_dir(layout, run_dir_fd)
        finally:
            os.close(run_dir_fd)
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
        finally:
            os.close(dir_fd)
        if state != artifacts.STATE_RECORDING:
            runs.settle_artifact(
                run_id=run_id,
                artifact_id=ident,
                state=state,
                size=len(body) if state == artifacts.STATE_COMPLETE else None,
                sha256=(
                    hashlib.sha256(body).hexdigest()
                    if state == artifacts.STATE_COMPLETE
                    else None
                ),
                reason=None
                if state == artifacts.STATE_COMPLETE
                else artifacts.RECORDING_UNPLAYABLE,
                finished_at=MonotonicClock().now(),
                event=None,
            )
        [listed] = [
            one for one in runs.list_artifacts(run_id) if one["artifact_id"] == ident
        ]
        return {**listed, "name": name, "body": body}
    finally:
        layout.close()


def test_artifact_fetch_needs_read_scope_and_the_run_s_repo(rest) -> None:
    """3D's gate, on the bytes: no token is 401, a scope-poor or cross-repo
    token is 403, and a `runs:read` token for the run's own repository gets the
    file with the digest its row published."""
    from test_runs_resume_e2e import _completed_run

    from romper.runs.tokens import SCOPE_READ, SCOPE_STOP

    run_id = str(_completed_run(rest.env, "SYNTHETIC-ARTIFACT-GATE")["run_id"])
    planted = _plant_artifact(rest.env, run_id, state=artifacts.STATE_COMPLETE)
    listing = f"/v1/runs/{run_id}/artifacts"
    fetch = f"{listing}/{planted['artifact_id']}"

    for path in (listing, fetch):
        assert rest.get(path, None).status_code == 401, path
        assert rest.get(path, "not-a-bearer").status_code == 401, path

    poor = rest.bearer("artifact-no-read", scopes=(SCOPE_STOP,), repos=("scratch",))
    for path in (listing, fetch):
        refused = rest.get(path, poor)
        assert refused.status_code == 403, (path, refused.text)
        assert refused.json()["error"] == "insufficient_scope", refused.text

    elsewhere = rest.bearer(
        "artifact-other-repo", scopes=(SCOPE_READ,), repos=("other",)
    )
    for path in (listing, fetch):
        refused = rest.get(path, elsewhere)
        assert refused.status_code == 403, (path, refused.text)
        assert refused.json()["error"] == "repo_not_allowed", refused.text

    reader = rest.bearer("artifact-reader", scopes=(SCOPE_READ,), repos=("scratch",))
    listed = rest.get(listing, reader)
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"artifacts": [planted_object(planted)]}

    served = rest.get(fetch, reader)
    assert served.status_code == 200, served.text
    assert served.content == planted["body"]
    assert hashlib.sha256(served.content).hexdigest() == planted["sha256"]
    assert served.headers["content-type"] == "video/mp4"
    # The answer carries no path of this host and no name of the file.
    assert str(rest.env.local_root) not in served.headers.get("content-disposition", "")
    for value in listed.text, served.headers.get("content-disposition", ""):
        assert str(planted["name"]) not in value


def planted_object(planted: dict[str, object]) -> dict[str, object]:
    """The artifact as a surface answers it: the planted row without the two
    fields only this host keeps."""
    return {key: value for key, value in planted.items() if key not in ("name", "body")}


def test_recording_artifact_fetch_is_409_until_it_completes(rest) -> None:
    """A partial file is never served: a recording answers 409 with its state,
    and so does one that failed."""
    from test_runs_resume_e2e import _completed_run

    from romper.runs.tokens import SCOPE_READ

    reader = rest.bearer("artifact-409", scopes=(SCOPE_READ,), repos=("scratch",))
    for state in (artifacts.STATE_RECORDING, artifacts.STATE_FAILED):
        run_id = str(
            _completed_run(rest.env, f"SYNTHETIC-ARTIFACT-409-{state}")["run_id"]
        )
        planted = _plant_artifact(rest.env, run_id, state=state)
        refused = rest.get(
            f"/v1/runs/{run_id}/artifacts/{planted['artifact_id']}", reader
        )
        assert refused.status_code == 409, (state, refused.text)
        body = refused.json()
        assert body["error"] == "artifact_unavailable", body
        assert body["state"] == state, body
        # The listing still answers, so a client learns what to wait for.
        listed = rest.get(f"/v1/runs/{run_id}/artifacts", reader)
        assert listed.status_code == 200, listed.text
        assert [one["state"] for one in listed.json()["artifacts"]] == [state]

    unknown = rest.get(f"/v1/runs/{run_id}/artifacts/{'f' * 32}", reader)
    assert unknown.status_code == 404, unknown.text
    assert unknown.json()["error"] == "artifact_not_found", unknown.text
    bad = rest.get(f"/v1/runs/{run_id}/artifacts/not-an-id", reader)
    assert bad.status_code == 400, bad.text


def test_the_bytes_come_from_the_file_the_fetch_verified(
    rest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch reads the file it checked, not a name it checked once.

    The checks are what hold a client to the run's own artifacts directory: a
    regular file, no symlink anywhere on the way, the trusted user's own, with
    nothing of it readable by any other account. Before this, the fetch closed
    that descriptor and handed back a path for the surface to open again, so
    whatever answered to the name at the second open was served instead.

    The swap lands the moment the checked handle comes back, which is the
    earliest point anything downstream could open that name again: it holds
    the size the fetch reports and the bytes the route sends to the one open
    file, not only the route. The route is the surface under test, because
    `--out` runs in its own process; both read the file the fetch opened.
    """
    from test_runs_resume_e2e import _completed_run

    from romper.runs.tokens import SCOPE_READ

    run_id = str(_completed_run(rest.env, "SYNTHETIC-ARTIFACT-FD")["run_id"])
    planted = _plant_artifact(rest.env, run_id, state=artifacts.STATE_COMPLETE)
    layout = RunsLayout.local(rest.env.local_root)
    try:
        path = artifacts.artifacts_dir(layout, run_id) / str(planted["name"])
    finally:
        layout.close()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(b"not this run's artifact")

    # The gate between the two steps: the fetch is given the file it checked,
    # and the name it came from is then taken over by a link out of the
    # directory, which is what a swap between the check and the read leaves.
    verified = operations.open_artifact_file

    def swap_after_the_check(*args, **kwargs):
        handle = verified(*args, **kwargs)
        path.unlink()
        path.symlink_to(elsewhere)
        return handle

    monkeypatch.setattr(operations, "open_artifact_file", swap_after_the_check)

    reader = rest.bearer("artifact-fd", scopes=(SCOPE_READ,), repos=("scratch",))
    served = rest.get(f"/v1/runs/{run_id}/artifacts/{planted['artifact_id']}", reader)
    assert served.status_code == 200, served.text
    assert served.content == planted["body"]
    assert hashlib.sha256(served.content).hexdigest() == planted["sha256"]
    assert served.headers["content-length"] == str(len(planted["body"]))
    # The name is still the planted link, so nothing reopened it.
    assert path.is_symlink()


def test_the_cli_lists_a_run_s_artifacts_and_writes_the_bytes_out(
    rest, tmp_path: Path
) -> None:
    """`run artifacts` prints the same objects the route answers, and `--out`
    writes each complete artifact's bytes into a directory the caller names."""
    from test_runs_resume_e2e import _completed_run

    run_id = str(_completed_run(rest.env, "SYNTHETIC-ARTIFACT-CLI")["run_id"])
    planted = _plant_artifact(rest.env, run_id, state=artifacts.STATE_COMPLETE)

    listed = rest.cli_json("artifacts", run_id)
    assert listed == {"artifacts": [planted_object(planted)]}
    reader = rest.bearer("artifact-cli-parity", repos=("scratch",))
    assert rest.get(f"/v1/runs/{run_id}/artifacts", reader).json() == listed

    out = tmp_path / "out"
    out.mkdir()
    written = rest.cli_json("artifacts", run_id, "--out", str(out))
    name = f"{planted['artifact_id']}.mp4"
    assert [path.name for path in sorted(out.iterdir())] == [name]
    assert (out / name).read_bytes() == planted["body"]
    assert written["written"] == [str(out / name)]

    # A second write refuses rather than overwriting what is already there.
    again = rest.env.run_cli(
        "run",
        "artifacts",
        run_id,
        "--out",
        str(out),
        "--local-root",
        str(rest.env.local_root),
        "--json",
    )
    assert again.returncode == 1, again.stdout
    assert json.loads(again.stdout)["error"] == "invalid_request", again.stdout
    assert (out / name).read_bytes() == planted["body"]


def test_an_export_that_meets_one_taken_name_writes_nothing(
    rest, tmp_path: Path
) -> None:
    """`--out` refuses before it writes. A run leaves one recording per turn,
    and a name already taken by the second one refused only after the first had
    been copied out (3E-U-1)."""
    from test_runs_resume_e2e import _completed_run

    run_id = str(_completed_run(rest.env, "SYNTHETIC-ARTIFACT-EXPORT")["run_id"])
    for _ in range(2):
        _plant_artifact(rest.env, run_id, state=artifacts.STATE_COMPLETE)
    second = rest.cli_json("artifacts", run_id)["artifacts"][1]
    out = tmp_path / "out"
    out.mkdir()
    taken = out / f"{second['artifact_id']}.mp4"
    taken.write_bytes(b"SYNTHETIC-EARLIER-COPY")

    refused = rest.env.run_cli(
        "run",
        "artifacts",
        run_id,
        "--out",
        str(out),
        "--local-root",
        str(rest.env.local_root),
        "--json",
    )

    assert refused.returncode == 1, refused.stdout
    assert json.loads(refused.stdout)["error"] == "invalid_request", refused.stdout
    assert list(out.iterdir()) == [taken]
    assert taken.read_bytes() == b"SYNTHETIC-EARLIER-COPY"


def test_the_mcp_tool_answers_the_same_artifacts_as_the_route(rest) -> None:
    """One operation behind all three doors, so a tool client cannot be told
    something a route would not say."""
    from test_runs_resume_e2e import _completed_run

    from romper.runs import load_local_config
    from romper.runs.mcp_tools import TOOLS, RunArguments, ToolCall
    from romper.runs.tokens import SCOPE_READ, Grant

    run_id = str(_completed_run(rest.env, "SYNTHETIC-ARTIFACT-MCP")["run_id"])
    planted = _plant_artifact(rest.env, run_id, state=artifacts.STATE_COMPLETE)
    layout = RunsLayout.local(rest.env.local_root)
    try:
        config = load_local_config(layout, rest.env.local_root, rest.env.config_path)
        tool = TOOLS["run_artifacts"]
        caller = Caller(
            actor="token:artifact-mcp",
            transport=Transport.MCP,
            grant=Grant(
                name="artifact-mcp",
                digest="a" * 64,
                scopes=frozenset({SCOPE_READ}),
                repos=frozenset({"scratch"}),
            ),
        )
        answered = tool.call(
            ToolCall(layout=layout, config=config, caller=caller),
            RunArguments(run_id=run_id),
        )
        assert answered == {"artifacts": [planted_object(planted)]}

        elsewhere = Caller(
            actor="token:artifact-mcp-other",
            transport=Transport.MCP,
            grant=Grant(
                name="artifact-mcp-other",
                digest="b" * 64,
                scopes=frozenset({SCOPE_READ}),
                repos=frozenset({"other"}),
            ),
        )
        with pytest.raises(RunError) as refused:
            tool.call(
                ToolCall(layout=layout, config=config, caller=elsewhere),
                RunArguments(run_id=run_id),
            )
        assert refused.value.code == "repo_not_allowed"
    finally:
        layout.close()


def test_the_artifact_object_carries_no_path_and_no_unit(rest) -> None:
    """What a client is told about an artifact, and what stays on the host."""
    from test_runs_resume_e2e import _completed_run

    run_id = str(_completed_run(rest.env, "SYNTHETIC-ARTIFACT-FIELDS")["run_id"])
    planted = _plant_artifact(rest.env, run_id, state=artifacts.STATE_COMPLETE)
    answered = planted_object(planted)
    assert set(answered) == {
        "artifact_id",
        "run_id",
        "turn_seq",
        "kind",
        "media_type",
        "state",
        "bytes",
        "sha256",
        "reason",
        "created_at",
        "finished_at",
    }
    text = json.dumps(answered)
    assert "unit" not in text and "display" not in text
    assert str(planted["name"]) not in text
    assert artifacts.UNIT_PREFIX not in text


def test_a_fetch_opens_one_file_name_of_one_kind(gui_store) -> None:
    """The name a fetch opens is built again from the id inside it, so a name
    that holds a path or another suffix opens nothing, even when a readable
    file of the trusted user is really there under it."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    run_dir_fd = _run_dir_fd(layout, run_id)
    try:
        dir_fd = artifacts.open_artifacts_dir(layout, run_dir_fd)
        os.close(dir_fd)
    finally:
        os.close(run_dir_fd)
    ident = artifacts.new_artifact_id()
    directory = artifacts.artifacts_dir(layout, run_id)
    # Each of these is a real private file of this process, so only the name
    # rule can refuse it.
    for path in (
        directory / f"{ident}.mp4",
        directory / f"{ident}.json",
        directory / "short.mp4",
        directory.parent / f"{ident}.mp4",
    ):
        path.write_bytes(b"planted")
        path.chmod(0o600)

    with artifacts.open_artifact_file(
        layout, run_id=run_id, name=f"{ident}.mp4"
    ) as opened:
        assert opened.read() == b"planted"
        assert os.path.samestat(
            os.fstat(opened.fileno()), (directory / f"{ident}.mp4").stat()
        )
    for name in (
        f"{ident}.json",
        "short.mp4",
        f"../{ident}.mp4",
        "../../../etc/passwd",
    ):
        with pytest.raises(RunError) as refused:
            artifacts.open_artifact_file(layout, run_id=run_id, name=name)
        assert refused.value.code == artifacts.ARTIFACT_NOT_FOUND, name

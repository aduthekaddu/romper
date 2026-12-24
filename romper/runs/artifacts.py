"""What a run leaves behind as a file, and who may ever read it.

Today one kind: a recording of one turn of a GUI run (O6). The rules it lives
by are the opposite of the desktop recorder's, which is why this is a small
module of its own rather than a parameter of `romper/record.py:Recorder`
(Q11). A desktop recording is `root:romper 0640` under
`/var/lib/romper/recordings/`, listed and served by `romper-web` to anyone past
Cloudflare Access. A run artifact is root-only, mode 0600 in a 0700 directory
inside the run's own directory, and reaches a client only through a run token
that holds `runs:read` and the run's repository. Parameterizing the desktop
recorder would put those two one argument apart; the only thing they share is
`record.valid_video`, which is a pure check.

The order is the slice's invariant 3. The row is written first, with the exact
unit name, and only then does that unit start, so a daemon that dies in between
leaves the next one the one unit to stop and never a name it guessed. At the
turn's settle the daemon stops that unit, reads the file, and writes `complete`
with the size and the digest or `failed` with a reason. Nothing here raises at
the driver: a recording that fails is the artifact's own failure and never the
run's (Q13).
"""

import hashlib
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from romper import display as display_module
from romper import record
from romper.runs import (
    DEFAULT_RECORDING_SECONDS,
    GuiConfig,
    RunError,
    _run_capture,
    scopes,
)
from romper.runs.layout import ARTIFACTS, RunsLayout
from romper.runs.store import ArtifactRecord, RunStore, busy_left

# The one kind of artifact a run produces. The directory every artifact of a
# run lives in is the layout's, re-exported here because this module is what
# writes in it.
RECORDING = "recording"
# What an artifact's row says about it. A row is `recording` from the moment it
# is written until the settle reads the file.
STATE_RECORDING = "recording"
STATE_COMPLETE = "complete"
STATE_FAILED = "failed"
STATES = (STATE_RECORDING, STATE_COMPLETE, STATE_FAILED)
# One kind, one media type, one suffix. A client's `Content-Type` comes from
# here and never from the file or from the request.
MEDIA_TYPES = {RECORDING: "video/mp4"}
SUFFIXES = {RECORDING: ".mp4"}
# The unit one recording runs in. The id is the whole variable part, so a unit
# name can hold nothing a client ever sent.
UNIT_PREFIX = "romper-run-record-"
# What systemd may say about a recorder unit. A state outside this set is a
# systemd this code does not know, which is never read as "the file is
# finished": the display tables do the same (`romper/display.py`).
ACTIVE_STATES = frozenset(
    {"active", "activating", "deactivating", "reloading", "inactive", "failed"}
)
ARTIFACT_ID_RE = re.compile(r"[0-9a-f]{32}")
# Why an artifact is `failed`. Each is the artifact's own reason and never a
# run's: no code here reaches a client as a refusal.
RECORDER_UNAVAILABLE = "recorder_unavailable"
# Why a fetch is refused: this run has no such artifact, or the one it names
# is not a finished file a client may have. Both answer through 3D's ladder.
ARTIFACT_NOT_FOUND = "artifact_not_found"
ARTIFACT_UNAVAILABLE = "artifact_unavailable"
RECORDING_UNPLAYABLE = "recording_unplayable"
DAEMON_RESTARTED = "daemon_restarted"
# The most bytes one recording may hold. It is not a configuration key: it is
# the ceiling the kernel and ffmpeg are both given, so one turn can never fill
# the host's disk however long its screen is busy. How long one may run is
# `[runs.gui] max_recording_seconds`, whose default this re-exports.
MAX_RECORDING_BYTES = 2 * 1024**3
# How long a turn's own settle waits for its recorder to finish the file, past
# the unit's `TimeoutStopSec`, and for systemd to say whether it has.
STOP_SECONDS = 90.0
STATE_SECONDS = 30.0
# How long one pass over the recorders earlier turns left waits for systemd,
# and a turn for one that did not start. A start, the claim loop and a stopping
# daemon wait for these, and each artifact fails whatever its file holds.
RECOVERY_SECONDS = 5.0
# The least such a pass waits for one answer, however little it has left: a
# request cut off before systemd has it would never be carried out.
RECOVERY_FLOOR_SECONDS = 1.0
# The event every settled artifact appends, which is one of the canonical event
# types the store already holds.
ARTIFACT_EVENT = "artifact.created"


def new_artifact_id() -> str:
    return secrets.token_hex(16)


def artifact_id(value: object) -> str:
    """This id, if it is one. Every name built from an id goes through here,
    so neither a unit name nor a file name can hold anything else."""
    if not isinstance(value, str) or not ARTIFACT_ID_RE.fullmatch(value):
        raise ValueError("invalid artifact id")
    return value


def recorder_unit(value: object) -> str:
    return f"{UNIT_PREFIX}{artifact_id(value)}"


def artifact_name(value: object, kind: str = RECORDING) -> str:
    return f"{artifact_id(value)}{SUFFIXES[kind]}"


@dataclass(frozen=True)
class Recording:
    """One recording while it runs: the row's id, the exact unit, the file it
    writes and the display it reads. It lives in the daemon's memory, beside
    the display lease it was taken with."""

    artifact_id: str
    unit: str
    name: str
    path: Path
    display: int
    generation: str
    authority: Path
    screen: str
    seconds: int
    limit_bytes: int


def capture_request(recording: Recording) -> _run_capture.CaptureRequest:
    return _run_capture.CaptureRequest(
        path=recording.path,
        display=f":{recording.display}",
        authority=recording.authority,
        screen=recording.screen,
        seconds=recording.seconds,
        limit_bytes=recording.limit_bytes,
    )


def capture_environment(recording: Recording) -> dict[str, str]:
    """The environment this recording's unit is started with. It carries paths
    and bounds and no secret: the X cookie is named, never copied."""
    return _run_capture.capture_environment(capture_request(recording))


class RecorderUnits:
    """The transient unit one recording runs in.

    The unit is bound to the run's own display and to the run service, so it
    goes when either goes, and it is stopped with an interrupt so ffmpeg
    finishes the file it was writing. Every call names one unit in full; no
    call lists units and none holds a pattern.
    """

    def __init__(self, runner=subprocess.run) -> None:
        self.runner = runner

    def start(self, recording: Recording) -> None:
        display_unit = display_module.display_unit(
            f":{recording.display}", display_module.RUN_KIND
        )
        result = self.runner(
            [
                "systemd-run",
                "--quiet",
                "--collect",
                f"--unit={recording.unit}",
                "--slice=system.slice",
                f"--property=BindsTo={display_unit}",
                f"--property=After={display_unit}",
                "--property=BindsTo=romper-runs.service",
                "--property=KillSignal=SIGINT",
                "--property=KillMode=mixed",
                "--property=TimeoutStopSec=30",
                "--property=UMask=0077",
                *[
                    f"--setenv={key}={value}"
                    for key, value in sorted(capture_environment(recording).items())
                ],
                sys.executable,
                "-I",
                "-m",
                _run_capture.__name__,
            ],
            capture_output=True,
            timeout=30,
        )
        if result.returncode:
            raise ValueError("recorder unit failed to start")

    def stop(self, unit: str, *, timeout: float = STOP_SECONDS) -> None:
        # The name is read back through `unit_id`, so a row the store somehow
        # holds cannot reach systemd unchecked.
        checked = recorder_unit(unit_id(unit))
        result = self.runner(
            ["systemctl", "stop", f"{checked}.service"],
            capture_output=True,
            timeout=timeout,
        )
        if result.returncode:
            raise ValueError("recorder unit failed to stop")

    def active(self, unit: str, *, timeout: float = STATE_SECONDS) -> bool:
        """Whether systemd still has this recorder's own unit running.

        The stop cannot answer this: `systemctl stop` refuses a transient unit
        that already finished its file and was collected, and it can return
        for a unit it did not manage to end. `ActiveState` answers both, and a
        name systemd never heard of reads `inactive`.
        """
        checked = recorder_unit(unit_id(unit))
        result = self.runner(
            [
                "systemctl",
                "show",
                "--property=ActiveState",
                "--value",
                f"{checked}.service",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode:
            raise ValueError("recorder unit state could not be read")
        state = str(result.stdout).strip()
        if state not in ACTIVE_STATES:
            raise ValueError("recorder unit state is unknown")
        return state not in {"inactive", "failed"}


def unit_id(unit: object) -> str:
    """The artifact id a recorder unit's name holds, or a refusal."""
    if not isinstance(unit, str) or not unit.startswith(UNIT_PREFIX):
        raise ValueError("not a run recorder unit")
    return artifact_id(unit[len(UNIT_PREFIX) :])


def recorder_units() -> RecorderUnits:
    """The one recorder every run artifact is written by. It is a function so a
    test can hand the run path its own."""
    return RecorderUnits()


def artifacts_dir(layout: RunsLayout, run_id: str) -> Path:
    return layout.run_dir(run_id) / ARTIFACTS


def open_artifacts_dir(layout: RunsLayout, run_dir_fd: int) -> int:
    """The run's own artifacts directory, made on first use. It is a private
    0700 directory of the trusted user, like the snapshot store beside it, and
    it is never one of the two directories the worker is given."""
    try:
        return layout.open_run_subdir(run_dir_fd, ARTIFACTS)
    except OSError:
        return layout.open_run_subdir(run_dir_fd, ARTIFACTS, create=True)


def open_artifact_file(layout: RunsLayout, *, run_id: str, name: str) -> BinaryIO:
    """One artifact's file, open for reading, or a refusal.

    The file is reached through the run's own directory and the private
    artifacts directory inside it, so every rule those two are held to is
    checked again on the way: no symlink anywhere, the trusted user's own
    directory, and a plain file with nothing of it readable by any other
    account. The caller is given that file and never its path, because a path
    is checked once and opened again: whatever answered to the name at the
    second open would be what a client was served. The caller closes it.

    The name comes from a row this daemon wrote, and it is built again from
    the id inside it before it is used, so it is one file name of one kind and
    never a path.
    """
    try:
        rebuilt = artifact_name(Path(name).stem)
    except ValueError:
        rebuilt = None
    if rebuilt != name:
        raise RunError(ARTIFACT_NOT_FOUND, "artifact was not found")
    path = artifacts_dir(layout, run_id) / name
    try:
        run_dir_fd = layout.open_run_dir(run_id, create=False)
    except OSError:
        raise RunError(ARTIFACT_NOT_FOUND, "artifact was not found") from None
    try:
        dir_fd = layout.open_run_subdir(run_dir_fd, ARTIFACTS)
    except OSError:
        raise RunError(ARTIFACT_NOT_FOUND, "artifact was not found") from None
    finally:
        os.close(run_dir_fd)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        raise RunError(ARTIFACT_NOT_FOUND, "artifact was not found") from None
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != layout.trusted_uid
            or info.st_mode & 0o077
        ):
            raise RunError(
                "store_unavailable",
                f"{path} is not a private file of uid {layout.trusted_uid}",
            )
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def start(
    layout: RunsLayout,
    runs: RunStore,
    run_dir_fd: int,
    *,
    run_id: str,
    turn_id: int,
    turn_seq: int,
    screen,
    gui: GuiConfig,
    clock,
) -> Recording | None:
    """Record this turn, or leave it unrecorded and say why on its own row.

    The row comes first and carries the exact unit, so the unit this daemon is
    about to start is already named by something durable. A failure anywhere
    after that settles the row `failed` and returns None: the turn runs on
    unrecorded, because a recording is evidence attached to a run and never a
    condition of it (Q13).
    """
    ident = new_artifact_id()
    name = artifact_name(ident)
    recording = Recording(
        artifact_id=ident,
        unit=recorder_unit(ident),
        name=name,
        path=artifacts_dir(layout, run_id) / name,
        display=screen.display,
        generation=screen.generation,
        authority=screen.authority,
        screen=gui.size,
        seconds=gui.max_recording_seconds,
        limit_bytes=MAX_RECORDING_BYTES,
    )
    try:
        dir_fd = open_artifacts_dir(layout, run_dir_fd)
        os.close(dir_fd)
        runs.insert_artifact(
            artifact_id=recording.artifact_id,
            run_id=run_id,
            turn_id=turn_id,
            kind=RECORDING,
            name=recording.name,
            media_type=MEDIA_TYPES[RECORDING],
            unit=recording.unit,
            display=recording.display,
            display_generation=recording.generation,
            created_at=clock.now(),
        )
    except (OSError, ValueError, RunError, sqlite3.Error):
        # Nothing was recorded and nothing was started, so there is no row to
        # settle and no unit to stop.
        return None
    try:
        recorder_units().start(recording)
    except (OSError, ValueError, subprocess.SubprocessError):
        # systemd may have taken the job before the start failed, and the turn
        # keeps no handle: the unit the row already names is stopped here. The
        # row keeps its claim on a stop until this host sees that unit stop,
        # so a stop that could not be completed is asked for again at the next
        # start, whatever this settle writes about the artifact. No file is
        # kept, so the turn waits no longer than a recovery does.
        _drop_claim_once_stopped(
            runs,
            run_id=run_id,
            artifact_id=recording.artifact_id,
            unit=recording.unit,
            deadline=time.monotonic() + RECOVERY_SECONDS,
        )
        _settle_row(
            runs,
            run_id=run_id,
            recording=recording,
            turn_seq=turn_seq,
            state=STATE_FAILED,
            reason=RECORDER_UNAVAILABLE,
            clock=clock,
        )
        return None
    return recording


def settle(
    runs: RunStore,
    *,
    run_id: str,
    recording: Recording,
    turn_seq: int = 1,
    clock,
) -> None:
    """Stop this recording's own unit, read what it left, and write the row.

    The unit is stopped by the exact name the row holds, and the file is read
    only once systemd says that unit is not running any more. The capture
    writes a fragmented mp4, so a file something is still writing can be a
    playable video: reading its size and digest then would publish a `sha256`
    of bytes that are not the bytes a fetch returns. A recorder still running
    is the artifact's failure, with nothing published about its file. A file
    that is not a playable video is `failed` with a reason rather than a
    partial artifact a client could fetch. Nothing raises: this runs in a
    turn's teardown.

    A recorder this settle cannot see stop keeps the row's claim on another
    stop, which the next start reads. That claim and the artifact are two
    answers: the artifact fails here either way.
    """
    stop_failed = _stop_quietly(recording.unit)
    state = STATE_FAILED
    reason: str | None = (
        RECORDING_UNPLAYABLE if stop_failed is None else RECORDER_UNAVAILABLE
    )
    size: int | None = None
    digest: str | None = None
    running = _still_running(runs, recording.unit)
    if not running:
        _drop_recorder_claim(runs, run_id=run_id, artifact_id=recording.artifact_id)
    if running:
        _settle_row(
            runs,
            run_id=run_id,
            recording=recording,
            turn_seq=turn_seq,
            state=STATE_FAILED,
            reason=RECORDER_UNAVAILABLE,
            clock=clock,
        )
        return
    try:
        info = recording.path.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_size > 0
            and record.valid_video(recording.path)
        ):
            size, digest = _file_digest(recording.path)
            state, reason = STATE_COMPLETE, None
    except (OSError, ValueError):
        pass
    _settle_row(
        runs,
        run_id=run_id,
        recording=recording,
        turn_seq=turn_seq,
        state=state,
        reason=reason,
        size=size,
        digest=digest,
        clock=clock,
    )


def settle_recorded(runs: RunStore, run, *, clock) -> None:
    """Finish every recording a run of an earlier daemon left behind.

    Its row names the exact unit, which is stopped by that name and no other;
    the artifact is then `failed`, because nothing proved what the file holds
    and this daemon did not start the recorder. A run that recorded nothing
    has no row, so there is nothing to do.

    A row is here for its artifact, for its recorder, or for both: a stop an
    earlier pass could not complete keeps the row's claim after the artifact
    settled, so the unit is asked again here and the settle below leaves an
    artifact that has already settled as it is. A row whose claim has gone is
    a unit this host has already seen stop, so nothing asks it again: its
    artifact is the only thing left to write, which is what a daemon that
    ended between the two writes left behind.
    """
    if run is None:
        return
    unfinished = runs.unfinished_recordings(run.run_id)
    _stop_left_recorders(runs, [row for row in unfinished if row.recorder_held])
    for row in unfinished:
        runs.settle_artifact(
            run_id=run.run_id,
            artifact_id=row.artifact_id,
            state=STATE_FAILED,
            size=None,
            sha256=None,
            reason=DAEMON_RESTARTED,
            finished_at=clock.now(),
            event=_event_payload(
                artifact_id=row.artifact_id,
                turn_seq=row.turn_seq,
                state=STATE_FAILED,
                size=None,
                digest=None,
            ),
        )


def settle_outlived(runs: RunStore, *, clock) -> None:
    """Fail every recording whose run has settled and left it unfinished.

    The recorder's stop, the artifact and the run are three writes. A store
    that refused only the second leaves a settled run with a row that still
    says `recording`, and nothing that reads active runs or recorder claims
    finds it again. A start asks here. The run's log has ended, so the row
    changes and no event follows the run's last one. A write that is refused
    again leaves the row for the next start.
    """
    for row in runs.outlived_recordings():
        try:
            runs.settle_artifact(
                run_id=row.run_id,
                artifact_id=row.artifact_id,
                state=STATE_FAILED,
                size=None,
                sha256=None,
                reason=DAEMON_RESTARTED,
                finished_at=clock.now(),
            )
        except (OSError, RunError, sqlite3.Error):
            continue


def release_held_recorders(runs: RunStore) -> None:
    """Ask again for every recorder stop an artifact row still claims.

    A claim says this host has not seen one unit stop. The run that made it
    settles on its own clock: a stop that could not be proved leaves the
    claim, and the run's row goes terminal after it, so a pass that looked for
    claims among the active runs alone left exactly those recorders unasked,
    writing to a display the next run may be given. This pass reads the claims
    and no run state, and a start runs it before it releases any display.

    A unit this host still cannot see stop keeps its claim for the next start,
    and the artifact each row holds is left exactly as it settled: what a
    client may fetch is that row's own state, which this asks nothing about.
    """
    _stop_left_recorders(runs, runs.held_recorders())


def _stop_left_recorders(runs: RunStore, claims: list[ArtifactRecord]) -> None:
    """Ask each recorder these rows claim to stop, in one bounded pass.

    Each gets an equal share of what is left, so one that hangs leaves the
    ones after it their time. systemd goes on with a stop this gave up on, and
    a claim the pass did not drop stays for the next start.
    """
    deadline = time.monotonic() + RECOVERY_SECONDS
    for index, row in enumerate(claims):
        began = time.monotonic()
        if began >= deadline:
            return
        _drop_claim_once_stopped(
            runs,
            run_id=row.run_id,
            artifact_id=row.artifact_id,
            unit=row.unit,
            deadline=began + (deadline - began) / (len(claims) - index),
        )


def _drop_claim_once_stopped(
    runs: RunStore,
    *,
    run_id: str,
    artifact_id: str,
    unit: str,
    deadline: float | None = None,
) -> str | None:
    """Stop one recorder by the unit its row names, and drop the row's claim
    on another stop once this host can see that unit is not running.

    Answers what the stop said went wrong, or None. A stop that could not be
    completed, and a unit whose state this host cannot read, leave the claim
    where it is: the next start asks again. A caller with a budget passes the
    `time.monotonic()` it ends at.
    """
    failure = _stop_quietly(unit, deadline=deadline)
    if deadline is not None and time.monotonic() >= deadline:
        # The stop spent the whole share, so the unit has not been seen to stop
        # and the time left is the next recorder's.
        return failure
    if not _still_running(runs, unit, deadline=deadline):
        _drop_recorder_claim(
            runs, run_id=run_id, artifact_id=artifact_id, deadline=deadline
        )
    return failure


def _wait(usual: float, deadline: float | None) -> float:
    """How long to wait for one answer of systemd's: the usual time, or what
    is left of the caller's budget, down to the floor."""
    if deadline is None:
        return usual
    return max(RECOVERY_FLOOR_SECONDS, deadline - time.monotonic())


def _drop_recorder_claim(
    runs: RunStore, *, run_id: str, artifact_id: str, deadline: float | None = None
) -> None:
    """Write that the recorder has stopped, and let a store that cannot be
    written leave the claim: this runs in a teardown that raises nothing, and
    a claim that stays costs one more stop of a unit that has gone."""
    try:
        runs.drop_recorder_claim(
            run_id=run_id, artifact_id=artifact_id, busy=busy_left(deadline)
        )
    except (OSError, RunError, sqlite3.Error):
        pass


def _stop_quietly(unit: str, *, deadline: float | None = None) -> str | None:
    """Stop one recorder unit by its own name, and answer what went wrong.

    A stop that fails is not the turn's failure: the file the recorder left is
    what decides the artifact, and an artifact that cannot be proved finished
    is `failed` on its own row.
    """
    try:
        recorder_units().stop(unit, timeout=_wait(STOP_SECONDS, deadline))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return str(error)
    return None


def _still_running(runs: RunStore, unit: str, *, deadline: float | None = None) -> bool:
    """Whether anything of this recorder may still be running: systemd reports
    its unit running, or the unit's own cgroup still holds a process.

    `inactive` and `failed` are what systemd decided about the unit, not that
    every process of it has gone: a stop whose final SIGKILL left a process
    behind ends the unit `failed` with that process still in its cgroup. So a
    recorder is gone only once its cgroup is gone or reads `populated 0`, the
    rule a run scope's drain reads.

    A state or a cgroup that cannot be read is taken as running. Nothing about
    the file is published then, which is the answer that keeps a partial
    recording and a digest of bytes that are still changing out of a client's
    reach, and the claim stays for the next start to ask again.
    """
    try:
        if recorder_units().active(unit, timeout=_wait(STATE_SECONDS, deadline)):
            return True
        service = f"{recorder_unit(unit_id(unit))}.service"
        return scopes.cgroup_state(runs.layout.cgroup_root, service) == "populated"
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def _file_digest(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with os.fdopen(fd, "rb", closefd=False) as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
    finally:
        os.close(fd)
    return size, digest.hexdigest()


def _event_payload(
    *,
    artifact_id: str,
    turn_seq: int | None,
    state: str,
    size: int | None,
    digest: str | None,
) -> dict[str, object]:
    """What the run's event log says about one artifact: what it is and what
    became of it. It carries no path, as the artifact object does not."""
    payload: dict[str, object] = {
        "artifact_id": artifact_id,
        "kind": RECORDING,
        "media_type": MEDIA_TYPES[RECORDING],
        "state": state,
    }
    if turn_seq is not None:
        payload["turn_seq"] = turn_seq
    if size is not None:
        payload["bytes"] = size
    if digest is not None:
        payload["sha256"] = digest
    return payload


def _settle_row(
    runs: RunStore,
    *,
    run_id: str,
    recording: Recording,
    turn_seq: int,
    state: str,
    reason: str | None,
    size: int | None = None,
    digest: str | None = None,
    clock,
) -> None:
    try:
        runs.settle_artifact(
            run_id=run_id,
            artifact_id=recording.artifact_id,
            state=state,
            size=size,
            sha256=digest,
            reason=reason,
            finished_at=clock.now(),
            event=_event_payload(
                artifact_id=recording.artifact_id,
                turn_seq=turn_seq,
                state=state,
                size=size,
                digest=digest,
            ),
        )
    except (OSError, ValueError, RunError, sqlite3.Error):
        # A store that refused this write leaves the row `recording`, which the
        # next start settles, with its run or in `settle_outlived`. The turn's
        # own settle must not fail for it.
        return


__all__ = [
    "ARTIFACTS",
    "ARTIFACT_EVENT",
    "ARTIFACT_NOT_FOUND",
    "ARTIFACT_UNAVAILABLE",
    "DAEMON_RESTARTED",
    "DEFAULT_RECORDING_SECONDS",
    "MAX_RECORDING_BYTES",
    "MEDIA_TYPES",
    "RECORDER_UNAVAILABLE",
    "RECORDING",
    "RECORDING_UNPLAYABLE",
    "STATES",
    "STATE_COMPLETE",
    "STATE_FAILED",
    "STATE_RECORDING",
    "ArtifactRecord",
    "RecorderUnits",
    "Recording",
    "artifact_id",
    "artifact_name",
    "artifacts_dir",
    "capture_environment",
    "new_artifact_id",
    "open_artifact_file",
    "open_artifacts_dir",
    "recorder_unit",
    "recorder_units",
    "release_held_recorders",
    "settle",
    "settle_outlived",
    "settle_recorded",
    "start",
]

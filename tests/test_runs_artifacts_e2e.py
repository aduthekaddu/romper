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

import hashlib
import json
import os
import pwd
import secrets
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS
from starlette.testclient import TestClient
from test_runs_core_e2e import LocalRunsEnv
from test_runs_gui_e2e import (  # noqa: F401  (screen and bwrap are fixtures)
    PROMPT,
    bwrap,
    displays,
    gui_store,
    runs_env,
    screen,
)
from test_runs_gui_e2e import _gui_run as _gui_run_row

from romper import record
from romper.runs import GuiConfig, RepoConfig, SandboxConfig, artifacts, codex, driver
from romper.runs import _run_capture as run_capture
from romper.runs.driver import MonotonicClock
from romper.runs.launcher import DisplayLease
from romper.runs.layout import RunsLayout
from romper.runs.store import RunStore
from romper.web.server import create_app

pytest_plugins = ["test_runs_core_e2e", "test_runs_gui_e2e"]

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

    def __init__(self, *, fail_start: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_start = fail_start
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

    def stop(self, unit: str) -> None:
        self.calls.append(("stop", unit))
        proc = self.procs.pop(unit, None)
        if proc is None:
            return
        if proc.poll() is None:
            proc.send_signal(2)
        proc.wait(timeout=CLI_TIMEOUT_SECONDS)

    def close(self) -> None:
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
    return DisplayLease(
        display=number,
        generation=secrets.token_hex(16),
        socket=Path(f"/tmp/.X11-unix/X{number}"),
        authority=authority,
        invocation_id="d" * 32,
    )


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
            gui=GuiConfig(
                enabled=True, size="320x240", max_recording_seconds=seconds
            ),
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
    assert not any(
        "*" in unit or "?" in unit for _, unit in fake.calls
    ), fake.calls
    assert _only_row(runs, other_id)["state"] == artifacts.STATE_RECORDING

    # The real unit manager names the same unit and nothing else.
    argv: list[list[str]] = []
    units = artifacts.RecorderUnits(
        runner=lambda command, **kwargs: argv.append(list(command))
        or subprocess.CompletedProcess(command, 0, b"", b"")
    )
    units.stop(theirs.unit)
    assert argv == [["systemctl", "stop", f"{theirs.unit}.service"]]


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


def test_a_failed_recording_does_not_fail_the_run(
    capture_tools, bwrap, screen, recorder, displays, gui_store
) -> None:
    """A turn whose recorder never started still runs, settles completed and
    keeps its snapshot. The artifact is failed on its own row."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    mine = screen()
    lease = _lease(mine.number, mine.authority)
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
    capture_tools, bwrap, screen, recorder, displays, gui_store
) -> None:
    """One recording per turn (O6): the driver starts one before the worker and
    stops that one at the settle, whatever the turn did."""
    layout, runs, env = gui_store
    run_id = _gui_run_row(layout, runs, env)
    mine = screen()
    lease = _lease(mine.number, mine.authority)
    displays.invocation = lease.invocation_id
    fake = recorder(fail_start=False)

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
            prompt_digest=claim.prompt_digest,
            clock=MonotonicClock(claim.created_at),
            lock_fd=lock_fd,
            sandbox=SandboxConfig(bwrap=bwrap),
            screen=lease,
            gui=GuiConfig(enabled=True, size="320x240", max_recording_seconds=30),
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


def test_the_gui_table_takes_a_recording_cap(runs_env: LocalRunsEnv) -> None:
    """The one bound an operator sets on a recording's length."""
    from romper.runs import RunError, parse_gui_table, parse_runs_table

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

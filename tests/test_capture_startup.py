import errno
import os
import signal
import subprocess
import time
from types import SimpleNamespace

import pytest

from romper.desktop import DesktopError
from romper.record import Recorder, Recording, capture


@pytest.fixture
def running_recording(tmp_path, monkeypatch):
    recorder = Recorder(directory=tmp_path)
    record = Recording("a" * 32, ":78", "running", time.time(), 10, 1024**2)
    recorder.save(record)
    monkeypatch.setattr("romper.record.Recorder.configured", lambda: recorder)
    # `capture` takes the stop signals first, and a test that calls it in this
    # process gets this process's own handlers back.
    handlers = {
        name: signal.getsignal(name) for name in (signal.SIGINT, signal.SIGTERM)
    }
    yield recorder, record
    for name, handler in handlers.items():
        signal.signal(name, handler)


def test_capture_marks_environment_lookup_failure_as_failed(
    running_recording, monkeypatch
):
    recorder, record = running_recording
    failure = DesktopError("display is unavailable")

    def current_env(**kwargs):
        raise failure

    monkeypatch.setattr("romper.record.desktop.current_env", current_env)

    with pytest.raises(DesktopError) as raised:
        capture(record.id)

    assert raised.value is failure
    assert not (recorder.directory / f"{record.id}.mp4").exists()
    assert recorder.get(record.id).state == "failed"


def test_capture_marks_existing_output_failure_as_failed_without_changing_file(
    running_recording, monkeypatch
):
    recorder, record = running_recording
    path = recorder.directory / f"{record.id}.mp4"
    path.write_bytes(b"existing video")
    monkeypatch.setattr(
        "romper.record.desktop.current_env", lambda **kwargs: {"DISPLAY": ":78"}
    )
    real_open = os.open
    failures = []

    def open_file(*args, **kwargs):
        try:
            return real_open(*args, **kwargs)
        except FileExistsError as failure:
            failures.append(failure)
            raise

    monkeypatch.setattr("romper.record.os.open", open_file)

    with pytest.raises(FileExistsError) as raised:
        capture(record.id)

    assert failures == [raised.value]
    assert path.read_bytes() == b"existing video"
    assert recorder.get(record.id).state == "failed"


def test_capture_closes_output_after_ownership_failure(running_recording, monkeypatch):
    recorder, record = running_recording
    monkeypatch.setattr(
        "romper.record.desktop.current_env", lambda **kwargs: {"DISPLAY": ":78"}
    )
    failure = PermissionError("cannot set recording ownership")
    descriptors = []

    def fchown(fd, uid, gid):
        descriptors.append(fd)
        raise failure

    monkeypatch.setattr(
        "romper.record.grp.getgrnam", lambda name: SimpleNamespace(gr_gid=os.getegid())
    )
    monkeypatch.setattr("romper.record.os.fchown", fchown)

    with pytest.raises(PermissionError) as raised:
        capture(record.id)

    assert raised.value is failure
    assert recorder.get(record.id).state == "failed"
    assert len(descriptors) == 1
    with pytest.raises(OSError) as closed:
        os.fstat(descriptors[0])
    assert closed.value.errno == errno.EBADF


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_stop_right_after_ffmpeg_starts_leaves_no_ffmpeg_and_a_settled_record(
    running_recording, monkeypatch, tmp_path
):
    """systemd stops a recorder with a signal, and a person can stop a
    recording the moment it starts. A stop that lands right after ffmpeg
    started must still reach ffmpeg, which runs in a session of its own, and
    settle the record. A recorder killed by that signal instead leaves ffmpeg
    writing the file until its duration limit, and the record running."""
    recorder, record = running_recording
    monkeypatch.setattr(
        "romper.record.desktop.current_env", lambda **kwargs: {"DISPLAY": ":78"}
    )
    monkeypatch.setattr("romper.record.desktop.as_desktop_user", lambda argv, env: argv)
    monkeypatch.setattr(
        "romper.record.grp.getgrnam", lambda name: SimpleNamespace(gr_gid=os.getegid())
    )
    monkeypatch.setattr("romper.record.os.fchown", lambda *args: None)
    monkeypatch.setattr(
        "romper.record.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, b"320 240\n"),
    )
    start = subprocess.Popen
    encoder = tmp_path / "encoder.pid"

    def ffmpeg_then_stop(argv, **kwargs):
        # A stand-in for ffmpeg, started the way the recorder starts ffmpeg,
        # and the stop arriving the moment it runs.
        process = start(["sleep", "60"], **kwargs)
        encoder.write_text(str(process.pid))
        os.kill(os.getpid(), signal.SIGTERM)
        return process

    monkeypatch.setattr("romper.record.subprocess.Popen", ffmpeg_then_stop)
    child = os.fork()
    if child == 0:
        try:
            # What a recorder process starts with: the default action.
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            capture(record.id)
            os._exit(0)
        finally:
            os._exit(1)
    _, status = os.waitpid(child, 0)
    pid = int(encoder.read_text())
    try:
        # The recorder ends itself, its ffmpeg is gone, and nothing was
        # recorded, so the record is failed.
        assert (
            os.waitstatus_to_exitcode(status),
            _running(pid),
            recorder.get(record.id).state,
        ) == (0, False, "failed")
    finally:
        if _running(pid):
            os.kill(pid, signal.SIGKILL)


class _Unreapable:
    """ffmpeg as a process that never ends: it is running whenever it is
    asked, and a wait for it answers only a wait with a bound, the way
    `subprocess.Popen.wait` does."""

    pid = 424_242

    def poll(self) -> None:
        return None

    def wait(self, timeout=None):
        assert timeout is not None, "the recorder waited for ffmpeg with no bound"
        raise subprocess.TimeoutExpired("ffmpeg", timeout)


def test_a_recorder_whose_ffmpeg_cannot_be_reaped_settles_and_ends(
    running_recording, monkeypatch, capsys
):
    """A kill its encoder does not answer must not hold the recorder open.

    SIGKILL cannot be caught, and a process stuck in the kernel is still a
    process nothing can reap. A wait with no bound there keeps the recorder
    running for as long as that lasts, with its record left at `running` and
    its unit active, and nothing above it to end either. So the wait after
    the kill has a bound, the recorder says what it left behind, and the
    record is settled whether or not the encoder has gone.
    """
    recorder, record = running_recording
    monkeypatch.setattr(
        "romper.record.desktop.current_env", lambda **kwargs: {"DISPLAY": ":78"}
    )
    monkeypatch.setattr("romper.record.desktop.as_desktop_user", lambda argv, env: argv)
    monkeypatch.setattr(
        "romper.record.grp.getgrnam", lambda name: SimpleNamespace(gr_gid=os.getegid())
    )
    monkeypatch.setattr("romper.record.os.fchown", lambda *args: None)
    monkeypatch.setattr(
        "romper.record.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, b"320 240\n"),
    )
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "romper.record.os.killpg",
        lambda pid, number: signals.append((pid, number)),
    )
    monkeypatch.setattr(
        "romper.record.subprocess.Popen", lambda argv, **kwargs: _Unreapable()
    )

    # The duration wait is the first one that cannot be answered, so the
    # recorder kills the group and then waits for what it killed.
    with pytest.raises(subprocess.TimeoutExpired):
        capture(record.id)

    assert signals == [(_Unreapable.pid, signal.SIGKILL)]
    assert recorder.get(record.id).state == "failed"
    assert str(_Unreapable.pid) in capsys.readouterr().err


def test_a_stop_whose_ffmpeg_has_already_gone_settles_the_recording(
    running_recording, monkeypatch
):
    """ffmpeg can finish in the moment between its start and the stop the
    recorder has to pass on to it: it hits its own duration or size limit, and
    the recorder's handler reaps it while reading whether it is still running.
    The process group is then gone, and the stop cannot be delivered to it. A
    recorder that treats that as a failure skips its wait and its state check
    and saves a recording that finished as failed."""
    recorder, record = running_recording
    monkeypatch.setattr(
        "romper.record.desktop.current_env", lambda **kwargs: {"DISPLAY": ":78"}
    )
    monkeypatch.setattr("romper.record.desktop.as_desktop_user", lambda argv, env: argv)
    monkeypatch.setattr(
        "romper.record.grp.getgrnam", lambda name: SimpleNamespace(gr_gid=os.getegid())
    )
    monkeypatch.setattr("romper.record.os.fchown", lambda *args: None)
    monkeypatch.setattr(
        "romper.record.subprocess.run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, b"320 240\n"),
    )
    # What ffmpeg left behind is a playable file, so the only thing that can
    # fail this recording is the stop the recorder could not deliver.
    monkeypatch.setattr("romper.record.valid_video", lambda path: True)
    start = subprocess.Popen

    def ffmpeg_then_stop(argv, **kwargs):
        # ffmpeg as the recorder starts it, finishing at once, with the stop
        # arriving while it starts, as the test above has it.
        process = start(["true"], **kwargs)
        os.kill(os.getpid(), signal.SIGTERM)
        return process

    monkeypatch.setattr("romper.record.subprocess.Popen", ffmpeg_then_stop)
    # The group the stop is passed to has gone, which is what the kernel says
    # about a process group whose last member has been reaped.
    gone = []
    real_killpg = os.killpg

    def killpg(pid: int, number: int) -> None:
        if not gone:
            gone.append((pid, number))
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
        real_killpg(pid, number)

    monkeypatch.setattr("romper.record.os.killpg", killpg)

    capture(record.id)

    assert [number for _, number in gone] == [signal.SIGINT]
    assert recorder.get(record.id).state == "complete"

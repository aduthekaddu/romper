import errno
import os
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
    return recorder, record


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

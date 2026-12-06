import json
import os
import subprocess
import time
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from romper import record


@pytest.fixture
def root_recording_os(monkeypatch):
    class RootOS:
        def __getattr__(self, name):
            return getattr(os, name)

        def geteuid(self):
            return 0

        def fstat(self, fd):
            return SimpleNamespace(st_mode=os.fstat(fd).st_mode, st_uid=0)

        def chown(self, *args):
            pass

    monkeypatch.setattr(record, "os", RootOS())
    monkeypatch.setattr(
        record.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=os.getgid())
    )


@pytest.mark.parametrize("unit_state", ["inactive", "failed", "active"])
def test_recording_start_reconciles_disk_reservations(
    tmp_path, monkeypatch, root_recording_os, unit_state
):
    monkeypatch.setattr(record.DisplayManager, "status", lambda *args: None)
    monkeypatch.setattr(record.desktop, "current_env", lambda **kwargs: {})

    def run(argv, **kwargs):
        output = unit_state + "\n" if argv[0] == "systemctl" else ""
        return subprocess.CompletedProcess(argv, 0, output)

    recorder = record.Recorder(
        directory=tmp_path,
        policy=record.RecordingPolicy(max_bytes=4 * 1024**2),
        runner=run,
    )
    interrupted = [letter * 32 for letter in "abcd"]
    for ident in interrupted:
        recorder.save(
            record.Recording(ident, ":78", "running", time.time(), 10, 1024**2)
        )

    if unit_state == "active":
        with pytest.raises(ValueError, match="disk budget is exhausted"):
            recorder.start(":78", duration=10)
        assert all(recorder.get(ident).state == "running" for ident in interrupted)
    else:
        started = recorder.start(":78", duration=10)
        assert started.state == "running"
        assert started.limit_bytes == 1024**2
        assert all(recorder.get(ident).state == "failed" for ident in interrupted)


@pytest.mark.parametrize("unit_state", ["inactive", "failed"])
def test_recording_list_preserves_completion_during_unit_check(
    tmp_path, monkeypatch, root_recording_os, unit_state
):
    ident = "e" * 32
    complete = record.Recording(ident, ":78", "complete", time.time(), 10, 1024**2)

    def run(argv, **kwargs):
        assert argv == [
            "systemctl",
            "show",
            "--property=ActiveState",
            "--value",
            f"romper-record-{ident}.service",
        ]
        recorder.save(complete)
        return subprocess.CompletedProcess(argv, 0, unit_state + "\n")

    recorder = record.Recorder(directory=tmp_path, runner=run)
    recorder.save(
        record.Recording(ident, ":78", "running", complete.started, 10, 1024**2)
    )
    video = tmp_path / f"{ident}.mp4"
    video.write_bytes(b"recorded video")
    video.chmod(0o640)

    assert recorder.list() == [complete]
    monkeypatch.setattr(record, "os", os)
    assert recorder.get(ident) == complete
    assert recorder.video(ident).read_bytes() == b"recorded video"


@pytest.mark.parametrize("corruption", ["json", "schema", "symlink"])
def test_recording_start_preserves_bad_entries_and_counts_their_video_bytes(
    tmp_path, monkeypatch, root_recording_os, corruption
):
    monkeypatch.setattr(record.DisplayManager, "status", lambda *args: None)
    monkeypatch.setattr(record.desktop, "current_env", lambda **kwargs: {})
    recorder = record.Recorder(
        directory=tmp_path,
        policy=record.RecordingPolicy(max_bytes=4 * 1024**2),
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "active\n"),
    )
    ident = "a" * 32
    metadata = tmp_path / f"{ident}.json"
    video = metadata.with_suffix(".mp4")
    item = record.Recording(ident, ":78", "complete", 0, 10)
    if corruption == "symlink":
        recorder.save(item)
        target = tmp_path / "unattached.mp4"
        video.symlink_to(target)
    else:
        payload = (
            "{"
            if corruption == "json"
            else json.dumps({**asdict(item), "started": "yesterday"})
        )
        metadata.write_text(payload)
        metadata.chmod(0o640)
        target = video
    original = metadata.read_bytes()
    target.write_bytes(b"x" * (3 * 1024**2))

    started = recorder.start(":78", duration=10)

    assert started.state == "running"
    assert started.limit_bytes == 1024**2
    assert video.is_symlink() == (corruption == "symlink")
    assert metadata.read_bytes() == original
    assert target.stat().st_size == 3 * 1024**2

    target.write_bytes(b"x" * (4 * 1024**2))
    with pytest.raises(ValueError, match="disk budget is exhausted"):
        recorder.start(":78", duration=10)


@pytest.mark.parametrize("stop_code", [0, 1])
def test_recording_stop_persists_failure_for_interrupted_capture(
    tmp_path, root_recording_os, stop_code
):
    ident = "a" * 32

    def run(argv, **kwargs):
        if argv[:2] == ["systemctl", "stop"]:
            return subprocess.CompletedProcess(argv, stop_code)
        assert argv[:2] == ["systemctl", "show"]
        return subprocess.CompletedProcess(argv, 0, "inactive\n")

    recorder = record.Recorder(directory=tmp_path, runner=run)
    recorder.save(record.Recording(ident, ":78", "running", time.time(), 10))

    assert recorder.stop(ident).state == "failed"
    assert recorder.get(ident).state == "failed"


def test_recording_stop_preserves_capture_completion(tmp_path, root_recording_os):
    ident = "a" * 32
    complete = record.Recording(ident, ":78", "complete", time.time(), 10)

    def run(argv, **kwargs):
        recorder.save(complete)
        return subprocess.CompletedProcess(argv, 0)

    recorder = record.Recorder(directory=tmp_path, runner=run)
    recorder.save(record.Recording(ident, ":78", "running", complete.started, 10))

    assert recorder.stop(ident) == complete
    assert recorder.get(ident) == complete

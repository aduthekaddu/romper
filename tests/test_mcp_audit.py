import json

import pytest

from romper.mcp import audit


@pytest.fixture
def bounded_audit(tmp_path, monkeypatch):
    limit = 512
    monkeypatch.setattr(audit, "MAX_BYTES", limit, raising=False)
    return audit.Audit(tmp_path / "audit.jsonl"), limit


def test_audit_retains_bounded_complete_private_records(bounded_audit):
    recorder, limit = bounded_audit
    for index in range(20):
        recorder.record(f"client-{index}", "type", {"text": "synthetic-private-text"})

    files = list(recorder.path.parent.glob("audit.jsonl*"))
    assert sum(path.stat().st_size for path in files) <= 2 * limit
    assert recorder.path.with_name("audit.jsonl.1").exists()
    for path in files:
        assert path.stat().st_size <= limit
        assert path.stat().st_mode & 0o777 == 0o600
        assert "synthetic-private-text" not in path.read_text()
        assert all(json.loads(line) for line in path.read_text().splitlines())
    newest = json.loads(recorder.path.read_text().splitlines()[-1])
    assert newest["token"] == "client-19"
    assert newest["arguments"]["text"]["length"] == len("synthetic-private-text")


def test_audit_refuses_a_record_larger_than_its_storage_bound(bounded_audit):
    recorder, limit = bounded_audit
    recorder.record("client", "screenshot", {})
    before = recorder.path.read_bytes()

    with pytest.raises(OSError):
        recorder.record("client", "unsupported-" + "x" * limit, {})

    assert recorder.path.read_bytes() == before


def test_audit_bounds_a_legacy_oversized_file_on_next_record(bounded_audit):
    recorder, limit = bounded_audit
    legacy = b"".join(
        (json.dumps({"legacy": True, "index": index}) + "\n").encode()
        for index in range(100)
    )
    assert len(legacy) > 2 * limit
    recorder.path.write_bytes(legacy)
    recorder.path.chmod(0o600)

    recorder.record("new-client", "screenshot", {})

    files = list(recorder.path.parent.glob("audit.jsonl*"))
    assert sum(path.stat().st_size for path in files) <= 2 * limit
    for path in files:
        assert path.stat().st_size <= limit
        assert all(json.loads(line) for line in path.read_text().splitlines())
    assert (
        json.loads(recorder.path.read_text().splitlines()[-1])["token"] == "new-client"
    )


def test_audit_bounds_an_oversized_previous_segment(bounded_audit):
    recorder, limit = bounded_audit
    recorder.record("first-client", "screenshot", {})
    previous = recorder.path.with_name("audit.jsonl.1")
    previous.write_bytes(b'{"legacy":true}\n' * limit)
    previous.chmod(0o600)

    recorder.record("next-client", "screenshot", {})

    assert previous.stat().st_size <= limit
    assert all(json.loads(line) for line in previous.read_text().splitlines())
    assert (
        json.loads(recorder.path.read_text().splitlines()[-1])["token"] == "next-client"
    )


@pytest.mark.parametrize("unsafe", ["public", "symlink"])
def test_audit_refuses_unsafe_previous_segment_without_changing_it(
    bounded_audit, unsafe
):
    recorder, _ = bounded_audit
    recorder.record("first-client", "screenshot", {})
    before = recorder.path.read_bytes()
    previous = recorder.path.with_name("audit.jsonl.1")
    if unsafe == "symlink":
        target = recorder.path.parent / "foreign"
        target.write_text("leave this file untouched")
        target.chmod(0o600)
        previous.symlink_to(target)
    else:
        previous.write_text("leave this file untouched")
        previous.chmod(0o644)

    with pytest.raises(OSError):
        recorder.record("next-client", "screenshot", {})

    assert previous.read_text() == "leave this file untouched"
    assert recorder.path.read_bytes() == before


def test_audit_keeps_active_history_when_retaining_it_cannot_sync(
    bounded_audit, monkeypatch
):
    recorder, _ = bounded_audit
    recorder.record("first-client", "type", {"text": "synthetic"})
    recorder.record("second-client", "type", {"text": "synthetic"})
    before = recorder.path.read_bytes()

    def fail_sync(fd):
        raise OSError("synthetic retained segment sync failure")

    monkeypatch.setattr(audit.os, "fsync", fail_sync)
    with pytest.raises(OSError):
        recorder.record("next-client", "type", {"text": "synthetic"})

    assert recorder.path.read_bytes() == before

import hashlib
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from romper.usage.parsers import common
from romper.usage.parsers.common import read_database


def wal_database(directory):
    directory.mkdir()
    database = directory / "vendor.db"
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os,sqlite3,sys; "
                "connection=sqlite3.connect(sys.argv[1]); "
                "connection.execute('PRAGMA journal_mode=WAL'); "
                "connection.execute('CREATE TABLE data(value INTEGER)'); "
                "connection.execute('INSERT INTO data VALUES(7)'); "
                "connection.commit(); os._exit(0)"
            ),
            str(database),
        ],
        check=True,
    )
    Path(str(database) + "-shm").unlink()
    return database


def contents(directory):
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.iterdir()
    }


def test_committed_wal_read_leaves_source_files_untouched(tmp_path):
    database = wal_database(tmp_path / "vendor")
    before = contents(database.parent)
    with read_database(database) as connection:
        assert connection.execute("SELECT value FROM data").fetchone()[0] == 7
        assert contents(database.parent) == before
        snapshot = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        assert snapshot != database
        assert stat.S_IMODE(snapshot.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    assert not snapshot.parent.exists()
    assert contents(database.parent) == before


def test_committed_wal_is_readable_from_read_only_vendor_directory(tmp_path):
    database = wal_database(tmp_path / "vendor")
    before = contents(database.parent)
    for path in database.parent.iterdir():
        path.chmod(0o400)
    database.parent.chmod(0o500)
    try:
        with read_database(database) as connection:
            assert connection.execute("SELECT value FROM data").fetchone()[0] == 7
        assert contents(database.parent) == before
    finally:
        database.parent.chmod(0o700)
        for path in database.parent.iterdir():
            path.chmod(0o600)


def test_snapshot_is_removed_when_the_query_fails(tmp_path):
    database = wal_database(tmp_path / "vendor")
    with pytest.raises(sqlite3.Error), read_database(database) as connection:
        snapshot = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        connection.execute("SELECT value FROM missing_table")
    assert not snapshot.parent.exists()


def test_changed_source_is_retried_before_exposing_a_snapshot(tmp_path, monkeypatch):
    database = wal_database(tmp_path / "vendor")
    writer = sqlite3.connect(database)
    copy = shutil.copyfileobj
    changed = False

    def copy_with_writer(source, target, *args, **kwargs):
        nonlocal changed
        copy(source, target, *args, **kwargs)
        if not changed:
            writer.execute("INSERT INTO data VALUES(11)")
            writer.commit()
            changed = True

    monkeypatch.setattr(common.shutil, "copyfileobj", copy_with_writer)
    try:
        with read_database(database) as connection:
            assert [row[0] for row in connection.execute("SELECT value FROM data")] == [
                7,
                11,
            ]
        assert changed
    finally:
        writer.close()


def test_continuously_changing_source_is_refused(tmp_path, monkeypatch):
    database = wal_database(tmp_path / "vendor")
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    monkeypatch.setattr(common.tempfile, "tempdir", str(snapshots))
    writer = sqlite3.connect(database)
    copy = shutil.copyfileobj

    def copy_with_writer(source, target, *args, **kwargs):
        copy(source, target, *args, **kwargs)
        writer.execute("INSERT INTO data VALUES(11)")
        writer.commit()

    monkeypatch.setattr(common.shutil, "copyfileobj", copy_with_writer)
    try:
        with (
            pytest.raises(sqlite3.OperationalError, match="snapshot"),
            read_database(database),
        ):
            pytest.fail("a changing source must not expose an exact snapshot")
        assert list(snapshots.iterdir()) == []
    finally:
        writer.close()


def test_active_rollback_journal_is_refused_until_writer_finishes(tmp_path):
    database = tmp_path / "vendor.db"
    with sqlite3.connect(database) as writer:
        writer.execute("CREATE TABLE data(value INTEGER)")
        writer.execute("INSERT INTO data VALUES(7)")
        writer.commit()
        writer.execute("UPDATE data SET value=11")
        assert Path(str(database) + "-journal").stat().st_size > 0
        before = contents(tmp_path)
        with (
            pytest.raises(sqlite3.OperationalError, match="snapshot"),
            read_database(database),
        ):
            pytest.fail("an active rollback journal must not expose uncommitted data")
        assert contents(tmp_path) == before
        writer.rollback()
    with read_database(database) as connection:
        assert connection.execute("SELECT value FROM data").fetchone()[0] == 7

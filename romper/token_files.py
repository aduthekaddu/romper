"""File rules the two bearer token stores share.

The MCP store and the run token store each keep their own directory, their
own record format and their own reader, so a token of one never authenticates
to the other. What they share is how a record is named, hashed, locked,
created and opened.
"""

import fcntl
import hashlib
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def digest(bearer: str) -> str:
    return hashlib.sha256(bearer.encode()).hexdigest()


def _check_private_lock(fd: int, dir_fd: int) -> None:
    info = os.fstat(fd)
    entry = os.lstat(".lock", dir_fd=dir_fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or not stat.S_ISREG(entry.st_mode)
        or (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino)
    ):
        raise OSError("token lock must be a private single-link regular file")


@contextmanager
def locked(
    directory: Path | None = None, *, dir_fd: int | None = None
) -> Iterator[None]:
    """Hold the exclusive lock on .lock inside directory or dir_fd.

    With a path, create the directory private to its owner first. With dir_fd,
    the caller already validated that directory and .lock is opened relative to
    it and checked as a private single-link regular file before and after
    acquiring the lock.
    """
    if (directory is None) == (dir_fd is None):
        raise ValueError("pass either directory or dir_fd")
    if dir_fd is None:
        assert directory is not None
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ValueError("token directory must not be a symbolic link")
        directory.chmod(0o700)
        fd = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    else:
        fd = os.open(
            ".lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            _check_private_lock(fd, dir_fd)
        except BaseException:
            os.close(fd)
            raise
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if dir_fd is not None:
            _check_private_lock(fd, dir_fd)
        yield
    finally:
        os.close(fd)


def create(path: Path | str, text: str, *, dir_fd: int | None = None) -> None:
    """Write a new 0600 file. A taken name raises FileExistsError, and a write
    that fails leaves no file behind."""
    fd = os.open(
        path,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(path, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        raise


def read_private(
    path: Path | str, limit: int, *, dir_fd: int | None = None
) -> tuple[os.stat_result, bytes] | None:
    """The first limit bytes of a regular file this user owns with mode 0600,
    opened without following a symbolic link, or None."""
    try:
        fd = os.open(
            path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                return None
            return info, handle.read(limit)
    except OSError:
        return None

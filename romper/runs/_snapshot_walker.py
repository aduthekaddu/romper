"""Walk one worker checkout and stream it, for a trusted snapshot.

This script stands alone: the standard library only, and no `romper` import, so
it runs under `/usr/bin/python3` inside the sandbox, where only `/usr` is
mounted. It takes the checkout as `--root PATH`, the device and inode that path
must still name as `--expect-dev` and `--expect-ino`, and its limits in argv,
and writes the checkout to stdout as a stream of frames:

    {"mode":"100644","path":"a/b.txt","size":12}\\n   then exactly 12 bytes
    ...
    {"end":"complete","files":3}\\n

Every path comes once, each directory's entries in sorted order. It opens every
directory and file with `O_NOFOLLOW` under that root and refuses a symbolic
link, a special file, a hard-linked file, a directory loop, an entry owned by
another user, a `.git` below the root, and a path component that is empty, a
dot name, or holds a control character. The checkout's own top `.git` is
skipped.

A refusal between two entries writes `{"end":"refused","reason":"<why>"}` and
exits 1. A refusal while one file's bytes are already going out writes no
frame, so the reader meets the end of the stream instead of the end frame.
Either way the reader fails the snapshot closed: it trusts the end frame and
the exit status, never the frame text.

The limits stop the walk early only to save work. The reader checks every frame
against its own copy of the same limits.
"""

import argparse
import json
import os
import stat
import sys

READ_CHUNK_BYTES = 1024 * 1024
MODE_FILE = "100644"
MODE_EXECUTABLE = "100755"


class Refused(Exception):
    """A checkout this walker will not stream, and why."""


class Interrupted(Exception):
    """A refusal after an entry's header went out, so no frame can follow."""


def _emit(frame: dict[str, object]) -> None:
    line = json.dumps(frame, sort_keys=True, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8"))
    sys.stdout.buffer.flush()


def _check_name(name: str) -> None:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise Refused("non_utf8_path") from None
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
    ):
        raise Refused("unsafe_path_component")
    if name.lower() == ".git":
        raise Refused("dot_git_path")


def _stream_file(
    dir_fd: int, name: str, path: str, info: os.stat_result, max_file_bytes: int
) -> None:
    """Emit one file's header, then exactly the bytes its header names."""
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        opened = os.fstat(file_fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_uid != os.geteuid()
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            or opened.st_size > max_file_bytes
        ):
            raise Refused("unsafe_file")
        size = opened.st_size
        _emit(
            {
                "mode": MODE_EXECUTABLE if opened.st_mode & 0o111 else MODE_FILE,
                "path": path,
                "size": size,
            }
        )
        left = size
        try:
            while left > 0:
                chunk = os.read(file_fd, min(READ_CHUNK_BYTES, left))
                if not chunk:
                    # The file shrank under the walker, so the stream its
                    # header promised cannot be completed.
                    raise Interrupted("file_shrank")
                sys.stdout.buffer.write(chunk)
                left -= len(chunk)
            sys.stdout.buffer.flush()
        except OSError:
            raise Interrupted("read_failed") from None
    finally:
        os.close(file_fd)


def _walk(
    dir_fd: int,
    prefix: tuple[str, ...],
    visited: set[tuple[int, int]],
    counter: list[int],
    limits: argparse.Namespace,
) -> None:
    if len(prefix) > limits.max_depth:
        raise Refused("max_depth")
    for name in sorted(os.listdir(dir_fd)):
        if not prefix and name == ".git":
            continue
        _check_name(name)
        path = "/".join((*prefix, name))
        info = os.lstat(name, dir_fd=dir_fd)
        if info.st_uid != os.geteuid():
            raise Refused("unowned_entry")
        if stat.S_ISLNK(info.st_mode):
            raise Refused("symbolic_link")
        if stat.S_ISDIR(info.st_mode):
            key = (info.st_dev, info.st_ino)
            if key in visited:
                raise Refused("directory_loop")
            child_fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
            try:
                opened = os.fstat(child_fd)
                if (
                    not stat.S_ISDIR(opened.st_mode)
                    or opened.st_uid != os.geteuid()
                    or (opened.st_dev, opened.st_ino) != key
                ):
                    raise Refused("directory_changed")
                visited.add(key)
                _walk(child_fd, (*prefix, name), visited, counter, limits)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                raise Refused("hard_linked_file")
            if info.st_size > limits.max_file_bytes:
                raise Refused("max_file_bytes")
            counter[0] += 1
            if counter[0] > limits.max_files:
                raise Refused("max_files")
            _stream_file(dir_fd, name, path, info, limits.max_file_bytes)
        else:
            raise Refused("special_file")


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="stream one worker checkout for a trusted snapshot"
    )
    parser.add_argument("--root", required=True, help="the checkout to walk")
    parser.add_argument("--max-files", type=_positive, required=True)
    parser.add_argument("--max-file-bytes", type=_positive, required=True)
    parser.add_argument("--max-depth", type=_positive, required=True)
    # Which directory --root must still name: the one the parent checked.
    parser.add_argument("--expect-dev", type=int)
    parser.add_argument("--expect-ino", type=int)
    limits = parser.parse_args(argv)

    counter = [0]
    try:
        root_fd = os.open(limits.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(root_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise Refused("unsafe_root")
            if (limits.expect_dev is not None and info.st_dev != limits.expect_dev) or (
                limits.expect_ino is not None and info.st_ino != limits.expect_ino
            ):
                # The parent checked a directory through a descriptor and this
                # path names another one, so the walk would read a checkout
                # nobody checked.
                raise Refused("root_changed")
            _walk(root_fd, (), {(info.st_dev, info.st_ino)}, counter, limits)
        finally:
            os.close(root_fd)
    except Interrupted:
        return 1
    except Refused as refusal:
        _emit({"end": "refused", "reason": str(refusal)})
        return 1
    except OSError as error:
        _emit({"end": "refused", "reason": f"os_error_{error.errno}"})
        return 1
    _emit({"end": "complete", "files": counter[0]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

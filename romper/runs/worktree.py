"""Local Git workspace isolation and trusted snapshot capture."""

import json
import os
import re
import selectors
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from romper.runs import (
    RunError,
    open_private_subdir,
    valid_base_ref,
    valid_git_ref_name,
    valid_sha40,
)
from romper.runs.layout import HOME, SNAPSHOTS, WORKTREE, RunsLayout
from romper.runs.store import ACTIVE_RUN_STATES

GIT_TIMEOUT_SECONDS = 15.0
MAX_DIFF_PATCH_BYTES = 8 * 1024 * 1024
DIFF_FILE_STATUSES = {"A": "added", "M": "modified", "D": "deleted"}
MAX_SNAPSHOT_FILES = 10_000
MAX_SNAPSHOT_FILE_BYTES = 64 * 1024 * 1024
MAX_WALK_DEPTH = 64
# The walker that reads a worker checkout, and the stream it writes.
_WALKER_SCRIPT = Path(__file__).resolve().with_name("_snapshot_walker.py")
MAX_WALKER_FRAME_BYTES = 64 * 1024
WALKER_CHUNK_BYTES = 1024 * 1024
WALKER_COMPLETE = "complete"
WALKER_EXIT_TIMEOUT_SECONDS = 5.0
MAX_GIT_OBJECT_ID_BYTES = 64
MAX_GIT_CONFIG_BYTES = 64 * 1024
MAX_GIT_REF_BYTES = 4096
MAX_PACKED_REFS_BYTES = 4 * 1024 * 1024
MAX_GIT_META_DEPTH = 32
MAX_GIT_META_ENTRIES = 50_000
SAFE_TREE_MODES = frozenset({"100644", "100755"})
SNAPSHOT_AUTHOR_NAME = "Romper Snapshot"
SNAPSHOT_AUTHOR_EMAIL = "you@example.com"
SNAPSHOT_REF_BASE = "refs/romper/base"
SNAPSHOT_REF_FIRST = "refs/romper/snapshots/1"
SNAPSHOT_REF_LATEST = "refs/romper/latest"
SNAPSHOT_PUBLISHED_REFS = (SNAPSHOT_REF_FIRST, SNAPSHOT_REF_LATEST)

HEX2_RE = re.compile(r"[0-9a-f]{2}")
HEX38_RE = re.compile(r"[0-9a-f]{38}")
PACK_FILE_RE = re.compile(
    r"(?:pack-[0-9a-f]{40}\.(?:pack|idx|rev|bitmap|mtimes|keep)"
    r"|multi-pack-index(?:-[0-9a-f]{40}\.(?:bitmap|rev))?)"
)
COMMIT_GRAPH_FILE_RE = re.compile(r"(?:commit-graph-chain|graph-[0-9a-f]{40}\.graph)")
GIT_INFO_FILES = frozenset({"exclude", "attributes", "refs"})
REQUIRED_TOP_FILES = frozenset({"HEAD", "config"})
REQUIRED_TOP_DIRS = frozenset({"objects", "refs"})
OPTIONAL_TOP_DIRS = frozenset({"info", "hooks", "logs", "branches"})
NON_BARE_TOP_FILES = frozenset(
    {
        "description",
        "index",
        "packed-refs",
        "COMMIT_EDITMSG",
        "ORIG_HEAD",
        "FETCH_HEAD",
        "MERGE_HEAD",
        "MERGE_MSG",
        "MERGE_MODE",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "AUTO_MERGE",
    }
)
BARE_TOP_FILES = frozenset({"description", "packed-refs", "FETCH_HEAD"})
ALLOWED_NO_SUBSECTION_CONFIG_SECTIONS = frozenset(
    {"core", "user", "init", "commit", "tag", "gc"}
)
ALLOWED_CORE_BOOL_KEYS = frozenset(
    {
        "filemode",
        "ignorecase",
        "precomposeunicode",
        "symlinks",
        "quotepath",
        "protecthfs",
        "protectntfs",
        "trustctime",
        "preloadindex",
        "fscache",
        "untrackedcache",
        "commitgraph",
        "multipackindex",
        "longpaths",
    }
)


class SnapshotUnsafeError(RunError):
    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        super().__init__("snapshot_unsafe", message, run_id=run_id)


class DiffTooLargeError(RunError):
    def __init__(self, files: list[dict[str, str]], *, run_id: str, state: str) -> None:
        super().__init__(
            "diff_too_large",
            f"run patch is larger than {MAX_DIFF_PATCH_BYTES // 1024 // 1024} MiB",
            run_id=run_id,
            state=state,
        )
        self.files = files


@dataclass(frozen=True)
class SnapshotResult:
    revision_sha: str
    tree_sha: str


def _git_env(
    ceiling: Path,
    *,
    allow_file_protocol: bool = False,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GIT_SSH_COMMAND": "false",
        "GIT_CEILING_DIRECTORIES": str(ceiling),
        "GIT_ALLOW_PROTOCOL": "file" if allow_file_protocol else "",
    }
    if extra:
        env.update(extra)
    return env


def _git_cmd(*args: str, allow_file_protocol: bool = False) -> list[str]:
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.excludesFile=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.symlinks=false",
        "-c",
        "core.alternateRefsCommand=",
        "-c",
        "core.sshCommand=false",
        "-c",
        "core.gitProxy=",
        "-c",
        "core.pager=cat",
        "-c",
        "core.editor=false",
        "-c",
        "core.askPass=",
        "-c",
        "credential.helper=",
        "-c",
        "diff.external=",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "tag.gpgsign=false",
        "-c",
        "gc.auto=0",
        "-c",
        "fetch.fsckObjects=true",
        "-c",
        "transfer.fsckObjects=true",
        "-c",
        "submodule.recurse=false",
        "-c",
        "protocol.allow=never",
    ]
    if allow_file_protocol:
        cmd.extend(["-c", "protocol.file.allow=always"])
    cmd.extend(args)
    return cmd


def _run_git_bytes(
    *args: str,
    cwd: Path,
    ceiling: Path,
    allow_file_protocol: bool = False,
    extra_env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    stdin_fd: int | None = None,
    error_code: str = "git_failed",
    error_message: str = "local git operation failed",
) -> bytes:
    cmd = _git_cmd(*args, allow_file_protocol=allow_file_protocol)
    env = _git_env(
        ceiling,
        allow_file_protocol=allow_file_protocol,
        extra=extra_env,
    )
    try:
        if stdin_fd is not None:
            completed = subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                stdin=stdin_fd,
                capture_output=True,
                check=True,
                timeout=GIT_TIMEOUT_SECONDS,
            )
        elif input_bytes is not None:
            completed = subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                input=input_bytes,
                capture_output=True,
                check=True,
                timeout=GIT_TIMEOUT_SECONDS,
            )
        else:
            completed = subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=GIT_TIMEOUT_SECONDS,
            )
    except (OSError, subprocess.SubprocessError):
        raise RunError(error_code, error_message) from None
    return completed.stdout


def _run_git_text(
    *args: str,
    cwd: Path,
    ceiling: Path,
    allow_file_protocol: bool = False,
    extra_env: dict[str, str] | None = None,
    error_code: str = "git_failed",
    error_message: str = "local git operation failed",
) -> str:
    raw = _run_git_bytes(
        *args,
        cwd=cwd,
        ceiling=ceiling,
        allow_file_protocol=allow_file_protocol,
        extra_env=extra_env,
        error_code=error_code,
        error_message=error_message,
    )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RunError(error_code, error_message) from None


def _run_git_bytes_limited(
    *args: str, cwd: Path, ceiling: Path, limit: int
) -> bytes | None:
    """Return git's output, or None once it passes limit bytes."""
    deadline = time.monotonic() + GIT_TIMEOUT_SECONDS
    try:
        proc = subprocess.Popen(
            _git_cmd(*args),
            cwd=cwd,
            env=_git_env(ceiling),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise RunError("git_failed", "local git operation failed") from None
    try:
        output = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while len(output) <= limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(timeout=remaining):
                    raise RunError("git_failed", "local git operation failed")
                chunk = os.read(proc.stdout.fileno(), limit + 1 - len(output))
                if not chunk:
                    break
                output += chunk
        if len(output) > limit:
            return None
        if proc.wait(timeout=max(deadline - time.monotonic(), 0)) != 0:
            raise RunError("git_failed", "local git operation failed")
        return bytes(output)
    except (OSError, subprocess.TimeoutExpired):
        raise RunError("git_failed", "local git operation failed") from None
    finally:
        # Only this thread waits on proc, so kill() skips a reaped child.
        proc.kill()
        proc.wait()
        proc.stdout.close()


def _open_dir_chain(start_fd: int, parts: tuple[str, ...]) -> int:
    euid = os.geteuid()
    current_fd = os.dup(start_fd)
    try:
        for part in parts:
            if part in ("", ".", "..") or "/" in part or "\x00" in part:
                raise OSError("unsafe path component")
            next_fd = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=current_fd,
            )
            try:
                info = os.fstat(next_fd)
                entry = os.lstat(part, dir_fd=current_fd)
                if (
                    not stat.S_ISDIR(entry.st_mode)
                    or not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != euid
                    or (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino)
                ):
                    raise OSError("directory must be owned by this user")
                _refuse_shared_write(info)
            except BaseException:
                os.close(next_fd)
                raise
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def _verify_run_dir_under_root(
    ceiling_fd: int,
    ceiling: Path,
    run_dir_fd: int,
    run_dir: Path,
) -> None:
    if not run_dir.is_absolute() or ".." in run_dir.parts:
        raise RunError(
            "invalid_local_root", "run directory path is outside the local root"
        )
    if not run_dir.is_relative_to(ceiling):
        raise RunError(
            "invalid_local_root", "run directory path is outside the local root"
        )
    rel_parts = run_dir.relative_to(ceiling).parts
    if not rel_parts:
        raise RunError(
            "invalid_local_root", "run directory path is outside the local root"
        )
    try:
        expected = os.fstat(run_dir_fd)
    except OSError:
        raise RunError(
            "invalid_local_root", "run directory descriptor is no longer valid"
        ) from None
    current_fd = os.dup(ceiling_fd)
    try:
        for part in rel_parts:
            next_fd = open_private_subdir(current_fd, part, create=False)
            os.close(current_fd)
            current_fd = next_fd
        actual = os.fstat(current_fd)
    except OSError:
        raise RunError(
            "invalid_local_root",
            "run directory path could not be verified under local root",
        ) from None
    finally:
        os.close(current_fd)
    if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
        raise RunError("invalid_local_root", "run directory path changed since opening")


def _refuse_shared_write(info: os.stat_result) -> None:
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RunError(
            "invalid_repo",
            "approved repository has an entry, or a parent directory in the local "
            "root, that group or others can write; run chmod -R go-w on the "
            "repository and chmod go-w on its parent directories",
        )


def _bump_meta_counter(counter: list[int]) -> None:
    counter[0] += 1
    if counter[0] > MAX_GIT_META_ENTRIES:
        raise RunError(
            "invalid_repo", "approved repository metadata exceeds entry limit"
        )


def _validate_meta_name(name: str) -> None:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise RunError(
            "invalid_repo", "approved repository metadata has non-UTF-8 entry"
        ) from None
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
    ):
        raise RunError(
            "invalid_repo", "approved repository metadata has unsafe entry name"
        )


def _open_verified_meta_dir(
    parent_fd: int,
    name: str,
    visited_dirs: set[tuple[int, int]],
    counter: list[int],
) -> int:
    _validate_meta_name(name)
    _bump_meta_counter(counter)
    euid = os.geteuid()
    try:
        entry = os.lstat(name, dir_fd=parent_fd)
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository metadata directory is inaccessible"
        ) from None
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != euid:
        raise RunError(
            "invalid_repo",
            "approved repository metadata directory has invalid type or ownership",
        )
    dir_key = (entry.st_dev, entry.st_ino)
    if dir_key in visited_dirs:
        raise RunError("invalid_repo", "approved repository metadata contains a loop")
    try:
        dir_fd = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository metadata directory is unsafe"
        ) from None
    try:
        info = os.fstat(dir_fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != euid
            or (info.st_dev, info.st_ino) != dir_key
        ):
            raise RunError(
                "invalid_repo",
                "approved repository metadata directory changed during validation",
            )
        _refuse_shared_write(info)
        visited_dirs.add(dir_key)
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def _open_verified_meta_file(
    parent_fd: int,
    name: str,
    *,
    max_bytes: int | None,
    counter: list[int],
) -> int:
    _validate_meta_name(name)
    _bump_meta_counter(counter)
    euid = os.geteuid()
    try:
        entry = os.lstat(name, dir_fd=parent_fd)
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository metadata file is inaccessible"
        ) from None
    if (
        not stat.S_ISREG(entry.st_mode)
        or entry.st_uid != euid
        or (max_bytes is not None and entry.st_size > max_bytes)
    ):
        raise RunError(
            "invalid_repo",
            "approved repository metadata must contain only owned single-link regular files",
        )
    if entry.st_nlink != 1:
        raise RunError(
            "invalid_repo",
            "approved repository metadata file has more than one hard link; "
            "clone the repository with git clone --no-hardlinks or from a "
            "file:// URL",
        )
    try:
        file_fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=parent_fd,
        )
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository metadata file could not be opened"
        ) from None
    try:
        info = os.fstat(file_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != euid
            or info.st_nlink != 1
            or (info.st_dev, info.st_ino) != (entry.st_dev, entry.st_ino)
            or (max_bytes is not None and info.st_size > max_bytes)
        ):
            raise RunError(
                "invalid_repo",
                "approved repository metadata file changed or failed validation",
            )
        _refuse_shared_write(info)
        return file_fd
    except BaseException:
        os.close(file_fd)
        raise


def _check_verified_meta_file(
    parent_fd: int,
    name: str,
    *,
    counter: list[int],
) -> None:
    file_fd = _open_verified_meta_file(parent_fd, name, max_bytes=None, counter=counter)
    os.close(file_fd)


def _read_verified_meta_file(
    parent_fd: int,
    name: str,
    *,
    max_bytes: int,
    counter: list[int],
) -> bytes:
    file_fd = _open_verified_meta_file(
        parent_fd, name, max_bytes=max_bytes, counter=counter
    )
    try:
        with os.fdopen(file_fd, "rb") as handle:
            file_fd = -1
            raw = handle.read(max_bytes + 1)
    except OSError:
        if file_fd >= 0:
            os.close(file_fd)
        raise RunError(
            "invalid_repo", "approved repository metadata file could not be read"
        ) from None
    if len(raw) > max_bytes:
        raise RunError(
            "invalid_repo", "approved repository metadata file exceeds size limit"
        )
    return raw


def _validate_loose_ref_bytes(raw: bytes) -> None:
    if len(raw) > MAX_GIT_REF_BYTES or b"\x00" in raw:
        raise RunError("invalid_repo", "approved repository ref file is invalid")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RunError(
            "invalid_repo", "approved repository ref file must be UTF-8"
        ) from None
    if text.endswith("\r\n"):
        line = text[:-2]
    elif text.endswith("\n"):
        line = text[:-1]
    else:
        line = text
    if not line or "\n" in line or "\r" in line:
        raise RunError("invalid_repo", "approved repository ref file is malformed")
    if valid_sha40(line):
        return
    if line.startswith("ref:"):
        target = line[4:].strip(" \t")
        if valid_git_ref_name(target):
            return
    raise RunError(
        "invalid_repo", "approved repository contains an unsupported ref target"
    )


def _validate_packed_refs_bytes(raw: bytes) -> None:
    if len(raw) > MAX_PACKED_REFS_BYTES or b"\x00" in raw:
        raise RunError("invalid_repo", "approved repository packed-refs is invalid")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RunError(
            "invalid_repo", "approved repository packed-refs must be UTF-8"
        ) from None
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("^"):
            if len(line) != 41 or not valid_sha40(line[1:]):
                raise RunError(
                    "invalid_repo", "approved repository packed-refs is malformed"
                )
            continue
        sha, sep, ref_name = line.partition(" ")
        if sep != " " or not valid_sha40(sha) or not valid_git_ref_name(ref_name):
            raise RunError(
                "invalid_repo",
                "approved repository packed-refs contains an unsupported ref",
            )


def _parse_git_bool(value: str | None) -> bool | None:
    if value is None:
        return True
    low = value.lower()
    if low in ("true", "yes", "on", "1"):
        return True
    if low in ("false", "no", "off", "0", ""):
        return False
    return None


def _safe_config_text(value: str, *, allow_newlines: bool = False) -> bool:
    for char in value:
        code = ord(char)
        if code == 0 or code == 127:
            return False
        if code < 32 and not (char == "\t" or (allow_newlines and char == "\n")):
            return False
    return True


def _valid_remote_name(name: str | None) -> bool:
    return name is not None and valid_git_ref_name(f"refs/remotes/{name}/HEAD")


def _valid_fetch_refspec(value: str | None) -> bool:
    if value is None:
        return False
    src, _, dst = value.removeprefix("+").partition(":")
    wildcards = src.count("*")
    return (
        wildcards <= 1
        and dst.count("*") == wildcards
        and valid_git_ref_name(src.replace("*", "x"))
        and valid_git_ref_name(dst.replace("*", "x"))
    )


def _validate_git_config_section(section: str, subsection: str | None) -> None:
    if subsection is None:
        if section not in ALLOWED_NO_SUBSECTION_CONFIG_SECTIONS:
            raise RunError(
                "invalid_repo",
                "approved repository git config contains an unsupported section",
            )
        return
    if section == "branch" and valid_git_ref_name(f"refs/heads/{subsection}"):
        return
    if section == "remote" and _valid_remote_name(subsection):
        return
    raise RunError(
        "invalid_repo",
        "approved repository git config contains an unsupported section",
    )


def _parse_git_config_entries(
    raw: bytes,
) -> list[tuple[str, str | None, str, str | None]]:
    if len(raw) > MAX_GIT_CONFIG_BYTES or b"\x00" in raw:
        raise RunError("invalid_repo", "approved repository git config is invalid")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RunError(
            "invalid_repo", "approved repository git config must be valid UTF-8"
        ) from None

    entries: list[tuple[str, str | None, str, str | None]] = []
    section: str | None = None
    subsection: str | None = None
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if ch in (" ", "\t", "\r", "\n"):
            i += 1
            continue
        if ch in ("#", ";"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "[":
            i += 1
            sec_start = i
            while i < n and text[i].isascii() and (text[i].isalnum() or text[i] == "-"):
                i += 1
            raw_section = text[sec_start:i]
            if not raw_section or not raw_section[0].isalpha():
                raise RunError(
                    "invalid_repo", "approved repository git config has invalid section"
                )
            section = raw_section.lower()
            subsection = None
            if i < n and text[i] == ".":
                i += 1
                sub_start = i
                while i < n and text[i] not in ("]", "\n", "\r"):
                    i += 1
                if i >= n or text[i] != "]":
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has malformed section header",
                    )
                subsection = text[sub_start:i]
                i += 1
            else:
                has_ws = False
                while i < n and text[i] in (" ", "\t"):
                    has_ws = True
                    i += 1
                if i < n and text[i] == '"':
                    if not has_ws:
                        raise RunError(
                            "invalid_repo",
                            "approved repository git config has malformed subsection",
                        )
                    i += 1
                    sub_chars: list[str] = []
                    closed = False
                    while i < n:
                        c = text[i]
                        if c == '"':
                            i += 1
                            closed = True
                            break
                        if c == "\\":
                            i += 1
                            if i >= n or text[i] in ("\n", "\r"):
                                raise RunError(
                                    "invalid_repo",
                                    "approved repository git config has invalid subsection escape",
                                )
                            sub_chars.append(text[i])
                            i += 1
                            continue
                        if c in ("\n", "\r") or ord(c) < 32 or ord(c) == 127:
                            raise RunError(
                                "invalid_repo",
                                "approved repository git config has invalid subsection",
                            )
                        sub_chars.append(c)
                        i += 1
                    if not closed:
                        raise RunError(
                            "invalid_repo",
                            "approved repository git config has unclosed subsection",
                        )
                    subsection = "".join(sub_chars)
                    while i < n and text[i] in (" ", "\t"):
                        i += 1
                if i >= n or text[i] != "]":
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has malformed section header",
                    )
                i += 1
            _validate_git_config_section(section, subsection)
            continue

        if section is None:
            raise RunError(
                "invalid_repo",
                "approved repository git config has entry outside section",
            )
        key_start = i
        if not (ch.isascii() and ch.isalpha()):
            raise RunError(
                "invalid_repo",
                "approved repository git config has invalid key",
            )
        while i < n and text[i].isascii() and (text[i].isalnum() or text[i] == "-"):
            i += 1
        key = text[key_start:i].lower()
        while i < n and text[i] in (" ", "\t"):
            i += 1
        if i >= n or text[i] in ("\n", "\r", "#", ";"):
            value: str | None = None
            if i < n and text[i] in ("#", ";"):
                while i < n and text[i] != "\n":
                    i += 1
        elif text[i] == "=":
            i += 1
            while i < n and text[i] in (" ", "\t"):
                i += 1
            val_chars: list[str] = []
            trailing_ws: list[str] = []
            in_quote = False
            while i < n:
                c = text[i]
                if in_quote:
                    if c == '"':
                        in_quote = False
                        i += 1
                        continue
                    if c == "\\":
                        i += 1
                        if i >= n:
                            raise RunError(
                                "invalid_repo",
                                "approved repository git config has truncated escape",
                            )
                        esc = text[i]
                        if esc == "\n":
                            i += 1
                            continue
                        if esc == "\r" and i + 1 < n and text[i + 1] == "\n":
                            i += 2
                            continue
                        escape_map = {
                            "\\": "\\",
                            '"': '"',
                            "n": "\n",
                            "t": "\t",
                            "b": "\b",
                        }
                        if esc not in escape_map:
                            raise RunError(
                                "invalid_repo",
                                "approved repository git config has unknown escape",
                            )
                        val_chars.append(escape_map[esc])
                        i += 1
                        continue
                    if c in ("\n", "\r"):
                        raise RunError(
                            "invalid_repo",
                            "approved repository git config has unclosed quote",
                        )
                    val_chars.append(c)
                    i += 1
                else:
                    if c in ("\n", "\r"):
                        break
                    if c in ("#", ";"):
                        while i < n and text[i] != "\n":
                            i += 1
                        break
                    if c == '"':
                        val_chars.extend(trailing_ws)
                        trailing_ws.clear()
                        in_quote = True
                        i += 1
                        continue
                    if c == "\\":
                        if i + 1 < n and text[i + 1] == "\n":
                            i += 2
                            continue
                        if i + 2 < n and text[i + 1] == "\r" and text[i + 2] == "\n":
                            i += 3
                            continue
                        raise RunError(
                            "invalid_repo",
                            "approved repository git config has unsupported escape",
                        )
                    if c in (" ", "\t"):
                        trailing_ws.append(c)
                        i += 1
                        continue
                    val_chars.extend(trailing_ws)
                    trailing_ws.clear()
                    val_chars.append(c)
                    i += 1
            if in_quote:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config has unclosed quote",
                )
            value = "".join(val_chars)
        else:
            raise RunError(
                "invalid_repo",
                "approved repository git config has unexpected syntax",
            )
        entries.append((section, subsection, key, value))
    return entries


def _validate_git_config_bytes(raw: bytes, *, is_bare: bool) -> None:
    entries = _parse_git_config_entries(raw)
    saw_bare: bool | None = None
    for section, subsection, key, value in entries:
        if section == "core" and subsection is None:
            if key == "repositoryformatversion":
                if value != "0":
                    raise RunError(
                        "invalid_repo",
                        "approved repository must use standalone git format version 0",
                    )
            elif key == "bare":
                parsed = _parse_git_bool(value)
                if parsed is None or parsed != is_bare:
                    raise RunError(
                        "invalid_repo",
                        "approved repository bare setting does not match layout",
                    )
                saw_bare = parsed
            elif key in ALLOWED_CORE_BOOL_KEYS:
                if _parse_git_bool(value) is None:
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid boolean value",
                    )
            elif key == "logallrefupdates":
                if _parse_git_bool(value) is None and (
                    value is None or value.lower() != "always"
                ):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid logallrefupdates",
                    )
            elif key == "autocrlf":
                if _parse_git_bool(value) is None and (
                    value is None or value.lower() != "input"
                ):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid autocrlf",
                    )
            elif key == "safecrlf":
                if _parse_git_bool(value) is None and (
                    value is None or value.lower() != "warn"
                ):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid safecrlf",
                    )
            elif key == "eol":
                if value is None or value.lower() not in ("lf", "crlf", "native"):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid eol",
                    )
            elif key == "hidedotfiles":
                if _parse_git_bool(value) is None and (
                    value is None or value.lower() != "dotgitonly"
                ):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid hideDotFiles",
                    )
            elif key == "checkstat":
                if value is None or value.lower() not in ("default", "minimal"):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid checkStat",
                    )
            elif key in ("compression", "loosecompression"):
                if value is None or not re.fullmatch(r"-1|[0-9]", value):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid compression",
                    )
            else:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config contains an unsupported core key",
                )
        elif section == "user" and subsection is None:
            if key in ("name", "email"):
                if value is None or not _safe_config_text(value):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid user setting",
                    )
            elif key == "useconfigonly":
                if _parse_git_bool(value) is None:
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid user.useConfigOnly",
                    )
            else:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config contains an unsupported user key",
                )
        elif section == "init" and subsection is None:
            if key == "defaultbranch":
                if value is None or not valid_git_ref_name(f"refs/heads/{value}"):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid init.defaultBranch",
                    )
            else:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config contains an unsupported init key",
                )
        elif section in ("commit", "tag") and subsection is None:
            if key == "gpgsign":
                if _parse_git_bool(value) is not False:
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config must not enable signing",
                    )
            else:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config contains an unsupported signing key",
                )
        elif section == "gc" and subsection is None:
            if key == "auto":
                if value is None or not value.isdigit() or int(value) > 1_000_000:
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid gc.auto",
                    )
            elif key == "autodetach":
                if _parse_git_bool(value) is None:
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid gc.autoDetach",
                    )
            else:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config contains an unsupported gc key",
                )
        elif section == "branch" and subsection is not None:
            if key == "description":
                if value is None or not _safe_config_text(value, allow_newlines=True):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid branch description",
                    )
            elif key == "remote":
                if not _valid_remote_name(value):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid branch remote",
                    )
            elif key == "merge":
                if (
                    value is None
                    or not value.startswith("refs/heads/")
                    or not valid_git_ref_name(value)
                ):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid branch merge",
                    )
            else:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config contains an unsupported branch key",
                )
        elif section == "remote" and subsection is not None:
            if key == "url":
                if not value or value.startswith("-") or not _safe_config_text(value):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid remote url",
                    )
            elif key == "fetch":
                if not _valid_fetch_refspec(value):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid remote fetch refspec",
                    )
            elif key in ("mirror", "prune", "prunetags"):
                if _parse_git_bool(value) is None:
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid boolean value",
                    )
            elif key == "tagopt":
                if value not in ("--tags", "--no-tags"):
                    raise RunError(
                        "invalid_repo",
                        "approved repository git config has invalid remote tagOpt",
                    )
            else:
                raise RunError(
                    "invalid_repo",
                    "approved repository git config contains an unsupported remote key",
                )
        else:
            raise RunError(
                "invalid_repo",
                "approved repository git config contains an unsupported entry",
            )
    if is_bare and saw_bare is not True:
        raise RunError(
            "invalid_repo",
            "approved bare repository must explicitly set core.bare = true",
        )


def _validate_objects_info_dir(
    info_fd: int,
    visited_dirs: set[tuple[int, int]],
    counter: list[int],
) -> None:
    try:
        names = sorted(os.listdir(info_fd))
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository git objects/info is unreadable"
        ) from None
    for name in names:
        if name in ("alternates", "http-alternates"):
            raise RunError(
                "invalid_repo", "approved repository must not use git alternates"
            )
        if name in ("packs", "commit-graph"):
            _check_verified_meta_file(info_fd, name, counter=counter)
        elif name == "commit-graphs":
            graphs_fd = _open_verified_meta_dir(info_fd, name, visited_dirs, counter)
            try:
                for graph_name in sorted(os.listdir(graphs_fd)):
                    if not COMMIT_GRAPH_FILE_RE.fullmatch(graph_name):
                        raise RunError(
                            "invalid_repo",
                            "approved repository commit-graphs contains an unsupported entry",
                        )
                    _check_verified_meta_file(graphs_fd, graph_name, counter=counter)
            except OSError:
                raise RunError(
                    "invalid_repo",
                    "approved repository commit-graphs is unreadable",
                ) from None
            finally:
                os.close(graphs_fd)
        else:
            raise RunError(
                "invalid_repo",
                "approved repository objects/info contains an unsupported entry",
            )


def _validate_objects_pack_dir(pack_fd: int, counter: list[int]) -> None:
    try:
        names = sorted(os.listdir(pack_fd))
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository git objects/pack is unreadable"
        ) from None
    for name in names:
        if not PACK_FILE_RE.fullmatch(name):
            raise RunError(
                "invalid_repo",
                "approved repository objects/pack contains an unsupported entry",
            )
        _check_verified_meta_file(pack_fd, name, counter=counter)


def _validate_objects_dir(
    objects_fd: int,
    visited_dirs: set[tuple[int, int]],
    counter: list[int],
) -> None:
    try:
        names = sorted(os.listdir(objects_fd))
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository git object store is unreadable"
        ) from None
    for name in names:
        if name == "info":
            info_fd = _open_verified_meta_dir(objects_fd, name, visited_dirs, counter)
            try:
                _validate_objects_info_dir(info_fd, visited_dirs, counter)
            finally:
                os.close(info_fd)
        elif name == "pack":
            pack_fd = _open_verified_meta_dir(objects_fd, name, visited_dirs, counter)
            try:
                _validate_objects_pack_dir(pack_fd, counter)
            finally:
                os.close(pack_fd)
        elif HEX2_RE.fullmatch(name):
            fanout_fd = _open_verified_meta_dir(objects_fd, name, visited_dirs, counter)
            try:
                for obj_name in sorted(os.listdir(fanout_fd)):
                    if not HEX38_RE.fullmatch(obj_name):
                        raise RunError(
                            "invalid_repo",
                            "approved repository object store contains an unexpected entry",
                        )
                    _check_verified_meta_file(fanout_fd, obj_name, counter=counter)
            except OSError:
                raise RunError(
                    "invalid_repo",
                    "approved repository object fanout is unreadable",
                ) from None
            finally:
                os.close(fanout_fd)
        else:
            raise RunError(
                "invalid_repo",
                "approved repository object store contains an unsupported entry",
            )


def _validate_refs_dir(
    refs_fd: int,
    prefix: tuple[str, ...],
    visited_dirs: set[tuple[int, int]],
    counter: list[int],
) -> None:
    if len(prefix) > MAX_GIT_META_DEPTH:
        raise RunError("invalid_repo", "approved repository refs depth exceeds limit")
    try:
        names = sorted(os.listdir(refs_fd))
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository refs directory is unreadable"
        ) from None
    euid = os.geteuid()
    for name in names:
        _validate_meta_name(name)
        if not prefix and name == "replace":
            raise RunError(
                "invalid_repo",
                "approved repository must not contain git replace refs",
            )
        try:
            entry = os.lstat(name, dir_fd=refs_fd)
        except OSError:
            raise RunError(
                "invalid_repo", "approved repository ref entry is inaccessible"
            ) from None
        if entry.st_uid != euid:
            raise RunError(
                "invalid_repo",
                "approved repository ref entry is not owned by this user",
            )
        if stat.S_ISDIR(entry.st_mode):
            child_fd = _open_verified_meta_dir(refs_fd, name, visited_dirs, counter)
            try:
                _validate_refs_dir(child_fd, (*prefix, name), visited_dirs, counter)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(entry.st_mode):
            ref_path = "/".join(("refs", *prefix, name))
            if not valid_git_ref_name(ref_path):
                raise RunError(
                    "invalid_repo",
                    "approved repository contains an unsafe ref name",
                )
            raw = _read_verified_meta_file(
                refs_fd, name, max_bytes=MAX_GIT_REF_BYTES, counter=counter
            )
            _validate_loose_ref_bytes(raw)
        else:
            raise RunError(
                "invalid_repo",
                "approved repository refs contains an unsupported file type",
            )


def _validate_plain_meta_tree(
    dir_fd: int,
    depth: int,
    visited_dirs: set[tuple[int, int]],
    counter: list[int],
) -> None:
    if depth > MAX_GIT_META_DEPTH:
        raise RunError(
            "invalid_repo", "approved repository metadata depth exceeds limit"
        )
    try:
        names = sorted(os.listdir(dir_fd))
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository metadata directory is unreadable"
        ) from None
    euid = os.geteuid()
    for name in names:
        _validate_meta_name(name)
        try:
            entry = os.lstat(name, dir_fd=dir_fd)
        except OSError:
            raise RunError(
                "invalid_repo", "approved repository metadata entry is inaccessible"
            ) from None
        if entry.st_uid != euid:
            raise RunError(
                "invalid_repo",
                "approved repository metadata entry is not owned by this user",
            )
        if stat.S_ISDIR(entry.st_mode):
            child_fd = _open_verified_meta_dir(dir_fd, name, visited_dirs, counter)
            try:
                _validate_plain_meta_tree(child_fd, depth + 1, visited_dirs, counter)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(entry.st_mode):
            _check_verified_meta_file(dir_fd, name, counter=counter)
        else:
            raise RunError(
                "invalid_repo",
                "approved repository metadata contains an unsupported file type",
            )


def _validate_source_git_dir_fd(git_dir_fd: int, *, is_bare: bool) -> None:
    euid = os.geteuid()
    try:
        git_info = os.fstat(git_dir_fd)
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository git directory is inaccessible"
        ) from None
    if not stat.S_ISDIR(git_info.st_mode) or git_info.st_uid != euid:
        raise RunError(
            "invalid_repo",
            "approved repository git directory must be owned by this user",
        )
    _refuse_shared_write(git_info)
    try:
        top_names = set(os.listdir(git_dir_fd))
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository git directory is unreadable"
        ) from None

    required = REQUIRED_TOP_FILES | REQUIRED_TOP_DIRS
    if not required.issubset(top_names):
        raise RunError(
            "invalid_repo",
            "approved repository is missing required standalone git metadata",
        )
    allowed_files = REQUIRED_TOP_FILES | (
        BARE_TOP_FILES if is_bare else NON_BARE_TOP_FILES
    )
    allowed_dirs = REQUIRED_TOP_DIRS | OPTIONAL_TOP_DIRS
    unknown = top_names - (allowed_files | allowed_dirs)
    if unknown:
        raise RunError(
            "invalid_repo",
            "approved repository contains unsupported or non-standalone git metadata",
        )

    visited_dirs: set[tuple[int, int]] = {(git_info.st_dev, git_info.st_ino)}
    counter = [0]

    for name in sorted(top_names):
        if name == "HEAD":
            head_raw = _read_verified_meta_file(
                git_dir_fd, name, max_bytes=MAX_GIT_REF_BYTES, counter=counter
            )
            _validate_loose_ref_bytes(head_raw)
        elif name == "config":
            cfg_raw = _read_verified_meta_file(
                git_dir_fd, name, max_bytes=MAX_GIT_CONFIG_BYTES, counter=counter
            )
            _validate_git_config_bytes(cfg_raw, is_bare=is_bare)
        elif name == "packed-refs":
            packed_raw = _read_verified_meta_file(
                git_dir_fd, name, max_bytes=MAX_PACKED_REFS_BYTES, counter=counter
            )
            _validate_packed_refs_bytes(packed_raw)
        elif name in allowed_files:
            _check_verified_meta_file(git_dir_fd, name, counter=counter)
        elif name == "objects":
            objects_fd = _open_verified_meta_dir(
                git_dir_fd, name, visited_dirs, counter
            )
            try:
                _validate_objects_dir(objects_fd, visited_dirs, counter)
            finally:
                os.close(objects_fd)
        elif name == "refs":
            refs_fd = _open_verified_meta_dir(git_dir_fd, name, visited_dirs, counter)
            try:
                _validate_refs_dir(refs_fd, (), visited_dirs, counter)
            finally:
                os.close(refs_fd)
        elif name == "info":
            info_fd = _open_verified_meta_dir(git_dir_fd, name, visited_dirs, counter)
            try:
                for info_name in sorted(os.listdir(info_fd)):
                    if info_name not in GIT_INFO_FILES:
                        raise RunError(
                            "invalid_repo",
                            "approved repository git info contains an unsupported entry",
                        )
                    _check_verified_meta_file(info_fd, info_name, counter=counter)
            except OSError:
                raise RunError(
                    "invalid_repo", "approved repository git info is unreadable"
                ) from None
            finally:
                os.close(info_fd)
        elif name == "hooks":
            hooks_fd = _open_verified_meta_dir(git_dir_fd, name, visited_dirs, counter)
            try:
                for hook_name in sorted(os.listdir(hooks_fd)):
                    if not hook_name.endswith(".sample"):
                        raise RunError(
                            "invalid_repo",
                            "approved repository must not contain active git hooks",
                        )
                    _check_verified_meta_file(hooks_fd, hook_name, counter=counter)
            except OSError:
                raise RunError(
                    "invalid_repo", "approved repository git hooks is unreadable"
                ) from None
            finally:
                os.close(hooks_fd)
        elif name == "logs":
            logs_fd = _open_verified_meta_dir(git_dir_fd, name, visited_dirs, counter)
            try:
                _validate_plain_meta_tree(logs_fd, 0, visited_dirs, counter)
            finally:
                os.close(logs_fd)
        elif name == "branches":
            branches_fd = _open_verified_meta_dir(
                git_dir_fd, name, visited_dirs, counter
            )
            try:
                if os.listdir(branches_fd):
                    raise RunError(
                        "invalid_repo",
                        "approved repository must not define legacy git branches remotes",
                    )
            except OSError:
                raise RunError(
                    "invalid_repo", "approved repository git branches is unreadable"
                ) from None
            finally:
                os.close(branches_fd)


def _preflight_source_git_dir_from_root(
    layout: RunsLayout,
    root_fd: int,
    src_git_dir: Path,
) -> None:
    if not src_git_dir.is_absolute() or ".." in src_git_dir.parts:
        raise RunError(
            "invalid_repo", "approved repository git directory is outside local root"
        )
    if not src_git_dir.is_relative_to(layout.root):
        raise RunError(
            "invalid_repo", "approved repository git directory is outside local root"
        )
    rel_parts = src_git_dir.relative_to(layout.root).parts
    if not rel_parts or rel_parts[0] in layout.reserved_dirs:
        raise RunError(
            "invalid_repo",
            "approved repository git directory must live outside logs/ and state/",
        )
    is_bare = rel_parts[-1] != ".git"
    if not is_bare and len(rel_parts) < 2:
        raise RunError(
            "invalid_repo",
            "approved repository .git directory must live inside a repository directory",
        )
    try:
        git_dir_fd = _open_dir_chain(root_fd, rel_parts)
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository git directory is not accessible"
        ) from None
    try:
        _validate_source_git_dir_fd(git_dir_fd, is_bare=is_bare)
    finally:
        os.close(git_dir_fd)


def _require_base_ref(base_ref: str) -> None:
    if not valid_base_ref(base_ref):
        raise RunError(
            "invalid_config", "base_ref must be a full refs/heads/ or refs/tags/ name"
        )


def resolve_source_repo(
    layout: RunsLayout,
    repo_path: Path,
    base_ref: str,
) -> tuple[Path, str]:
    _require_base_ref(base_ref)
    layout.verify_root()
    if not repo_path.is_absolute() or ".." in repo_path.parts:
        raise RunError(
            "invalid_repo", "approved repository path must be inside the local root"
        )
    if not repo_path.is_relative_to(layout.root):
        raise RunError(
            "invalid_repo", "approved repository path must be inside the local root"
        )
    rel_parts = repo_path.relative_to(layout.root).parts
    if not rel_parts or rel_parts[0] in layout.reserved_dirs:
        raise RunError(
            "invalid_repo",
            "approved repository path must live inside the local root outside logs/ and state/",
        )
    try:
        repo_fd = _open_dir_chain(layout.root_fd, rel_parts)
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository directory is not accessible"
        ) from None
    try:
        git_dir_fd: int | None = None
        is_bare = False
        try:
            dot_git_entry = os.lstat(".git", dir_fd=repo_fd)
        except FileNotFoundError:
            if rel_parts[-1] == ".git":
                raise RunError(
                    "invalid_repo",
                    "approved bare repository directory must not be named .git",
                ) from None
            is_bare = True
            git_dir_fd = os.dup(repo_fd)
            src_git_dir = repo_path
        except OSError:
            raise RunError(
                "invalid_repo",
                "approved repository has an unsafe .git entry",
            ) from None
        else:
            if (
                not stat.S_ISDIR(dot_git_entry.st_mode)
                or dot_git_entry.st_uid != os.geteuid()
            ):
                raise RunError(
                    "invalid_repo",
                    "approved repository must be a standalone repository with a local .git directory",
                )
            try:
                git_dir_fd = os.open(
                    ".git",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=repo_fd,
                )
            except OSError:
                raise RunError(
                    "invalid_repo",
                    "approved repository has an unsafe .git entry",
                ) from None
            try:
                dot_git_info = os.fstat(git_dir_fd)
                if (dot_git_info.st_dev, dot_git_info.st_ino) != (
                    dot_git_entry.st_dev,
                    dot_git_entry.st_ino,
                ):
                    raise RunError(
                        "invalid_repo",
                        "approved repository .git directory changed while opening",
                    )
            except BaseException:
                os.close(git_dir_fd)
                raise
            src_git_dir = repo_path / ".git"
        try:
            _validate_source_git_dir_fd(git_dir_fd, is_bare=is_bare)
        finally:
            os.close(git_dir_fd)
    finally:
        os.close(repo_fd)

    layout.verify_root()
    base_sha = _run_git_text(
        "--git-dir",
        str(src_git_dir),
        "rev-parse",
        "--verify",
        f"{base_ref}^{{commit}}",
        cwd=layout.root,
        ceiling=layout.root,
        error_code="invalid_repo",
        error_message=f"approved repository has no commit at {base_ref}",
    ).strip()
    if not valid_sha40(base_sha):
        raise RunError("invalid_repo", f"approved repository {base_ref} is invalid")
    return src_git_dir, base_sha


def _validate_entry_name(name: str, *, allow_root_dot_git: bool = False) -> None:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise SnapshotUnsafeError("snapshot contains a non-UTF-8 path") from None
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
    ):
        raise SnapshotUnsafeError("snapshot contains an unsafe path component")
    if name.lower() == ".git" and not (allow_root_dot_git and name == ".git"):
        raise SnapshotUnsafeError("snapshot contains an unsafe .git path")


def _validate_rel_path(rel_path: str) -> None:
    if not rel_path or rel_path.startswith("/") or rel_path.endswith("/"):
        raise SnapshotUnsafeError("snapshot contains an unsafe relative path")
    parts = rel_path.split("/")
    if len(parts) > MAX_WALK_DEPTH:
        raise SnapshotUnsafeError("snapshot path exceeds maximum depth")
    for part in parts:
        _validate_entry_name(part, allow_root_dot_git=False)


def validate_base_tree(
    src_git_dir: Path,
    base_sha: str,
    layout: RunsLayout,
    *,
    preflight_source: bool = True,
) -> None:
    ceiling = layout.root
    ceiling_fd = layout.reopen_root()
    try:
        if preflight_source:
            _preflight_source_git_dir_from_root(layout, ceiling_fd, src_git_dir)
    finally:
        os.close(ceiling_fd)
    raw = _run_git_bytes(
        "--git-dir",
        str(src_git_dir),
        "ls-tree",
        "-r",
        "-z",
        base_sha,
        cwd=ceiling,
        ceiling=ceiling,
        error_code="invalid_repo",
        error_message="could not inspect repository tree",
    )
    if not raw:
        return
    records = raw.split(b"\x00")
    if records and records[-1] == b"":
        records.pop()
    if len(records) > MAX_SNAPSHOT_FILES:
        raise SnapshotUnsafeError("repository tree exceeds snapshot file limit")
    for record in records:
        if b"\t" not in record:
            raise SnapshotUnsafeError("repository tree contains a malformed entry")
        meta_bytes, path_bytes = record.split(b"\t", 1)
        try:
            meta = meta_bytes.decode("ascii")
            rel_path = path_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise SnapshotUnsafeError(
                "repository tree contains a non-UTF-8 path"
            ) from None
        fields = meta.split(" ")
        if len(fields) != 3:
            raise SnapshotUnsafeError("repository tree contains malformed metadata")
        mode, obj_type, oid = fields
        if not valid_sha40(oid):
            raise SnapshotUnsafeError("repository tree contains an invalid object id")
        _validate_rel_path(rel_path)
        if mode == "120000":
            raise SnapshotUnsafeError(
                "repository tree contains an unsafe symbolic link"
            )
        if mode == "160000":
            raise SnapshotUnsafeError(
                "repository tree contains an unsupported submodule entry"
            )
        if mode not in SAFE_TREE_MODES or obj_type != "blob":
            raise SnapshotUnsafeError(
                "repository tree contains an unsupported file mode"
            )


def prepare_run_workspace(
    run_dir_fd: int,
    run_dir: Path,
    src_git_dir: Path,
    base_ref: str,
    base_sha: str,
    layout: RunsLayout,
) -> tuple[Path, Path, Path]:
    _require_base_ref(base_ref)
    ceiling = layout.root
    ceiling_fd = layout.reopen_root()
    try:
        _verify_run_dir_under_root(ceiling_fd, ceiling, run_dir_fd, run_dir)
        _preflight_source_git_dir_from_root(layout, ceiling_fd, src_git_dir)
    finally:
        os.close(ceiling_fd)

    home_fd = open_private_subdir(run_dir_fd, HOME, create=True, exclusive=True)
    os.close(home_fd)
    home_dir = run_dir / HOME

    os.mkdir(SNAPSHOTS, 0o700, dir_fd=run_dir_fd)
    snapshots_git = run_dir / SNAPSHOTS
    _run_git_bytes(
        "init",
        "--bare",
        "--template=",
        "--quiet",
        str(snapshots_git),
        cwd=run_dir,
        ceiling=ceiling,
        error_message="could not initialize trusted snapshot store",
    )
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "config",
        "core.hooksPath",
        "/dev/null",
        cwd=run_dir,
        ceiling=ceiling,
    )
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "config",
        "gc.auto",
        "0",
        cwd=run_dir,
        ceiling=ceiling,
    )
    ceiling_fd = layout.reopen_root()
    try:
        _verify_run_dir_under_root(ceiling_fd, ceiling, run_dir_fd, run_dir)
        _preflight_source_git_dir_from_root(layout, ceiling_fd, src_git_dir)
    finally:
        os.close(ceiling_fd)
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "fetch",
        "--no-tags",
        "--quiet",
        "--",
        str(src_git_dir),
        f"{base_ref}:refs/romper/base",
        cwd=run_dir,
        ceiling=ceiling,
        allow_file_protocol=True,
        error_message="could not seed trusted snapshot store",
    )
    fetched_sha = _run_git_text(
        "--git-dir",
        str(snapshots_git),
        "rev-parse",
        "--verify",
        "refs/romper/base^{commit}",
        cwd=run_dir,
        ceiling=ceiling,
    ).strip()
    if fetched_sha != base_sha:
        raise RunError(
            "invalid_repo",
            f"source repository {base_ref} moved while seeding snapshot store",
        )
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "update-ref",
        "refs/romper/base",
        base_sha,
        cwd=run_dir,
        ceiling=ceiling,
    )
    validate_base_tree(snapshots_git, base_sha, layout, preflight_source=False)

    worktree = run_dir / WORKTREE
    _run_git_bytes(
        "clone",
        "--local",
        "--no-hardlinks",
        "--no-checkout",
        "--template=",
        "--quiet",
        str(snapshots_git),
        str(worktree),
        cwd=run_dir,
        ceiling=ceiling,
        allow_file_protocol=True,
        error_message="could not create isolated worker clone",
    )
    wt_fd = os.open(
        WORKTREE,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=run_dir_fd,
    )
    try:
        os.fchmod(wt_fd, 0o700)
    finally:
        os.close(wt_fd)
    _run_git_bytes(
        "-C",
        str(worktree),
        "remote",
        "remove",
        "origin",
        cwd=run_dir,
        ceiling=ceiling,
    )
    _run_git_bytes(
        "-C",
        str(worktree),
        "config",
        "core.hooksPath",
        "/dev/null",
        cwd=run_dir,
        ceiling=ceiling,
    )
    _run_git_bytes(
        "-C",
        str(worktree),
        "config",
        "core.symlinks",
        "false",
        cwd=run_dir,
        ceiling=ceiling,
    )
    _run_git_bytes(
        "-C",
        str(worktree),
        "config",
        "gc.auto",
        "0",
        cwd=run_dir,
        ceiling=ceiling,
    )
    _run_git_bytes(
        "-C",
        str(worktree),
        "checkout",
        "--quiet",
        "--detach",
        base_sha,
        cwd=run_dir,
        ceiling=ceiling,
        error_message="could not detach worker checkout at base commit",
    )
    checked_head = _run_git_text(
        "-C",
        str(worktree),
        "rev-parse",
        "--verify",
        "HEAD^{commit}",
        cwd=run_dir,
        ceiling=ceiling,
    ).strip()
    if checked_head != base_sha:
        raise RunError("git_failed", "worker checkout HEAD did not match base commit")
    remotes = _run_git_text(
        "-C",
        str(worktree),
        "remote",
        "-v",
        cwd=run_dir,
        ceiling=ceiling,
    ).strip()
    if remotes:
        raise RunError("git_failed", "worker checkout must not keep remotes")
    return snapshots_git, worktree, home_dir


def ensure_snapshot_walker_available() -> Path:
    """The bundled walker script. B19 mounts a copy of this file read-only
    inside the sandbox and runs it there."""
    if not _WALKER_SCRIPT.is_file() or _WALKER_SCRIPT.is_symlink():
        raise SnapshotUnsafeError("bundled snapshot walker is unavailable")
    return _WALKER_SCRIPT


def _start_snapshot_walker(root: Path, cwd: Path) -> subprocess.Popen[bytes]:
    """Launch the walker on one checkout, with this module's limits in its
    argv. Locally it runs on this interpreter as the same user; on the host it
    runs inside the sandbox as the worker (B19)."""
    script = ensure_snapshot_walker_available()
    try:
        return subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                str(script),
                "--root",
                str(root),
                "--max-files",
                str(MAX_SNAPSHOT_FILES),
                "--max-file-bytes",
                str(MAX_SNAPSHOT_FILE_BYTES),
                "--max-depth",
                str(MAX_WALK_DEPTH),
            ],
            cwd=cwd,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise SnapshotUnsafeError("snapshot walker could not be started") from None


def _read_walker_frame(proc: subprocess.Popen[bytes]) -> dict[str, object]:
    """One JSON line from the walker. A line that is missing, too long or not
    an object ends the snapshot."""
    assert proc.stdout is not None
    try:
        line = proc.stdout.readline(MAX_WALKER_FRAME_BYTES + 1)
    except OSError:
        raise SnapshotUnsafeError("snapshot walker could not be read") from None
    if not line.endswith(b"\n") or len(line) > MAX_WALKER_FRAME_BYTES:
        raise SnapshotUnsafeError("snapshot walker stream ended early")
    try:
        frame = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SnapshotUnsafeError("snapshot walker sent an unreadable frame") from None
    if not isinstance(frame, dict):
        raise SnapshotUnsafeError("snapshot walker sent an unreadable frame")
    return frame


def _checked_walker_entry(frame: dict[str, object]) -> tuple[str, str, int]:
    """One entry header, checked against this module's own limits. The walker
    applies the same rules; this is the copy that decides."""
    if set(frame) != {"mode", "path", "size"}:
        raise SnapshotUnsafeError("snapshot walker sent an unexpected entry")
    mode, path, size = frame["mode"], frame["path"], frame["size"]
    if mode not in SAFE_TREE_MODES or not isinstance(path, str):
        raise SnapshotUnsafeError("snapshot walker sent an unsafe entry")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise SnapshotUnsafeError("snapshot walker sent an unsafe entry size")
    if size > MAX_SNAPSHOT_FILE_BYTES:
        raise SnapshotUnsafeError("worktree file exceeds snapshot size limit")
    _validate_rel_path(path)
    return str(mode), path, size


def _hash_walker_blob(
    proc: subprocess.Popen[bytes],
    size: int,
    *,
    snapshots_git: Path,
    run_dir: Path,
    ceiling: Path,
) -> str:
    """Copy exactly size bytes from the walker into one snapshot blob, without
    holding the whole file in memory."""
    assert proc.stdout is not None
    deadline = time.monotonic() + GIT_TIMEOUT_SECONDS
    try:
        git = subprocess.Popen(
            _git_cmd("--git-dir", str(snapshots_git), "hash-object", "-w", "--stdin"),
            cwd=run_dir,
            env=_git_env(ceiling),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise RunError(
            "git_failed", "could not hash worktree file into snapshot store"
        ) from None
    try:
        assert git.stdin is not None and git.stdout is not None
        left = size
        while left > 0:
            chunk = proc.stdout.read(min(WALKER_CHUNK_BYTES, left))
            if not chunk:
                raise SnapshotUnsafeError("snapshot walker stream ended early")
            git.stdin.write(chunk)
            left -= len(chunk)
        git.stdin.close()
        blob_sha = git.stdout.read(MAX_GIT_OBJECT_ID_BYTES).decode("ascii").strip()
        if git.wait(timeout=max(deadline - time.monotonic(), 0)) != 0:
            raise RunError(
                "git_failed", "could not hash worktree file into snapshot store"
            )
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        raise RunError(
            "git_failed", "could not hash worktree file into snapshot store"
        ) from None
    finally:
        # Only this thread waits on git, so kill() skips a reaped child.
        git.kill()
        git.wait()
    if not valid_sha40(blob_sha):
        raise RunError("git_failed", "snapshot blob object id is invalid")
    return blob_sha


def _walk_worktree(
    worktree_path: Path,
    *,
    snapshots_git: Path,
    run_dir: Path,
    ceiling: Path,
) -> list[tuple[str, str, str]]:
    """Read one checkout through the walker subprocess, into snapshot blobs.

    The walk itself is unprivileged and reaches no path but the checkout. This
    reader trusts only the walker's end frame and its exit status: a stream
    that ends early, repeats a path, breaks a limit or ends any other way
    fails the snapshot closed.
    """
    proc = _start_snapshot_walker(worktree_path, run_dir)
    try:
        entries: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        while True:
            frame = _read_walker_frame(proc)
            if "end" in frame:
                if frame != {"end": WALKER_COMPLETE, "files": len(entries)}:
                    raise SnapshotUnsafeError("snapshot walker refused the checkout")
                break
            mode, path, size = _checked_walker_entry(frame)
            if path in seen:
                raise SnapshotUnsafeError("snapshot walker repeated a path")
            seen.add(path)
            if len(entries) >= MAX_SNAPSHOT_FILES:
                raise SnapshotUnsafeError("worktree exceeds snapshot file count limit")
            entries.append(
                (
                    mode,
                    _hash_walker_blob(
                        proc,
                        size,
                        snapshots_git=snapshots_git,
                        run_dir=run_dir,
                        ceiling=ceiling,
                    ),
                    path,
                )
            )
        try:
            finished = proc.wait(timeout=WALKER_EXIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            raise SnapshotUnsafeError("snapshot walker did not exit") from None
        if finished != 0:
            raise SnapshotUnsafeError("snapshot walker refused the checkout")
        return entries
    finally:
        # Only this thread waits on the walker, so kill() skips a reaped child.
        proc.kill()
        proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()


def _verify_snapshots_store(
    run_dir_fd: int,
    run_dir: Path,
    layout: RunsLayout,
    *,
    unsafe_error: bool = False,
) -> Path:
    ceiling_fd = layout.reopen_root()
    try:
        _verify_run_dir_under_root(ceiling_fd, layout.root, run_dir_fd, run_dir)
    finally:
        os.close(ceiling_fd)

    try:
        snaps_fd = open_private_subdir(run_dir_fd, SNAPSHOTS, create=False)
    except OSError:
        if unsafe_error:
            raise SnapshotUnsafeError(
                "trusted snapshot store is missing or unsafe"
            ) from None
        raise RunError(
            "git_failed",
            "trusted snapshot store is missing or unsafe",
        ) from None
    os.close(snaps_fd)
    return run_dir / SNAPSHOTS


def capture_snapshot(
    run_dir_fd: int,
    run_dir: Path,
    parent_sha: str,
    layout: RunsLayout,
) -> SnapshotResult:
    ceiling = layout.root
    if not valid_sha40(parent_sha):
        raise SnapshotUnsafeError("trusted snapshot parent commit is invalid")
    snapshots_git = _verify_snapshots_store(
        run_dir_fd,
        run_dir,
        layout,
        unsafe_error=True,
    )
    verified_parent = _run_git_text(
        "--git-dir",
        str(snapshots_git),
        "rev-parse",
        "--verify",
        f"{parent_sha}^{{commit}}",
        cwd=run_dir,
        ceiling=ceiling,
    ).strip()
    if verified_parent != parent_sha:
        raise SnapshotUnsafeError("trusted snapshot parent commit is missing")

    try:
        wt_fd = os.open(
            WORKTREE,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=run_dir_fd,
        )
    except OSError:
        raise SnapshotUnsafeError("worker checkout is missing or unsafe") from None
    try:
        wt_info = os.fstat(wt_fd)
        if not stat.S_ISDIR(wt_info.st_mode) or wt_info.st_uid != layout.worker_uid:
            raise SnapshotUnsafeError("worker checkout ownership is invalid")
    except OSError:
        raise SnapshotUnsafeError("worker checkout could not be read safely") from None
    finally:
        os.close(wt_fd)

    entries = _walk_worktree(
        run_dir / WORKTREE,
        snapshots_git=snapshots_git,
        run_dir=run_dir,
        ceiling=ceiling,
    )

    with tempfile.TemporaryDirectory(dir=run_dir, prefix=".index-") as tmp_dir:
        index_path = Path(tmp_dir) / "index"
        index_env = {
            "GIT_INDEX_FILE": str(index_path),
            "GIT_AUTHOR_NAME": SNAPSHOT_AUTHOR_NAME,
            "GIT_AUTHOR_EMAIL": SNAPSHOT_AUTHOR_EMAIL,
            "GIT_COMMITTER_NAME": SNAPSHOT_AUTHOR_NAME,
            "GIT_COMMITTER_EMAIL": SNAPSHOT_AUTHOR_EMAIL,
        }
        _run_git_bytes(
            "--git-dir",
            str(snapshots_git),
            "read-tree",
            "--empty",
            cwd=run_dir,
            ceiling=ceiling,
            extra_env=index_env,
        )
        if entries:
            index_input = b"".join(
                f"{mode} {blob_sha}\t{rel_path}".encode() + b"\x00"
                for mode, blob_sha, rel_path in sorted(
                    entries, key=lambda item: item[2]
                )
            )
            _run_git_bytes(
                "--git-dir",
                str(snapshots_git),
                "update-index",
                "-z",
                "--index-info",
                cwd=run_dir,
                ceiling=ceiling,
                extra_env=index_env,
                input_bytes=index_input,
            )
        tree_sha = _run_git_text(
            "--git-dir",
            str(snapshots_git),
            "write-tree",
            cwd=run_dir,
            ceiling=ceiling,
            extra_env=index_env,
        ).strip()
        if not valid_sha40(tree_sha):
            raise RunError("git_failed", "snapshot tree object id is invalid")
        revision_sha = _run_git_text(
            "--git-dir",
            str(snapshots_git),
            "commit-tree",
            tree_sha,
            "-p",
            parent_sha,
            "-m",
            "romper snapshot 1",
            cwd=run_dir,
            ceiling=ceiling,
            extra_env=index_env,
        ).strip()
        if not valid_sha40(revision_sha):
            raise RunError("git_failed", "snapshot commit id is invalid")

    return SnapshotResult(revision_sha=revision_sha, tree_sha=tree_sha)


def publish_snapshot_refs(
    run_dir_fd: int,
    run_dir: Path,
    revision_sha: str,
    layout: RunsLayout,
) -> None:
    ceiling = layout.root
    if not valid_sha40(revision_sha):
        raise RunError("git_failed", "snapshot commit id is invalid")
    snapshots_git = _verify_snapshots_store(run_dir_fd, run_dir, layout)
    verified_commit = _run_git_text(
        "--git-dir",
        str(snapshots_git),
        "rev-parse",
        "--verify",
        f"{revision_sha}^{{commit}}",
        cwd=run_dir,
        ceiling=ceiling,
        error_message="candidate snapshot commit is missing",
    ).strip()
    if verified_commit != revision_sha:
        raise RunError("git_failed", "candidate snapshot commit could not be verified")
    tx_lines = [
        "start",
        *(f"create {ref} {revision_sha}" for ref in SNAPSHOT_PUBLISHED_REFS),
        "prepare",
        "commit",
    ]
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "update-ref",
        "--no-deref",
        "--stdin",
        cwd=run_dir,
        ceiling=ceiling,
        input_bytes=("\n".join(tx_lines) + "\n").encode("ascii"),
        error_message="could not publish snapshot references",
    )


def clear_snapshot_refs(
    run_dir_fd: int,
    run_dir: Path,
    revision_sha: str,
    layout: RunsLayout,
) -> None:
    ceiling = layout.root
    if not valid_sha40(revision_sha):
        return
    snapshots_git = _verify_snapshots_store(run_dir_fd, run_dir, layout)
    existing = _run_git_text(
        "--git-dir",
        str(snapshots_git),
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        *SNAPSHOT_PUBLISHED_REFS,
        cwd=run_dir,
        ceiling=ceiling,
        error_message="could not inspect snapshot references",
    )
    to_delete: list[str] = []
    for line in existing.splitlines():
        ref_name, sep, oid = line.partition(" ")
        if sep == " " and ref_name in SNAPSHOT_PUBLISHED_REFS and oid == revision_sha:
            to_delete.append(ref_name)
    if not to_delete:
        return
    tx_lines = [
        "start",
        *(f"delete {ref} {revision_sha}" for ref in to_delete),
        "prepare",
        "commit",
    ]
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "update-ref",
        "--no-deref",
        "--stdin",
        cwd=run_dir,
        ceiling=ceiling,
        input_bytes=("\n".join(tx_lines) + "\n").encode("ascii"),
        error_message="could not clear unsettled snapshot references",
    )


def _parse_diff_files(raw: bytes) -> list[dict[str, str]]:
    fields = raw.split(b"\x00")
    if fields.pop() != b"":
        raise RunError("git_failed", "snapshot file list is malformed")
    files = []
    for status, path in zip(fields[::2], fields[1::2], strict=True):
        name = DIFF_FILE_STATUSES.get(status.decode("ascii"))
        if name is None:
            raise RunError("git_failed", "snapshot file list has an unknown status")
        files.append({"path": path.decode("utf-8"), "status": name})
    return files


def _verified_snapshots_git(
    layout: RunsLayout, run_id: str, base_sha: str, revision_sha: str, tree_sha: str
) -> Path | None:
    """Return the run's snapshots.git if its refs and tree match the row."""
    run_dir = layout.run_dir(run_id)
    run_dir_fd = layout.open_run_dir(run_id, create=False)
    try:
        snapshots_git = _verify_snapshots_store(run_dir_fd, run_dir, layout)
    finally:
        os.close(run_dir_fd)
    git_dir = ("--git-dir", str(snapshots_git))
    refs = _run_git_text(
        *git_dir,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        SNAPSHOT_REF_BASE,
        SNAPSHOT_REF_LATEST,
        cwd=run_dir,
        ceiling=layout.root,
    )
    revision_tree = _run_git_text(
        *git_dir,
        "rev-parse",
        "--verify",
        f"{revision_sha}^{{tree}}",
        cwd=run_dir,
        ceiling=layout.root,
    ).strip()
    expected_refs = (
        f"{SNAPSHOT_REF_BASE} {base_sha}\n{SNAPSHOT_REF_LATEST} {revision_sha}\n"
    )
    if refs != expected_refs or revision_tree != tree_sha:
        return None
    return snapshots_git


def read_snapshot_diff(layout: RunsLayout, run: dict[str, object]) -> dict[str, object]:
    """Diff a settled run's base and revision in snapshots.git.

    The worker checkout is never read, so nothing the worker wrote after the
    snapshot, in its files or its .git, can change the result.
    """
    run_id = str(run["run_id"])
    state = str(run["state"])
    if state in ACTIVE_RUN_STATES:
        raise RunError(
            "snapshot_unavailable",
            "run has not settled a snapshot yet",
            run_id=run_id,
            state=state,
        )
    if run["snapshot_status"] != "verified":
        raise RunError(
            "snapshot_unverified",
            "run snapshot is not verified",
            run_id=run_id,
            state=state,
        )
    base_sha, revision_sha, tree_sha = (
        run["base_sha"],
        run["revision_sha"],
        run["tree_sha"],
    )
    if not (
        valid_sha40(base_sha) and valid_sha40(revision_sha) and valid_sha40(tree_sha)
    ):
        raise RunError(
            "snapshot_unavailable",
            "run has no snapshot revision",
            run_id=run_id,
            state=state,
        )
    try:
        snapshots_git = _verified_snapshots_git(
            layout, run_id, base_sha, revision_sha, tree_sha
        )
    except (OSError, RunError):
        snapshots_git = None
    if snapshots_git is None:
        raise RunError(
            "snapshot_unverified",
            "trusted snapshot store does not match the run",
            run_id=run_id,
            state=state,
        )
    run_dir = layout.run_dir(run_id)
    diff = (
        "--git-dir",
        str(snapshots_git),
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
    )
    files = _parse_diff_files(
        _run_git_bytes(
            *diff,
            "--name-status",
            "-z",
            base_sha,
            revision_sha,
            cwd=run_dir,
            ceiling=layout.root,
        )
    )
    patch = _run_git_bytes_limited(
        *diff,
        base_sha,
        revision_sha,
        cwd=run_dir,
        ceiling=layout.root,
        limit=MAX_DIFF_PATCH_BYTES,
    )
    if patch is None:
        raise DiffTooLargeError(files, run_id=run_id, state=state)
    return {
        "run_id": run_id,
        "base_sha": base_sha,
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
        "files": files,
        "patch": patch.decode("utf-8", errors="replace"),
    }

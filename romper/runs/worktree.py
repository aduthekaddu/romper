"""Local Git workspace isolation and trusted snapshot capture."""

import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from romper.runs import RunError, open_private_subdir, valid_sha40

GIT_TIMEOUT_SECONDS = 15.0
MAX_SNAPSHOT_FILES = 10_000
MAX_SNAPSHOT_FILE_BYTES = 64 * 1024 * 1024
MAX_WALK_DEPTH = 64
SAFE_TREE_MODES = frozenset({"100644", "100755"})
SNAPSHOT_AUTHOR_NAME = "Romper Snapshot"
SNAPSHOT_AUTHOR_EMAIL = "you@example.com"


class SnapshotUnsafeError(RunError):
    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        super().__init__("snapshot_unsafe", message, run_id=run_id)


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
        "GIT_CONFIG_NOSYSTEM": "1",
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
        "core.fsmonitor=false",
        "-c",
        "core.symlinks=false",
        "-c",
        "core.alternateRefsCommand=",
        "-c",
        "core.pager=cat",
        "-c",
        "core.editor=false",
        "-c",
        "core.askPass=",
        "-c",
        "credential.helper=",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "tag.gpgsign=false",
        "-c",
        "gc.auto=0",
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


def _open_dir_chain(start_fd: int, parts: tuple[str, ...]) -> int:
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
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def _check_no_alternates(git_dir_fd: int) -> None:
    try:
        objects_fd = os.open(
            "objects",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=git_dir_fd,
        )
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository has an invalid git object store"
        ) from None
    try:
        info = os.fstat(objects_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise RunError(
                "invalid_repo", "approved repository has an invalid git object store"
            )
        try:
            info_fd = os.open(
                "info",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=objects_fd,
            )
        except FileNotFoundError:
            return
        except OSError:
            raise RunError(
                "invalid_repo", "approved repository has an unsafe git info directory"
            ) from None
        try:
            try:
                os.lstat("alternates", dir_fd=info_fd)
            except FileNotFoundError:
                return
            raise RunError(
                "invalid_repo", "approved repository must not use git alternates"
            )
        finally:
            os.close(info_fd)
    finally:
        os.close(objects_fd)


def resolve_source_repo(
    root_fd: int,
    resolved_root: Path,
    repo_path: Path,
) -> tuple[Path, str]:
    rel_parts = repo_path.relative_to(resolved_root).parts
    try:
        repo_fd = _open_dir_chain(root_fd, rel_parts)
    except OSError:
        raise RunError(
            "invalid_repo", "approved repository directory is not accessible"
        ) from None
    try:
        git_dir_fd: int | None = None
        try:
            git_dir_fd = os.open(
                ".git",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=repo_fd,
            )
            src_git_dir = repo_path / ".git"
        except FileNotFoundError:
            try:
                head_fd = os.open(
                    "HEAD",
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=repo_fd,
                )
                try:
                    head_info = os.fstat(head_fd)
                    if (
                        not stat.S_ISREG(head_info.st_mode)
                        or head_info.st_uid != os.geteuid()
                    ):
                        raise OSError("invalid bare HEAD")
                finally:
                    os.close(head_fd)
            except OSError:
                raise RunError(
                    "invalid_repo",
                    "approved repository is not a valid local git repository",
                ) from None
            git_dir_fd = os.dup(repo_fd)
            src_git_dir = repo_path
        except OSError:
            raise RunError(
                "invalid_repo",
                "approved repository has an unsafe .git entry",
            ) from None
        try:
            info = os.fstat(git_dir_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise RunError(
                    "invalid_repo",
                    "approved repository git directory must be owned by this user",
                )
            _check_no_alternates(git_dir_fd)
        finally:
            os.close(git_dir_fd)
    finally:
        os.close(repo_fd)

    base_sha = _run_git_text(
        "--git-dir",
        str(src_git_dir),
        "rev-parse",
        "--verify",
        "HEAD^{commit}",
        cwd=resolved_root,
        ceiling=resolved_root,
        error_code="invalid_repo",
        error_message="approved repository has no valid HEAD commit",
    ).strip()
    if not valid_sha40(base_sha):
        raise RunError("invalid_repo", "approved repository HEAD commit is invalid")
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


def validate_base_tree(src_git_dir: Path, base_sha: str, ceiling: Path) -> None:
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
    base_sha: str,
    ceiling: Path,
) -> tuple[Path, Path, Path]:
    home_fd = open_private_subdir(run_dir_fd, "home", create=True, exclusive=True)
    os.close(home_fd)
    home_dir = run_dir / "home"

    os.mkdir("snapshots.git", 0o700, dir_fd=run_dir_fd)
    snapshots_git = run_dir / "snapshots.git"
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
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "fetch",
        "--no-tags",
        "--quiet",
        str(src_git_dir),
        "HEAD:refs/romper/base",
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
            "source repository HEAD changed while seeding snapshot store",
        )
    validate_base_tree(snapshots_git, base_sha, ceiling)

    worktree = run_dir / "worktree"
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
        "worktree",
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


def _walk_worktree_validate(
    dir_fd: int,
    prefix: tuple[str, ...],
    visited_dirs: set[tuple[int, int]],
    counter: list[int],
) -> None:
    if len(prefix) > MAX_WALK_DEPTH:
        raise SnapshotUnsafeError("worktree directory depth exceeds snapshot limit")
    for name in sorted(os.listdir(dir_fd)):
        if not prefix and name == ".git":
            continue
        _validate_entry_name(name, allow_root_dot_git=False)
        info = os.lstat(name, dir_fd=dir_fd)
        if info.st_uid != os.geteuid():
            raise SnapshotUnsafeError("worktree contains an unowned entry")
        if stat.S_ISLNK(info.st_mode):
            raise SnapshotUnsafeError("worktree contains an unsafe symbolic link")
        if stat.S_ISDIR(info.st_mode):
            dir_key = (info.st_dev, info.st_ino)
            if dir_key in visited_dirs:
                raise SnapshotUnsafeError("worktree contains a directory loop")
            child_fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=dir_fd,
            )
            try:
                child_info = os.fstat(child_fd)
                if (
                    not stat.S_ISDIR(child_info.st_mode)
                    or child_info.st_uid != os.geteuid()
                    or (child_info.st_dev, child_info.st_ino) != dir_key
                ):
                    raise SnapshotUnsafeError("worktree directory changed during walk")
                visited_dirs.add(dir_key)
                _walk_worktree_validate(
                    child_fd, (*prefix, name), visited_dirs, counter
                )
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                raise SnapshotUnsafeError("worktree contains a hardlinked file")
            if info.st_size > MAX_SNAPSHOT_FILE_BYTES:
                raise SnapshotUnsafeError("worktree file exceeds snapshot size limit")
            counter[0] += 1
            if counter[0] > MAX_SNAPSHOT_FILES:
                raise SnapshotUnsafeError("worktree exceeds snapshot file count limit")
        else:
            raise SnapshotUnsafeError("worktree contains an unsupported special file")


def _walk_worktree_hash(
    dir_fd: int,
    prefix: tuple[str, ...],
    visited_dirs: set[tuple[int, int]],
    entries: list[tuple[str, str, str]],
    *,
    snapshots_git: Path,
    run_dir: Path,
    ceiling: Path,
) -> None:
    if len(prefix) > MAX_WALK_DEPTH:
        raise SnapshotUnsafeError("worktree directory depth exceeds snapshot limit")
    for name in sorted(os.listdir(dir_fd)):
        if not prefix and name == ".git":
            continue
        _validate_entry_name(name, allow_root_dot_git=False)
        info = os.lstat(name, dir_fd=dir_fd)
        if info.st_uid != os.geteuid():
            raise SnapshotUnsafeError("worktree contains an unowned entry")
        if stat.S_ISLNK(info.st_mode):
            raise SnapshotUnsafeError("worktree contains an unsafe symbolic link")
        if stat.S_ISDIR(info.st_mode):
            dir_key = (info.st_dev, info.st_ino)
            if dir_key in visited_dirs:
                raise SnapshotUnsafeError("worktree contains a directory loop")
            child_fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=dir_fd,
            )
            try:
                child_info = os.fstat(child_fd)
                if (
                    not stat.S_ISDIR(child_info.st_mode)
                    or child_info.st_uid != os.geteuid()
                    or (child_info.st_dev, child_info.st_ino) != dir_key
                ):
                    raise SnapshotUnsafeError("worktree directory changed during walk")
                visited_dirs.add(dir_key)
                _walk_worktree_hash(
                    child_fd,
                    (*prefix, name),
                    visited_dirs,
                    entries,
                    snapshots_git=snapshots_git,
                    run_dir=run_dir,
                    ceiling=ceiling,
                )
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(info.st_mode):
            file_fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
            try:
                finfo = os.fstat(file_fd)
                if (
                    not stat.S_ISREG(finfo.st_mode)
                    or finfo.st_uid != os.geteuid()
                    or finfo.st_nlink != 1
                    or (finfo.st_dev, finfo.st_ino) != (info.st_dev, info.st_ino)
                    or finfo.st_size > MAX_SNAPSHOT_FILE_BYTES
                ):
                    raise SnapshotUnsafeError("worktree file is unsafe to snapshot")
                mode = "100755" if finfo.st_mode & 0o111 else "100644"
                blob_sha = (
                    _run_git_bytes(
                        "--git-dir",
                        str(snapshots_git),
                        "hash-object",
                        "-w",
                        "--stdin",
                        cwd=run_dir,
                        ceiling=ceiling,
                        stdin_fd=file_fd,
                        error_message="could not hash worktree file into snapshot store",
                    )
                    .decode("ascii")
                    .strip()
                )
                if not valid_sha40(blob_sha):
                    raise RunError("git_failed", "snapshot blob object id is invalid")
                rel_path = "/".join((*prefix, name))
                _validate_rel_path(rel_path)
                entries.append((mode, blob_sha, rel_path))
                if len(entries) > MAX_SNAPSHOT_FILES:
                    raise SnapshotUnsafeError(
                        "worktree exceeds snapshot file count limit"
                    )
            finally:
                os.close(file_fd)
        else:
            raise SnapshotUnsafeError("worktree contains an unsupported special file")


def capture_snapshot(
    run_dir_fd: int,
    run_dir: Path,
    parent_sha: str,
    ceiling: Path,
) -> SnapshotResult:
    try:
        snaps_fd = os.open(
            "snapshots.git",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=run_dir_fd,
        )
    except OSError:
        raise SnapshotUnsafeError(
            "trusted snapshot store is missing or unsafe"
        ) from None
    try:
        snaps_info = os.fstat(snaps_fd)
        if not stat.S_ISDIR(snaps_info.st_mode) or snaps_info.st_uid != os.geteuid():
            raise SnapshotUnsafeError("trusted snapshot store ownership is invalid")
    finally:
        os.close(snaps_fd)

    snapshots_git = run_dir / "snapshots.git"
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
            "worktree",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=run_dir_fd,
        )
    except OSError:
        raise SnapshotUnsafeError("worker checkout is missing or unsafe") from None
    try:
        wt_info = os.fstat(wt_fd)
        if not stat.S_ISDIR(wt_info.st_mode) or wt_info.st_uid != os.geteuid():
            raise SnapshotUnsafeError("worker checkout ownership is invalid")
        wt_key = (wt_info.st_dev, wt_info.st_ino)
        _walk_worktree_validate(wt_fd, (), {wt_key}, [0])
        entries: list[tuple[str, str, str]] = []
        _walk_worktree_hash(
            wt_fd,
            (),
            {wt_key},
            entries,
            snapshots_git=snapshots_git,
            run_dir=run_dir,
            ceiling=ceiling,
        )
    except OSError:
        raise SnapshotUnsafeError("worker checkout could not be read safely") from None
    finally:
        os.close(wt_fd)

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

    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "update-ref",
        "refs/romper/snapshots/1",
        revision_sha,
        cwd=run_dir,
        ceiling=ceiling,
    )
    _run_git_bytes(
        "--git-dir",
        str(snapshots_git),
        "update-ref",
        "refs/romper/latest",
        revision_sha,
        cwd=run_dir,
        ceiling=ceiling,
    )
    return SnapshotResult(revision_sha=revision_sha, tree_sha=tree_sha)

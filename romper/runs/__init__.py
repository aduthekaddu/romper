"""Local-root run configuration and boundary checks."""

import os
import re
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

MAX_CONFIG_BYTES = 64 * 1024
REPO_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
RUN_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
SHA40_RE = re.compile(r"[0-9a-f]{40}")
RESERVED_LOCAL_DIRS = frozenset({"logs", "state"})


class RunError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        run_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.run_id = run_id


@dataclass(frozen=True)
class LocalRunsConfig:
    slug: str
    repo_path: Path


def valid_repo_slug(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(REPO_SLUG.fullmatch(value))
        and ".." not in value
    )


def valid_run_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(RUN_ID_RE.fullmatch(value))
        and ".." not in value
    )


def valid_sha40(value: object) -> bool:
    return isinstance(value, str) and bool(SHA40_RE.fullmatch(value))


def check_private_dir(fd: int, label: str = "directory") -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise OSError(f"{label} must be private and owned by this user")


def open_private_subdir(
    parent_fd: int,
    name: str,
    *,
    create: bool = False,
    exclusive: bool = False,
) -> int:
    if name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise OSError("unsafe directory component")
    check_private_dir(parent_fd)
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            if exclusive:
                raise
    dir_fd = os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=parent_fd,
    )
    try:
        check_private_dir(dir_fd)
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def _temp_roots() -> tuple[tuple[Path, Path], ...]:
    roots: list[tuple[Path, Path]] = []
    seen: set[tuple[Path, Path]] = set()
    for candidate in (Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")):
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved == Path("/") or not resolved.is_dir():
            continue
        pair = (candidate, resolved)
        if pair not in seen:
            seen.add(pair)
            roots.append(pair)
    return tuple(roots)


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


def _relative_under_root(
    path: Path, local_root: Path, resolved_root: Path
) -> tuple[str, ...] | None:
    if not path.is_absolute() or ".." in path.parts:
        return None
    for root in (resolved_root, local_root):
        if path.is_relative_to(root):
            parts = path.relative_to(root).parts
            if parts:
                return parts
    return None


def open_local_root(local_root: Path) -> tuple[int, Path]:
    if not local_root.is_absolute() or ".." in local_root.parts:
        raise RunError(
            "invalid_local_root",
            "local root must be an absolute path inside a temporary directory",
        )
    match: tuple[Path, tuple[str, ...]] | None = None
    for raw_base, resolved_base in _temp_roots():
        for base in (resolved_base, raw_base):
            if local_root.is_relative_to(base):
                rel = local_root.relative_to(base).parts
                if rel:
                    match = (resolved_base, rel)
                    break
        if match is not None:
            break
    if match is None:
        raise RunError(
            "invalid_local_root",
            "local root must be inside a user temporary directory",
        )
    resolved_base, rel_parts = match
    try:
        base_fd = os.open(resolved_base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            root_fd = _open_dir_chain(base_fd, rel_parts)
        finally:
            os.close(base_fd)
    except OSError:
        raise RunError(
            "invalid_local_root",
            "local root must be an existing symlink-free directory",
        ) from None
    try:
        info = os.fstat(root_fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise RunError(
                "invalid_local_root",
                "local root must be a private directory owned by this user",
            )
        return root_fd, resolved_base.joinpath(*rel_parts)
    except BaseException:
        os.close(root_fd)
        raise


def _read_local_toml(
    root_fd: int, local_root: Path, resolved_root: Path, config_path: Path
) -> dict:
    rel_parts = _relative_under_root(config_path, local_root, resolved_root)
    if rel_parts is None:
        raise RunError("invalid_config", "config must be inside the local root")
    try:
        parent_fd = _open_dir_chain(root_fd, rel_parts[:-1])
        try:
            cfg_fd = os.open(
                rel_parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent_fd,
            )
        finally:
            os.close(parent_fd)
    except OSError:
        raise RunError(
            "invalid_config",
            "config must be an existing symlink-free file inside the local root",
        ) from None
    try:
        info = os.fstat(cfg_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size > MAX_CONFIG_BYTES
        ):
            raise RunError(
                "invalid_config",
                "config must be a regular single-link file owned by this user",
            )
        with os.fdopen(cfg_fd, "rb") as handle:
            cfg_fd = -1
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except RunError:
        if cfg_fd >= 0:
            os.close(cfg_fd)
        raise
    except OSError:
        if cfg_fd >= 0:
            os.close(cfg_fd)
        raise RunError("invalid_config", "config could not be read") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise RunError("invalid_config", "config exceeds size limit")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise RunError("invalid_config", "config is not valid UTF-8 TOML") from None
    if not isinstance(data, dict):
        raise RunError("invalid_config", "config must be a TOML table")
    return data


def load_local_config(
    root_fd: int, local_root: Path, resolved_root: Path, config_path: Path
) -> LocalRunsConfig:
    data = _read_local_toml(root_fd, local_root, resolved_root, config_path)
    if set(data.keys()) != {"runs"}:
        raise RunError(
            "invalid_config", "local runs config may contain only the [runs] section"
        )
    runs = data["runs"]
    if not isinstance(runs, dict) or set(runs.keys()) != {"repos"}:
        raise RunError("invalid_config", "[runs] may contain only [runs.repos]")
    repos = runs["repos"]
    if not isinstance(repos, dict) or len(repos) != 1:
        raise RunError(
            "invalid_config",
            "[runs.repos] must declare exactly one approved scratch repository",
        )
    ((slug, repo_section),) = repos.items()
    if not valid_repo_slug(slug):
        raise RunError("invalid_config", "approved repository slug is invalid")
    if not isinstance(repo_section, dict) or set(repo_section.keys()) != {"path"}:
        raise RunError(
            "invalid_config",
            "approved repository config may contain only a local path",
        )
    raw_path = repo_section["path"]
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or raw_path != raw_path.strip()
        or raw_path.startswith(("-", "//"))
        or "://" in raw_path
        or any(ord(char) < 32 for char in raw_path)
    ):
        raise RunError(
            "invalid_config",
            "approved repository path must be a local absolute directory path",
        )
    repo_rel = _relative_under_root(Path(raw_path), local_root, resolved_root)
    if repo_rel is None or repo_rel[0] in RESERVED_LOCAL_DIRS:
        raise RunError(
            "invalid_config",
            "approved repository path must live inside the local root outside logs/ and state/",
        )
    try:
        repo_fd = _open_dir_chain(root_fd, repo_rel)
    except OSError:
        raise RunError(
            "invalid_config",
            "approved repository must be an existing symlink-free directory inside the local root",
        ) from None
    try:
        info = os.fstat(repo_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise RunError(
                "invalid_config",
                "approved repository must be a directory owned by this user",
            )
    finally:
        os.close(repo_fd)
    return LocalRunsConfig(slug=slug, repo_path=resolved_root.joinpath(*repo_rel))

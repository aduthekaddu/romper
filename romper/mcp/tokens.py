import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path

from romper.provision import host

NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
SCOPES = ("mcp", "usage-sync", "mcp,mcp:exec")
AUTH_SCOPES = frozenset({"mcp", "mcp:exec", "usage-sync"})
DIGEST = re.compile(r"[0-9a-f]{64}")


class Tokens:
    def __init__(self, directory: Path = host.SECRETS / "mcp-tokens"):
        self.directory = directory

    @contextmanager
    def _lock(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink():
            raise ValueError("token directory must not be a symbolic link")
        self.directory.chmod(0o700)
        fd = os.open(
            self.directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _path(self, name: str) -> Path:
        if not NAME.fullmatch(name):
            raise ValueError(
                "token name must contain letters, digits, underscores or hyphens"
            )
        return self.directory / f"{name}.sha256"

    def add(self, name: str, scope: str = "mcp") -> str:
        if scope not in SCOPES:
            raise ValueError("unsupported token scope")
        path = self._path(name)
        with self._lock():
            bearer = secrets.token_urlsafe(32)
            try:
                fd = os.open(
                    path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
                )
            except FileExistsError:
                raise ValueError("a token with that name already exists") from None
            try:
                with os.fdopen(fd, "w") as handle:
                    digest = hashlib.sha256(bearer.encode()).hexdigest()
                    saved = (
                        digest
                        if scope == "mcp"
                        else json.dumps({"sha256": digest, "scope": scope})
                    )
                    handle.write(saved + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return bearer

    def _read(self, path: Path) -> tuple[str, str] | None:
        if not NAME.fullmatch(path.stem):
            return None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "r") as handle:
                info = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                ):
                    return None
                saved = handle.read(257).strip()
        except (OSError, UnicodeError):
            return None
        saved_scope = "mcp"
        if saved.startswith("{"):
            try:
                record = json.loads(saved)
            except ValueError:
                return None
            if not isinstance(record, dict) or record.keys() != {"sha256", "scope"}:
                return None
            saved, saved_scope = record["sha256"], record["scope"]
        if (
            saved_scope not in SCOPES
            or not isinstance(saved, str)
            or not DIGEST.fullmatch(saved)
        ):
            return None
        return saved, saved_scope

    def authenticate(self, bearer: str, scope: str = "mcp") -> str | None:
        if scope not in AUTH_SCOPES or not bearer or len(bearer) > 256:
            return None
        digest = hashlib.sha256(bearer.encode()).hexdigest()
        for path in self.directory.glob("*.sha256"):
            record = self._read(path)
            if record is None:
                continue
            saved, saved_scope = record
            if scope in saved_scope.split(",") and hmac.compare_digest(saved, digest):
                return path.stem
        return None

    def revoke(self, name: str) -> bool:
        path = self._path(name)
        with self._lock():
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False

    def revoke_all(self) -> int:
        with self._lock():
            paths = [
                path
                for path in self.directory.glob("*.sha256")
                if (record := self._read(path)) is not None
                and "mcp" in record[1].split(",")
            ]
            for path in paths:
                path.unlink()
            return len(paths)

    def names(self) -> list[str]:
        return sorted(
            path.stem
            for path in self.directory.glob("*.sha256")
            if NAME.fullmatch(path.stem)
        )

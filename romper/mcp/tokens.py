import hmac
import json
import secrets
from pathlib import Path

from romper.provision import host
from romper.token_files import DIGEST, NAME, create, digest, locked, read_private

SCOPES = ("mcp", "usage-sync", "mcp,mcp:exec")
AUTH_SCOPES = frozenset({"mcp", "mcp:exec", "usage-sync"})


class Tokens:
    def __init__(self, directory: Path = host.SECRETS / "mcp-tokens"):
        self.directory = directory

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
        with locked(self.directory):
            bearer = secrets.token_urlsafe(32)
            saved = (
                digest(bearer)
                if scope == "mcp"
                else json.dumps({"sha256": digest(bearer), "scope": scope})
            )
            try:
                create(path, saved + "\n")
            except FileExistsError:
                raise ValueError("a token with that name already exists") from None
            return bearer

    def _read(self, path: Path) -> tuple[str, str] | None:
        if not NAME.fullmatch(path.stem):
            return None
        read = read_private(path, 257)
        if read is None:
            return None
        try:
            saved = read[1].decode().strip()
        except UnicodeError:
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
        wanted = digest(bearer)
        for path in self.directory.glob("*.sha256"):
            record = self._read(path)
            if record is None:
                continue
            saved, saved_scope = record
            if scope in saved_scope.split(",") and hmac.compare_digest(saved, wanted):
                return path.stem
        return None

    def revoke(self, name: str) -> bool:
        path = self._path(name)
        with locked(self.directory):
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False

    def revoke_all(self) -> int:
        with locked(self.directory):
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

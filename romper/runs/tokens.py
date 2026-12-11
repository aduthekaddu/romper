"""The run service's bearer tokens: one private JSON record per client.

A run token reaches the run service and nothing else. Its records live in
their own directory, in their own format, read by this reader alone, so an
MCP or usage-sync token never authenticates here and a run token never drives
the desktop. The bearer is shown once and never stored; a record holds its
SHA-256 digest, its scopes and the repositories it may reach.
"""

import hmac
import json
import os
import secrets
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from romper.runs import Caller, RunError, Transport, valid_repo_slug
from romper.token_files import DIGEST, NAME, create, digest, locked, read_private

# What an audit record and a replay key call a token's holder.
ACTOR_PREFIX = "token:"

# The five scopes a record may name. `romper/runs/authz.py` is the only other
# file that names one: it holds which action needs which.
SCOPE_READ = "runs:read"
SCOPE_CREATE = "runs:create"
SCOPE_STEER = "runs:steer"
SCOPE_STOP = "runs:stop"
# Reserved for Slice 4. It authorizes no action here, and is accepted so a
# token written today needs no migration then.
SCOPE_PUBLISH = "runs:publish"
SCOPES = frozenset({SCOPE_READ, SCOPE_CREATE, SCOPE_STEER, SCOPE_STOP, SCOPE_PUBLISH})
MAX_RECORD_BYTES = 4096
MAX_BEARER_LENGTH = 256
SUFFIX = ".json"
_KEYS = frozenset({"sha256", "scopes", "repos"})


@dataclass(frozen=True)
class Grant:
    """What one authenticated bearer may do. The digest, never the bearer,
    lets a long-lived reader check that the same token still holds."""

    name: str
    digest: str
    scopes: frozenset[str]
    repos: frozenset[str]

    def caller(self, transport: Transport) -> Caller:
        """Who this bearer is to a mutation: an actor that names the token, and
        the grant every action is judged against."""
        return Caller(
            actor=f"{ACTOR_PREFIX}{self.name}", transport=transport, grant=self
        )


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _canonical(values: object, valid: Callable[[object], bool]) -> bool:
    """A non-empty list of valid strings, sorted and without duplicates."""
    return (
        isinstance(values, list)
        and bool(values)
        and all(isinstance(value, str) and valid(value) for value in values)
        and values == sorted(set(values))
    )


def parse_record(name: str, raw: bytes) -> Grant | None:
    """The grant one record holds, or None for anything but exactly the three
    keys with a lower-case hex digest, known scopes and valid repo slugs."""
    try:
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.keys() != _KEYS:
        return None
    saved, scopes, repos = record["sha256"], record["scopes"], record["repos"]
    if (
        not isinstance(saved, str)
        or not DIGEST.fullmatch(saved)
        or not _canonical(scopes, SCOPES.__contains__)
        or not _canonical(repos, valid_repo_slug)
    ):
        return None
    return Grant(
        name=name, digest=saved, scopes=frozenset(scopes), repos=frozenset(repos)
    )


def _normalized(
    values: Iterable[str], valid: Callable[[object], bool], code: str, message: str
) -> list[str]:
    values = list(values)
    if not values or not all(valid(value) for value in values):
        raise RunError(code, message)
    return sorted(set(values))


class RunsTokens:
    """The records in one directory. Every call reads the files again, so a
    revoked or changed token takes effect on the next request."""

    def __init__(self, directory: Path):
        self.directory = directory

    def _path(self, name: str) -> Path:
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise RunError(
                "invalid_token_name",
                "token name must be 1 to 64 letters, digits, underscores or "
                "hyphens, starting with a letter or digit",
            )
        return self.directory / f"{name}{SUFFIX}"

    def add(self, name: str, scopes: Iterable[str], repos: Iterable[str]) -> str:
        """Write a new record and return its bearer, the only copy there is."""
        path = self._path(name)
        record = {
            "scopes": _normalized(
                scopes,
                SCOPES.__contains__,
                "invalid_scope",
                f"each scope must be one of {', '.join(sorted(SCOPES))}",
            ),
            "repos": _normalized(
                repos, valid_repo_slug, "repo_not_allowed", "repository is not allowed"
            ),
        }
        bearer = secrets.token_urlsafe(32)
        text = json.dumps({"sha256": digest(bearer), **record}) + "\n"
        # The reader refuses a record past this bound whole, and a bearer is
        # printed once, so a record that would authenticate nothing is refused
        # here instead of written and shown.
        if len(text.encode("utf-8")) > MAX_RECORD_BYTES:
            raise RunError(
                "token_too_large",
                f"a token record holds at most {MAX_RECORD_BYTES} bytes; name "
                "fewer repositories",
            )
        with locked(self.directory):
            try:
                create(path, text)
            except FileExistsError:
                raise RunError(
                    "token_exists", "a run token with that name already exists"
                ) from None
        return bearer

    def _read(self, path: Path) -> Grant | None:
        name = path.name.removesuffix(SUFFIX)
        if not path.name.endswith(SUFFIX) or not NAME.fullmatch(name):
            return None
        read = read_private(path, MAX_RECORD_BYTES + 1)
        if read is None:
            return None
        info, raw = read
        if info.st_nlink != 1 or len(raw) > MAX_RECORD_BYTES:
            return None
        return parse_record(name, raw)

    def read(self, name: str) -> Grant | None:
        """The grant one named record holds now, or None when it is gone or
        fails the rules. An open stream reads its own record this way on every
        pass, so a revoked or narrowed token reaches it within one tick."""
        return self._read(self._path(name))

    def grants(self) -> list[Grant]:
        """Every record that passes the rules, by name. A refused record is
        skipped and never stops another from being read."""
        return [
            grant
            for path in sorted(self.directory.glob(f"*{SUFFIX}"))
            if (grant := self._read(path)) is not None
        ]

    def authenticate(self, bearer: str) -> Grant | None:
        if not isinstance(bearer, str) or not bearer or len(bearer) > MAX_BEARER_LENGTH:
            return None
        wanted = digest(bearer)
        for grant in self.grants():
            if hmac.compare_digest(grant.digest, wanted):
                return grant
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
        """Remove every run token record, refused ones too. Nothing outside
        this directory, and so no MCP token, is touched."""
        with locked(self.directory):
            paths = [
                path
                for path in self.directory.iterdir()
                if path.name.endswith(SUFFIX)
                and NAME.fullmatch(path.name.removesuffix(SUFFIX))
                and not stat.S_ISDIR(os.lstat(path).st_mode)
            ]
            for path in paths:
                path.unlink()
            return len(paths)

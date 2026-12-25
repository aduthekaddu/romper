"""The run-only credential of one coding agent, held by root.

One file per agent, `/etc/romper/secrets/runs/<agent>.json`, in a directory
only root may reach, each file mode 0600. The value is typed at a prompt on
the host and stored nowhere else. A missing file reads as kind `none` with
generation 0.

Every write holds an exclusive lock on the directory's own descriptor, writes
the next generation to a new private file and renames it into place through
that descriptor, so the kind switches in one step and no write can follow a
path somebody redirected. Every read holds a shared lock on the same
descriptor, so a `clear` returns only after the reads in progress are done.

Every process that reads or writes a credential hardens itself first: no core
dump, and nothing another process of the same user can read out of it.
"""

import ctypes
import fcntl
import json
import os
import re
import resource
import secrets
import select
import stat
import sys
import termios
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from romper.runs import RunError, valid_repo_slug
from romper.runs.adapters.base import BoundData
from romper.runs.layout import RunsLayout

__all__ = [
    "Credential",
    "CredentialKind",
    "account_file",
    "check_agent",
    "check_store",
    "clear_credential",
    "credential_file",
    "filter_login_output",
    "handover",
    "harden_credential_process",
    "parse_credential_line",
    "parse_login_result",
    "read_credential",
    "read_secret",
    "set_account",
    "set_api_key",
    "whole_account",
]
# A stored credential is small: an API key, or the object Codex wrote. The
# record holds the kind and the generation beside it, so a write that would
# pass this bound is refused rather than stored where no reader takes it.
MAX_CREDENTIAL_BYTES = 64 * 1024
MAX_KEY_LENGTH = 4096
# How long a terminal is silent before a paste is over.
PASTE_QUIET_SECONDS = 0.5
# Bracketed paste: what asks a terminal to mark each paste, and the marks.
MARK_PASTES, MARK_NO_PASTES = "\x1b[?2004h", "\x1b[?2004l"
PASTE_BEGINS, PASTE_ENDS = b"\x1b[200~", b"\x1b[201~"
# The largest account file a login may hand back, and the most of a login's
# own output the operator is shown. Both are the same bound the wrapper
# inside the sandbox holds itself to.
MAX_AUTH_BYTES = 64 * 1024
MAX_LOGIN_OUTPUT_BYTES = 64 * 1024
# prctl(PR_SET_DUMPABLE, 0) from <linux/prctl.h>.
PR_SET_DUMPABLE = 4


class CredentialKind(StrEnum):
    """What a stored credential is. `none` is a credential that was cleared,
    which is also how a missing file reads."""

    API_KEY = "api_key"
    ACCOUNT = "account"
    NONE = "none"


@dataclass(frozen=True)
class Credential:
    """One agent's stored credential, as it was read or as it was just written.

    The value itself never leaves this module except on its way to a worker,
    so nothing that prints a credential prints more than `status`.
    """

    kind: CredentialKind
    generation: int
    key: str | None = None
    auth: dict[str, object] | None = None

    @property
    def status(self) -> str:
        """What `status` prints: the kind, or `absent` for no credential."""
        return "absent" if self.kind is CredentialKind.NONE else str(self.kind)


def harden_credential_process() -> None:
    """Keep a process that holds a credential out of a core dump and out of
    another process's reach.

    Called before the value is asked for, so it holds for the whole life of
    the process, and every worker it later starts inherits the hard core limit
    of 0, which apport receives as `-c 0`.
    """
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.restype = ctypes.c_int
    libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not clear the dumpable flag")


def check_agent(agent: str) -> str:
    """Validate a name before using it to address a credential file."""
    if not valid_repo_slug(agent):
        raise RunError("unknown_agent", "the run agent name is invalid")
    return agent


def _first_line(typed: bytes) -> bool:
    return bool(typed)


def whole_account(typed: bytes) -> bool:
    """Whether the lines typed so far are an account romper takes. Nothing else
    but the end key ends that prompt: a refusal at the first bad line would
    leave the rest of a paste to the operator's shell, which shows it."""
    try:
        parse_login_result(typed)
    except RunError:
        return False
    return True


def _read_typed(
    fd: int, keys: Sequence[bytes], whole: Callable[[bytes], bool]
) -> bytes:
    """What is typed, up to the line that makes it whole, where a paste the
    terminal marks counts as one line. The keys are the ones a terminal that
    does the editing itself takes on the line being typed: erase takes a
    character back, word erase a word, and kill the line. End ends the input on
    an empty line and does nothing on any other."""
    erase, word_erase, kill, end = keys
    typed = line = b""
    pasting = False
    while char := os.read(fd, 1):
        if pasting or char not in keys:
            line += char
            if line.endswith(PASTE_BEGINS):
                line, pasting = line.removesuffix(PASTE_BEGINS), True
            elif line.endswith(PASTE_ENDS):
                line, pasting = line.removesuffix(PASTE_ENDS), False
            if line.endswith(b"\n") and not pasting:
                typed, line = typed + line, b""
                if whole(typed):
                    break
        elif char == erase:
            line = line[:-1]
        elif char == word_erase:
            line = re.sub(rb"\w*\W*\Z", b"", line, count=1)
        elif char == kill:
            line = b""
        elif char == end and not line:
            break
    return typed + line


def _rest_of_paste(fd: int) -> bytes:
    """What still arrives until the terminal has been quiet for a moment. Left
    unread, it would go to the operator's shell, which shows it."""
    rest = b""
    while select.select([fd], [], [], PASTE_QUIET_SECONDS)[0]:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        rest += chunk
    return rest


def _read_terminal(fd: int, prompt: str, whole: Callable[[bytes], bool]) -> bytes:
    """What is typed at the prompt with no echo.

    A terminal keeps at most 4,095 characters of a line it edits and drops the
    rest without a word, so romper does the editing itself. Text that follows
    a whole input at once is part of the same paste, so it is kept for the
    parser to refuse. Text that follows the end key is not.
    """
    previous = termios.tcgetattr(fd)
    keys = [
        previous[6][key]
        for key in (termios.VERASE, termios.VWERASE, termios.VKILL, termios.VEOF)
    ]
    quiet = [*previous]
    quiet[3] &= ~(termios.ECHO | termios.ICANON)
    quiet[6] = [*previous[6]]
    quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
    try:
        # Echo is off first, so nothing typed ahead of the prompt is shown.
        termios.tcsetattr(fd, termios.TCSADRAIN, quiet)
        sys.stderr.write(f"{MARK_PASTES}{prompt}")
        sys.stderr.flush()
        try:
            typed = _read_typed(fd, keys, whole)
        finally:
            rest = _rest_of_paste(fd)
        return typed + rest if whole(typed) and rest.strip() else typed
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)
        sys.stderr.write(f"{MARK_NO_PASTES}\n")
        sys.stderr.flush()


def read_secret(prompt: str, *, whole: Callable[[bytes], bool] = _first_line) -> bytes:
    """What is typed at the prompt: one line, or as many as `whole` asks for.
    When stdin is not a terminal it is read as it comes, with no prompt, and no
    further than a credential can be long."""
    if sys.stdin.isatty():
        return _read_terminal(sys.stdin.fileno(), prompt, whole)
    typed = b""
    while line := sys.stdin.buffer.readline(MAX_AUTH_BYTES + 1):
        typed += line
        if whole(typed) or len(typed) > MAX_AUTH_BYTES:
            break
    return typed


def parse_credential_line(line: bytes) -> str:
    """The typed value, as one line of printable ASCII. A refusal says what
    the value must look like and never repeats what was typed."""
    key = line.removesuffix(b"\n").removesuffix(b"\r")
    if not 1 <= len(key) <= MAX_KEY_LENGTH or not all(
        33 <= char <= 126 for char in key
    ):
        raise RunError(
            "invalid_credential",
            f"a run credential must be one line of 1 to {MAX_KEY_LENGTH} "
            "printable ASCII characters with no space",
        )
    return key.decode("ascii")


def credential_file(agent: str) -> str:
    return f"{agent}.json"


def check_store(layout: RunsLayout) -> None:
    """Refuse an unsafe credential directory before anything is typed."""
    dir_fd = layout.open_secrets_dir(create=False)
    if dir_fd is not None:
        os.close(dir_fd)


def _refuse_unsafe(layout: RunsLayout, agent: str, cause: object) -> RunError:
    return RunError(
        "credential_store_unsafe",
        f"{layout.secrets_dir / credential_file(agent)} must be a private "
        f"single-link regular file owned by uid {layout.trusted_uid}: {cause}",
    )


def _read_stored(layout: RunsLayout, dir_fd: int, agent: str) -> Credential:
    """The credential this directory holds, parsed where it is read."""
    name = credential_file(agent)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return Credential(kind=CredentialKind.NONE, generation=0)
    except OSError as error:
        raise _refuse_unsafe(layout, agent, error) from None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != layout.trusted_uid
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size > MAX_CREDENTIAL_BYTES
        ):
            raise _refuse_unsafe(layout, agent, "it is not that file")
        raw = os.read(fd, MAX_CREDENTIAL_BYTES)
    finally:
        os.close(fd)
    return _parse_credential(raw)


def _parse_credential(raw: bytes) -> Credential:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        # A bad encoding, bad JSON and a number of more digits than Python
        # converts are each a ValueError (FC-4).
        raise RunError(
            "credential_unreadable", "the stored run credential is not valid JSON"
        ) from None
    if not isinstance(data, dict):
        raise RunError(
            "credential_unreadable", "the stored run credential is not a JSON object"
        )
    generation = data.get("generation")
    if (
        not isinstance(generation, int)
        or isinstance(generation, bool)
        or generation < 0
    ):
        raise RunError(
            "credential_unreadable",
            "the stored run credential has no whole-number generation",
        )
    kinds = {kind.value: kind for kind in CredentialKind}
    named = data.get("kind")
    # Looked up only once it is a name: a stored kind of another type would
    # raise where it is read rather than being refused.
    kind = kinds.get(named) if isinstance(named, str) else None
    if kind is CredentialKind.API_KEY and set(data) == {"kind", "key", "generation"}:
        key = data["key"]
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= MAX_KEY_LENGTH
            or not all(33 <= ord(char) <= 126 for char in key)
        ):
            raise RunError(
                "credential_unreadable",
                "the stored API key is not one line of printable ASCII",
            )
        return Credential(kind=kind, generation=generation, key=key)
    if kind is CredentialKind.ACCOUNT and set(data) == {"kind", "auth", "generation"}:
        auth = data["auth"]
        if not isinstance(auth, dict):
            raise RunError(
                "credential_unreadable", "the stored account login is not an object"
            )
        return Credential(kind=kind, generation=generation, auth=auth)
    if kind is CredentialKind.NONE and set(data) == {"kind", "generation"}:
        return Credential(kind=kind, generation=generation)
    raise RunError(
        "credential_unreadable",
        "the stored run credential names no kind this version can read",
    )


def _serialize(credential: Credential) -> bytes:
    record: dict[str, object] = {"kind": str(credential.kind)}
    if credential.kind is CredentialKind.API_KEY:
        record["key"] = credential.key
    elif credential.kind is CredentialKind.ACCOUNT:
        record["auth"] = credential.auth
    record["generation"] = credential.generation
    return (json.dumps(record) + "\n").encode("utf-8")


def _write_temp_credential(dir_fd: int, payload: bytes) -> str:
    """Write the next credential to a new private file in the directory this
    descriptor holds, and return its name. The name is random, so a crash
    leaves nothing a later write could adopt."""
    name = f".{secrets.token_hex(8)}.tmp"
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        # A write or a sync that failed leaves the value on disk under a name
        # nothing publishes, so it goes here rather than waiting for a sweep.
        _unlink_quietly(dir_fd, name)
        raise
    return name


def _unlink_quietly(dir_fd: int, name: str) -> None:
    """Remove one name in this directory, ignoring a name that is already
    gone: this runs on the way out of a failure and must not replace it."""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


def _sweep_temporaries(dir_fd: int) -> None:
    """Remove every temporary credential an earlier write left in this
    directory.

    Every write holds the exclusive lock this caller holds, so no temporary
    file here belongs to a write in flight. One left behind holds a credential
    nothing can reach through romper, and a `clear` that left it there would
    not have cleared much.
    """
    with os.scandir(dir_fd) as entries:
        names = [
            entry.name
            for entry in entries
            if entry.name.startswith(".")
            and entry.name.endswith(".tmp")
            and not entry.is_dir(follow_symlinks=False)
        ]
    for name in names:
        _unlink_quietly(dir_fd, name)


def _store(
    layout: RunsLayout,
    agent: str,
    kind: CredentialKind,
    key: str | None = None,
    auth: dict[str, object] | None = None,
    expect_generation: int | None = None,
) -> Credential:
    """Write the next generation of one agent's credential, under the lock.

    `expect_generation` makes the write conditional: a writer that read the
    credential before it started, a login, commits only while that is still
    what the host holds.
    """
    harden_credential_process()
    dir_fd = layout.open_secrets_dir(create=True)
    assert dir_fd is not None, "a created secrets directory is always opened"
    try:
        fcntl.flock(dir_fd, fcntl.LOCK_EX)
        _sweep_temporaries(dir_fd)
        current = _read_stored(layout, dir_fd, agent)
        if expect_generation is not None and current.generation != expect_generation:
            raise RunError(
                "credential_changed",
                f"the stored {agent} credential changed while this one was "
                "being made, so nothing was stored",
            )
        written = Credential(
            kind=kind, generation=current.generation + 1, key=key, auth=auth
        )
        payload = _serialize(written)
        if len(payload) > MAX_CREDENTIAL_BYTES:
            # The reader refuses a file past this bound, and every write reads
            # the current record first, so a record stored past it would leave
            # a store no command could set, clear or sign in to again.
            raise RunError(
                "credential_too_large",
                f"a stored {agent} credential is at most {MAX_CREDENTIAL_BYTES} "
                f"bytes and this one is {len(payload)}, so nothing was stored",
            )
        name = _write_temp_credential(dir_fd, payload)
        try:
            # The descriptor is the only way in, and this proves it is still
            # the directory the path names before the name is published.
            layout.verify_secrets_dir(dir_fd)
            os.rename(
                name,
                credential_file(agent),
                src_dir_fd=dir_fd,
                dst_dir_fd=dir_fd,
            )
        except BaseException:
            _unlink_quietly(dir_fd, name)
            raise
        os.fsync(dir_fd)
        return written
    finally:
        os.close(dir_fd)


@contextmanager
def handover(layout: RunsLayout, agent: str) -> Iterator[Credential]:
    """One agent's stored credential, with the shared lock held until the
    hand-off inside this context is over.

    A reader that gives the value to a process holds the lock from the read
    until that process has taken it, so a `clear` returns only once no launch
    and no probe can still hand over what it replaced. A `clear` that arrives
    meanwhile waits for this lock, at most as long as the hand-off's own
    deadline.
    """
    harden_credential_process()
    check_agent(agent)
    dir_fd = layout.open_secrets_dir(create=False)
    if dir_fd is None:
        yield Credential(kind=CredentialKind.NONE, generation=0)
        return
    try:
        fcntl.flock(dir_fd, fcntl.LOCK_SH)
        yield _read_stored(layout, dir_fd, agent)
    finally:
        os.close(dir_fd)


def read_credential(layout: RunsLayout, agent: str) -> Credential:
    """One agent's stored credential, read and let go of at once. A shared
    lock holds off a write while it is read."""
    with handover(layout, agent) as credential:
        return credential


def set_api_key(layout: RunsLayout, agent: str, key: str) -> Credential:
    """Store an API key as this agent's credential."""
    check_agent(agent)
    return _store(layout, agent, CredentialKind.API_KEY, key)


def set_account(
    layout: RunsLayout,
    agent: str,
    auth: dict[str, object],
    *,
    expect_generation: int,
) -> Credential:
    """Store an account login as this agent's credential, but only while the
    stored credential is still the generation the login started from.

    A `set` or a `clear` during the login wins: the login that was asked for
    the credential it replaced stores nothing and says so, so the last thing
    the operator asked for is what the host holds.
    """
    check_agent(agent)
    return _store(
        layout,
        agent,
        CredentialKind.ACCOUNT,
        auth=auth,
        expect_generation=expect_generation,
    )


def account_file(credential: Credential) -> bytes:
    """The bytes one agent's private Codex home starts with, for a stored
    account login. bubblewrap copies them in from a descriptor, so they reach
    the turn's tmpfs and no disk."""
    if credential.kind is not CredentialKind.ACCOUNT or credential.auth is None:
        raise RunError(
            "credential_missing", "no account login is stored for this agent"
        )
    return (json.dumps(credential.auth) + "\n").encode("utf-8")


def bound_files(
    credential: Credential, target: BoundData
) -> tuple[tuple[Path, bytes], ...]:
    """Give each declared mount its own JSON object."""
    if not target.additional_paths:
        return ((target.path, account_file(credential)),)
    if credential.kind is not CredentialKind.ACCOUNT or credential.auth is None:
        raise RunError(
            "credential_missing", "no account login is stored for this agent"
        )
    files = []
    for path in target.paths:
        name = path.relative_to(target.path.parent).as_posix()
        data = credential.auth.get(name)
        if not isinstance(data, dict):
            raise RunError(
                "credential_unreadable",
                "the stored account is missing a declared credential file",
            )
        files.append((path, (json.dumps(data) + "\n").encode("utf-8")))
    return tuple(files)


def parse_login_result(raw: bytes) -> dict[str, object]:
    """The account file a login handed back, parsed where it enters.

    It is what a `romper-run` process wrote, so nothing about it is trusted
    before this: the bound, the encoding, the JSON and the shape are all
    checked here, and a refusal never repeats what arrived.
    """
    if not raw:
        raise RunError("invalid_login", "the login handed back no account file at all")
    if len(raw) > MAX_AUTH_BYTES:
        raise RunError(
            "invalid_login",
            f"the login handed back more than {MAX_AUTH_BYTES} bytes, which no "
            "account file is",
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        # Nesting inside the byte bound exhausts the parser's own stack, and a
        # number of more digits than Python converts raises a plain ValueError.
        # Both are bad JSON for this purpose: a refusal, never a traceback.
        raise RunError("invalid_login", "the login handed back no valid JSON") from None
    if not isinstance(data, dict) or not data:
        raise RunError(
            "invalid_login",
            "the login handed back no JSON object with anything in it",
        )
    return data


def filter_login_output(raw: bytes) -> bytes:
    """What the operator is shown of a login's own output.

    A login prints the URL and the code the operator needs, from inside the
    sandbox, so its bytes reach a terminal. Every byte but printable ASCII,
    tab and newline is dropped, which leaves nothing that could move the
    cursor, clear the screen or hide what is being asked for.
    """
    return bytes(byte for byte in raw if byte in (9, 10) or 32 <= byte <= 126)


def clear_credential(layout: RunsLayout, agent: str) -> Credential:
    """Store kind `none`, so no later worker or probe receives the credential
    this replaces."""
    check_agent(agent)
    return _store(layout, agent, CredentialKind.NONE, None)

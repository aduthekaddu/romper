"""Where run data lives on disk, and who must own it.

Two modes, one object. A local root holds everything under one private
caller-owned directory. A host keeps its runs in `/var/lib/romper/runs`, which
is root-owned with group `romper-run` and mode 0710: the run account may pass
through it and through each run directory to the two directories its sandbox
mounts, and may do nothing else there (D8). No flag and no environment variable
picks a mode or a path. The CLI decides from whether `--local-root` names a
root, and builds a host layout from the defaults below.
"""

import errno
import fcntl
import os
import pwd
import stat
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NoReturn, Self

from romper.runs import (
    RunError,
    check_private_dir,
    open_local_root,
    open_private_subdir,
    open_validated_local_root,
    verify_local_root_path,
)

DATABASE = "runs.sqlite3"
AUDIT_FILE = "runs-audit.jsonl"
# The socket the run service accepts on. There is no port.
HTTP_SOCKET = "http.sock"
# Where romper recorded this host's Tailscale name when it set the host up.
# The run service reads the name; nothing in a run writes this file.
TAILNET_STATE = "tailscale.json"
# The usage ledger a run's turns are recorded in. On a host it is the ledger
# `romper usage` reads and writes, which the installer leaves root-owned with
# group `romper` and mode 0640. A local root keeps its own beside its runs, so
# a test reads the file its own runs wrote.
USAGE_DATABASE = "usage.sqlite3"
WORKTREE = "worktree"
HOME = "home"
SNAPSHOTS = "snapshots.git"
# Where a run's own files live, inside its run directory. It is the trusted
# user's private 0700 directory, like the snapshot store beside it, and it is
# never one of the two directories the run account is given: a worker has no
# path to a recording. `romper/runs/artifacts.py` owns what goes in it.
ARTIFACTS = "artifacts"
# Where those two directories appear inside the worker sandbox. A worker never
# learns the host path of anything, so these are the only run paths it sees.
WORKTREE_MOUNT = "/work"
HOME_MOUNT = "/home/run"
# The account a host run's worker runs as, and the group that may pass through
# the run directories. The installer creates it.
RUN_USER = "romper-run"
# The run account may search the runs directory and each run directory, and may
# do nothing else in either.
HOST_RUN_DIR_MODE = 0o710
# The two directories a worker writes. Nothing else of the host is in its reach.
WORKER_DIR_MODE = 0o700
# The installed sandbox copy: the trusted user owns it, the run group may run
# it, and no other account may read, write or run it (D2).
SANDBOX_BINARY_MODE = 0o750
# A worktree deeper than this is refused rather than walked.
MAX_WORKER_TREE_DEPTH = 64
# What a refusal tells the operator to do about a shared-write repository.
SHARED_WRITE_FIX = (
    "run chmod -R go-w on the repository and chmod go-w on its parent directories"
)

# One file per agent's run credential lives here, inside the private secrets
# directory the installer creates. Root alone may read or write either.
RUNS_SECRETS_DIR = "runs"

_STATE_DIR = "state"
_DAEMON_LOCK = "daemon.lock"
_WORKER_LOCK = "worker.lock"
_RUNS_DIR = "runs"
_LOGS_DIR = "logs"
_USAGE_DIR = "usage"
_TOKENS_DIR = "runs-tokens"
# The webhook signing key: one file, beside the other run secrets.
WEBHOOK_KEY = "runs-webhook.key"
_RESERVED_DIRS = frozenset({_LOGS_DIR, _STATE_DIR})
# The host's own places, each relative to the layout's root, so that Tier 1 can
# build the whole tree under a temporary directory. The installer creates all
# four; the daemon creates only the run directories inside the first.
_HOST_STATE_PARTS = ("var", "lib", "romper", _RUNS_DIR)
_HOST_USAGE_PARTS = ("var", "lib", "romper", _USAGE_DIR)
_HOST_LOGS_PARTS = ("var", "log", "romper")
_HOST_RUNTIME_PARTS = ("run", "romper-runs")
_HOST_SETTINGS_PARTS = ("etc", "romper", "romper.toml")
_HOST_TAILNET_PARTS = ("etc", "romper", TAILNET_STATE)
# Beside the MCP token directory, never inside it.
_HOST_TOKENS_PARTS = ("etc", "romper", "secrets", _TOKENS_DIR)
_HOST_WEBHOOK_KEY_PARTS = ("etc", "romper", "secrets", WEBHOOK_KEY)
# The bubblewrap copy B17 installs, and the cgroup tree a run scope lives in.
_HOST_SANDBOX_PARTS = ("opt", "romper", "libexec", "romper-run-bwrap")
_HOST_CGROUP_PARTS = ("sys", "fs", "cgroup")
# The only host directory a worker's sandbox mounts.
_USR_DIR = "usr"
_HOST_SECRETS_PARTS = ("etc", "romper", "secrets")
# The egress helper B16's run step installs, and the two commands and one file
# the worker egress plan is read from. A sandboxed worker's only way out is the
# helper, and the plan is what the loaded rules are checked against.
_HOST_EGRESS_HELPER_PARTS = ("usr", "bin", "slirp4netns")
_HOST_NFT_PARTS = ("usr", "sbin", "nft")
_HOST_IP_PARTS = ("usr", "sbin", "ip")
_HOST_RESOLV_CONF_PARTS = ("run", "systemd", "resolve", "resolv.conf")
# A real host's own paths, for help text, documentation, and the installer
# helpers that run before the host has a run state directory. Every other
# caller reads the path it uses from its own layout.
HOST_SECRETS_DIR = Path("/").joinpath(*_HOST_SECRETS_PARTS, RUNS_SECRETS_DIR)
HOST_SETTINGS = Path("/").joinpath(*_HOST_SETTINGS_PARTS)
HOST_TOKENS_DIR = Path("/").joinpath(*_HOST_TOKENS_PARTS)
HOST_HTTP_SOCKET = Path("/").joinpath(*_HOST_RUNTIME_PARTS, HTTP_SOCKET)
HOST_WEBHOOK_KEY = Path("/").joinpath(*_HOST_WEBHOOK_KEY_PARTS)
HOST_IP_BINARY = Path("/").joinpath(*_HOST_IP_PARTS)
HOST_NFT_BINARY = Path("/").joinpath(*_HOST_NFT_PARTS)
HOST_EGRESS_HELPER = Path("/").joinpath(*_HOST_EGRESS_HELPER_PARTS)
HOST_RESOLV_CONF = Path("/").joinpath(*_HOST_RESOLV_CONF_PARTS)


class RunsMode(Enum):
    """Whose run data this layout names: one caller's local root, or the host's.

    A worker's launch chain follows from it, so the launcher reads it too.
    """

    LOCAL = "local"
    HOST = "host"


def check_private_lock_file(fd: int, dir_fd: int, filename: str) -> None:
    """Refuse a lock that is not a private single-link file at filename."""
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise OSError("lock must be a private single-link regular file")
    entry = os.lstat(filename, dir_fd=dir_fd)
    if not stat.S_ISREG(entry.st_mode) or (entry.st_dev, entry.st_ino) != (
        info.st_dev,
        info.st_ino,
    ):
        raise OSError("lock path changed while opening")


def lock_is_held(fd: int) -> bool:
    """Whether another descriptor holds this lock. The probe is shared, so it
    never takes a lock an exclusive holder has."""
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


def _open_lock_file(dir_fd: int, name: str, *, create: bool) -> int:
    # Read only: a lock needs no write access, and a worker inherits the run's
    # lock descriptor, so a writable one would let it change a root-only file.
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT if create else 0),
        0o600,
        dir_fd=dir_fd,
    )
    try:
        check_private_lock_file(fd, dir_fd, name)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_dir(parent_fd: int, name: str) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)


def _safe_component(name: str) -> str:
    if name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise OSError(errno.EINVAL, "unsafe directory component")
    return name


def _open_host_root(root: Path, trusted_uid: int) -> int:
    """Open a host layout's root. Nothing above it is checked: on a host it is
    `/`, and a test root is a temporary directory the test itself owns."""
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise RunError(
            "store_unavailable", f"{root} must be an existing directory"
        ) from None
    try:
        info = os.fstat(root_fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != trusted_uid
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise RunError(
                "store_unavailable",
                f"{root} must be a directory owned by uid {trusted_uid} that "
                "group and others cannot write",
            )
        return root_fd
    except BaseException:
        os.close(root_fd)
        raise


def _worker_entries(dir_fd: int, path: Path) -> list[tuple[str, bool]]:
    """Every entry of a directory a worker is about to own: its name, and
    whether it is a directory. Only root has written here, and a fresh
    checkout holds regular files and directories alone, so anything else
    refuses the handover rather than being given away."""
    entries: list[tuple[str, bool]] = []
    with os.scandir(dir_fd) as scan:
        for entry in scan:
            if entry.is_dir(follow_symlinks=False):
                entries.append((entry.name, True))
            elif not entry.is_file(follow_symlinks=False):
                raise RunError(
                    "store_unavailable",
                    f"{path / entry.name} is neither a directory nor a regular "
                    "file, so it cannot be handed to the run account",
                )
            elif entry.stat(follow_symlinks=False).st_nlink != 1:
                # A second name for the same file, so giving this one away
                # would give away a file outside the run as well.
                raise RunError(
                    "store_unavailable",
                    f"{path / entry.name} is a hard link, so it cannot be "
                    "handed to the run account",
                )
            else:
                entries.append((entry.name, False))
    return entries


def _give_tree(dir_fd: int, path: Path, uid: int, gid: int, depth: int = 0) -> None:
    """Give one directory and everything under it to the run account, the
    contents before the directory that holds them.

    A directory the run account owns is a directory it can write, and only the
    directory above it keeps it out. So each directory is given away last, when
    nothing is left inside to plant a hard link beside.
    """
    if depth > MAX_WORKER_TREE_DEPTH:
        raise RunError(
            "store_unavailable", f"{path} is too deep to hand to the run account"
        )
    for name, is_dir in _worker_entries(dir_fd, path):
        if not is_dir:
            os.chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=False)
            continue
        child_fd = _open_dir(dir_fd, name)
        try:
            _give_tree(child_fd, path / name, uid, gid, depth + 1)
        finally:
            os.close(child_fd)
    os.fchown(dir_fd, uid, gid)


def _check_given_tree(
    dir_fd: int, path: Path, uid: int, gid: int, depth: int = 0
) -> None:
    """Prove the handover: the run account owns every entry, and no other
    account can write any of them. Read before a run is marked ready, so a
    crash can never leave a ready run with a worktree its worker cannot use
    and the recovery walker cannot read."""
    if depth > MAX_WORKER_TREE_DEPTH:
        raise RunError("store_unavailable", f"{path} is too deep to check")
    _check_given(os.fstat(dir_fd), path, uid, gid)
    for name, is_dir in _worker_entries(dir_fd, path):
        if not is_dir:
            _check_given(os.lstat(name, dir_fd=dir_fd), path / name, uid, gid)
            continue
        child_fd = _open_dir(dir_fd, name)
        try:
            _check_given_tree(child_fd, path / name, uid, gid, depth + 1)
        finally:
            os.close(child_fd)


def _check_given(info: os.stat_result, path: Path, uid: int, gid: int) -> None:
    if (
        info.st_uid != uid
        or info.st_gid != gid
        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise RunError(
            "store_unavailable",
            f"{path} must be owned by uid {uid} and gid {gid} after the "
            "handover, and writable by nobody else",
        )


def _walk_private_dirs(start_fd: int, parts: tuple[str, ...]) -> int:
    current_fd = os.dup(start_fd)
    try:
        for part in parts:
            next_fd = open_private_subdir(current_fd, part, create=False)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


@dataclass(frozen=True)
class RunsLayout:
    """The run root, a descriptor opened on it, and who owns run data.

    Every run path, and every owner and mode a run directory must have, comes
    from here. No other module builds a run path or decides an owner.
    """

    mode: RunsMode
    root: Path
    root_fd: int
    worker_uid: int
    trusted_uid: int
    run_gid: int | None = None
    run_user: str = ""

    def __post_init__(self) -> None:
        if (self.mode is RunsMode.HOST) != (self.run_gid is not None):
            raise ValueError("only a host layout has a run account")

    @classmethod
    def local(cls, root: Path) -> Self:
        root_fd, resolved_root = open_local_root(root)
        euid = os.geteuid()
        return cls(
            mode=RunsMode.LOCAL,
            root=resolved_root,
            root_fd=root_fd,
            worker_uid=euid,
            trusted_uid=euid,
        )

    @classmethod
    def host(
        cls,
        root: Path = Path("/"),
        trusted_uid: int = 0,
        run_user: str = RUN_USER,
    ) -> Self:
        """The host's own run paths. The CLI passes no arguments; a Tier 1 test
        passes a temporary root, its own uid and its own account name."""
        try:
            account = pwd.getpwnam(run_user)
        except KeyError:
            raise RunError(
                "sandbox_unavailable",
                f"the run account {run_user} does not exist, so a host run has "
                "no account to run as",
            ) from None
        if account.pw_uid == 0 or account.pw_gid == 0:
            # A worker runs as this account, inside the sandbox and, for the
            # snapshot walk, around it. With uid or gid 0 it would run with the
            # trusted user's own power instead (B19).
            raise RunError(
                "sandbox_unavailable",
                f"the run account {run_user} is root, so a host run has no "
                "account of its own to run as",
            )
        root_fd = _open_host_root(root, trusted_uid)
        try:
            layout = cls(
                mode=RunsMode.HOST,
                root=root,
                root_fd=root_fd,
                worker_uid=account.pw_uid,
                trusted_uid=trusted_uid,
                run_gid=account.pw_gid,
                run_user=run_user,
            )
            # D8 holds before anything is opened, created or written, so a host
            # whose runs directory is wrong keeps every byte it had.
            os.close(layout.open_state_dir(create=False))
            return layout
        except BaseException:
            os.close(root_fd)
            raise

    def close(self) -> None:
        """Release every descriptor this layout holds."""
        os.close(self.root_fd)

    @property
    def state_dir(self) -> Path:
        return (
            self.root.joinpath(*_HOST_STATE_PARTS)
            if self.mode is RunsMode.HOST
            else self.root / _STATE_DIR
        )

    @property
    def database(self) -> Path:
        return self.state_dir / DATABASE

    @property
    def usage_database(self) -> Path:
        """The usage ledger this root's turns are recorded in. Its own writer
        creates it and owns its mode; nothing here opens it."""
        return (
            self.root.joinpath(*_HOST_USAGE_PARTS, USAGE_DATABASE)
            if self.mode is RunsMode.HOST
            else self.root / _USAGE_DIR / USAGE_DATABASE
        )

    @property
    def settings(self) -> Path:
        """The file a host run command reads its [runs] section from."""
        return self.root.joinpath(*_HOST_SETTINGS_PARTS)

    @property
    def http_socket(self) -> Path:
        """The socket the run service listens on. A host keeps it in the
        service's runtime directory, which root alone can enter, so only root
        and the tailnet proxy reach it and no port is open for it. A local root
        keeps it in its state directory, which is the caller's own."""
        if self.mode is RunsMode.HOST:
            return self.root.joinpath(*_HOST_RUNTIME_PARTS, HTTP_SOCKET)
        return self.state_dir / HTTP_SOCKET

    @property
    def tailnet_state(self) -> Path:
        """The file romper recorded this host's Tailscale name in, when it set
        the host up. The run service reads it to learn the one name and port a
        tailnet client reaches it by; nothing here writes it, and a root whose
        host has no Tailscale name has no file. A local root keeps its own
        beside its state, so a test can say what name to answer for."""
        if self.mode is RunsMode.HOST:
            return self.root.joinpath(*_HOST_TAILNET_PARTS)
        return self.state_dir / TAILNET_STATE

    @property
    def tokens_dir(self) -> Path:
        """Where the run service's bearer token records live. A host keeps
        them with its other secrets; a local root keeps them in its state."""
        if self.mode is RunsMode.HOST:
            return self.root.joinpath(*_HOST_TOKENS_PARTS)
        return self.state_dir / _TOKENS_DIR

    @property
    def webhook_key(self) -> Path:
        """The key outgoing deliveries are signed with. A host keeps it with
        its other secrets, where root alone may read it; a local root keeps
        its own in its state directory. There is one key per root, because
        there is one destination per root."""
        if self.mode is RunsMode.HOST:
            return self.root.joinpath(*_HOST_WEBHOOK_KEY_PARTS)
        return self.state_dir / WEBHOOK_KEY

    @property
    def sandbox_binary(self) -> Path:
        """The bubblewrap copy a host worker runs inside (host mode only).
        Only this copy carries the AppArmor profile that lets it create a user
        namespace, and only root and the run account may run it."""
        return self.root.joinpath(*_HOST_SANDBOX_PARTS)

    @property
    def egress_helper(self) -> Path:
        """The helper that carries a host worker's traffic out of its own
        network namespace (host mode only). It runs as the run account, so
        every socket it opens is judged by the rules that judge the account."""
        return self.root.joinpath(*_HOST_EGRESS_HELPER_PARTS)

    @property
    def nft_binary(self) -> Path:
        """What the loaded firewall ruleset is read with (host mode only), so
        the plan a launch is checked against is the one the kernel holds."""
        return self.root.joinpath(*_HOST_NFT_PARTS)

    @property
    def ip_binary(self) -> Path:
        """What this host's own routes are read with (host mode only)."""
        return self.root.joinpath(*_HOST_IP_PARTS)

    @property
    def resolv_conf(self) -> Path:
        """The file this host's own resolvers are read from (host mode only).
        A worker never gets this file: its own is rendered from the plan."""
        return self.root.joinpath(*_HOST_RESOLV_CONF_PARTS)

    def check_sandbox_binary(self) -> None:
        """Prove the installed sandbox copy is the file D2 describes, before
        the trusted user runs it.

        The trusted user runs this binary twice for every host run, first to
        read its `--help` and then to start the chain, both times before the
        uid switch. So a copy, or any directory above it, that another account
        may write is a way to have that account's code run as the trusted user.
        """
        parts = _HOST_SANDBOX_PARTS
        try:
            parent_fd = self.open_dir_chain(self.root_fd, parts[:-1])
        except OSError as error:
            self._refuse_sandbox_binary(error)
        try:
            # O_NONBLOCK, because opening a FIFO or a device at this path
            # otherwise waits for the other end, and a check that waits never
            # starts the run and never fails it. The descriptor is read for
            # what it is, never for its bytes.
            fd = os.open(
                _safe_component(parts[-1]),
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent_fd,
            )
            try:
                info = os.fstat(fd)
                entry = os.lstat(parts[-1], dir_fd=parent_fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != self.trusted_uid
                    or info.st_gid != self.run_gid
                    or stat.S_IMODE(info.st_mode) != SANDBOX_BINARY_MODE
                    or (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino)
                ):
                    self._refuse_sandbox_binary(None)
            finally:
                os.close(fd)
        except OSError as error:
            self._refuse_sandbox_binary(error)
        finally:
            os.close(parent_fd)

    def _refuse_sandbox_binary(self, cause: object) -> NoReturn:
        raise RunError(
            "sandbox_unavailable",
            f"{self.sandbox_binary} must be a regular file owned by uid "
            f"{self.trusted_uid} with group {self.run_user} and mode "
            f"{oct(SANDBOX_BINARY_MODE)}, under directories only that user can "
            "write, so a host run has no sandbox it can trust. Run setup again."
            + (f": {cause}" if cause is not None else ""),
        )

    @property
    def cgroup_root(self) -> Path:
        """Where the host's cgroup tree is mounted (host mode only), so the
        scope helper can read a run scope's own `cgroup.events`."""
        return self.root.joinpath(*_HOST_CGROUP_PARTS)

    @property
    def usr_dir(self) -> Path:
        """The one host directory a worker's sandbox mounts (host mode only).
        The launcher reads it to refuse what it must not carry inside."""
        return self.root / _USR_DIR

    def host_path(self, absolute: Path) -> Path:
        """One of the host's own absolute paths, under this layout's root.

        Every path a run reads is rooted here, so Tier 1 can build the whole
        tree under a temporary directory; a host's own root is `/`, where this
        is the path itself. Readiness reads the app catalog and the program it
        installed through it.
        """
        return self.root.joinpath(*absolute.parts[1:])

    @property
    def secrets_dir(self) -> Path:
        """Where the host keeps one credential file per agent."""
        return self.root.joinpath(*_HOST_SECRETS_PARTS, RUNS_SECRETS_DIR)

    def open_secrets_dir(self, *, create: bool) -> int | None:
        """Open the directory that holds the run credentials.

        Only a host has one, and only its owner may reach it or the private
        secrets directory above it. Returns None when the directory does not
        exist yet and the caller is only reading, so a status reads as absent.
        Every other refusal is `credential_store_unsafe`, so a credential is
        never written through a path somebody else could have redirected.
        """
        if self.mode is not RunsMode.HOST:
            raise RunError(
                "credential_store_unsafe",
                "a local root holds no run credential; the host keeps each one "
                f"in {HOST_SECRETS_DIR}",
            )
        try:
            parent_fd = self.open_dir_chain(self.root_fd, _HOST_SECRETS_PARTS)
        except OSError as error:
            raise RunError("credential_store_unsafe", str(error)) from None
        try:
            # The private rule covers both directories: this one checks the
            # secrets directory above before it opens or creates its own.
            return open_private_subdir(parent_fd, RUNS_SECRETS_DIR, create=create)
        except OSError as error:
            if isinstance(error, FileNotFoundError) and not create:
                return None
            raise RunError(
                "credential_store_unsafe",
                f"{self.secrets_dir} must be a directory owned by uid "
                f"{self.trusted_uid} that nobody else can reach: {error}",
            ) from None
        finally:
            os.close(parent_fd)

    def verify_secrets_dir(self, dir_fd: int) -> None:
        """Prove this descriptor is still the directory its path names, by
        walking the root down to it again with the same rules."""
        expected = os.fstat(dir_fd)
        check_fd = self.open_secrets_dir(create=False)
        if check_fd is None:
            raise RunError(
                "credential_store_unsafe", f"{self.secrets_dir} is no longer there"
            )
        try:
            current = os.fstat(check_fd)
        finally:
            os.close(check_fd)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise RunError(
                "credential_store_unsafe",
                f"{self.secrets_dir} changed while the credential was written",
            )

    def open_tokens_dir(self, *, create: bool) -> int | None:
        """Open the directory that holds the run service's bearer token records.

        Only its owner may reach it or its parent directory. Returns None when
        the directory does not exist yet and the caller is only reading. Refuses
        with `invalid_local_root` when a local root itself moved or opened, and
        with `store_unavailable` for every other defect, so a token record is
        never read, written or removed through a directory somebody else could
        have redirected or opened.
        """
        self.verify_root()
        if self.mode is RunsMode.HOST:
            try:
                parent_fd = self.open_dir_chain(self.root_fd, _HOST_SECRETS_PARTS)
            except OSError as error:
                raise RunError("store_unavailable", str(error)) from None
        else:
            try:
                parent_fd = open_private_subdir(self.root_fd, _STATE_DIR, create=create)
            except FileNotFoundError:
                if not create:
                    return None
                raise RunError(
                    "store_unavailable", f"{self.state_dir} could not be created"
                ) from None
            except OSError as error:
                raise RunError(
                    "store_unavailable",
                    f"{self.state_dir} must be a private directory owned by uid "
                    f"{self.trusted_uid}: {error}",
                ) from None
        try:
            dir_fd = open_private_subdir(parent_fd, _TOKENS_DIR, create=create)
            try:
                if os.fstat(dir_fd).st_uid != self.trusted_uid:
                    raise OSError(f"directory must be owned by uid {self.trusted_uid}")
                return dir_fd
            except BaseException:
                os.close(dir_fd)
                raise
        except OSError as error:
            if isinstance(error, FileNotFoundError) and not create:
                return None
            raise RunError(
                "store_unavailable",
                f"{self.tokens_dir} must be a directory owned by uid "
                f"{self.trusted_uid} that nobody else can reach: {error}",
            ) from None
        finally:
            os.close(parent_fd)

    def verify_tokens_dir(self, dir_fd: int) -> None:
        """Prove this descriptor is still the directory its path names, by
        walking the root down to it again with the same rules."""
        expected = os.fstat(dir_fd)
        check_fd = self.open_tokens_dir(create=False)
        if check_fd is None:
            raise RunError("store_unavailable", f"{self.tokens_dir} is no longer there")
        try:
            current = os.fstat(check_fd)
        finally:
            os.close(check_fd)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise RunError(
                "store_unavailable",
                f"{self.tokens_dir} changed while the token store was locked",
            )

    @property
    def git_ceiling(self) -> Path:
        """The directory git may never walk above. A local root holds the
        approved repositories too; a host keeps only run data under this one."""
        return self.state_dir if self.mode is RunsMode.HOST else self.root

    @property
    def reserved_dirs(self) -> frozenset[str]:
        """Top-level names under the root that hold run data, not repositories.
        A host root is the whole filesystem, so it reserves no name."""
        return frozenset() if self.mode is RunsMode.HOST else _RESERVED_DIRS

    def run_dir(self, run_id: str) -> Path:
        if self.mode is RunsMode.HOST:
            return self.state_dir / run_id
        return self.state_dir / _RUNS_DIR / run_id

    def verify_root(self) -> None:
        if self.mode is RunsMode.LOCAL:
            verify_local_root_path(self.root_fd, self.root)
            return
        expected = os.fstat(self.root_fd)
        check_fd = _open_host_root(self.root, self.trusted_uid)
        try:
            current = os.fstat(check_fd)
        finally:
            os.close(check_fd)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise RunError("store_unavailable", f"{self.root} changed since opening")

    def reopen_root(self) -> int:
        """Open the root again by path, checking its ancestry."""
        if self.mode is RunsMode.HOST:
            return _open_host_root(self.root, self.trusted_uid)
        return open_validated_local_root(self.root)

    def open_dir_chain(
        self, start_fd: int, parts: tuple[str, ...], *, allow_shared_write: bool = False
    ) -> int:
        """Open each directory under the root in turn, refusing a symlink, a
        directory another user owns, and one that group or others can write.
        A refusal names the first directory that broke the rule and keeps the
        errno, so a missing directory still reads as missing.

        With allow_shared_write the write bits are not read. Only the audit
        directory's ancestors ask for that, because the distribution owns
        `/var/log` and gives its own log group write permission there. The
        audit directory itself must still be owned by the trusted user and
        private, which no other account can forge.
        """
        current_fd = os.dup(start_fd)
        current = self.root
        try:
            for part in parts:
                current = current / _safe_component(part)
                try:
                    next_fd = _open_dir(current_fd, part)
                except OSError as error:
                    raise OSError(
                        error.errno,
                        f"{current} must be an existing directory and no symlink",
                    ) from None
                try:
                    info = os.fstat(next_fd)
                    entry = os.lstat(part, dir_fd=current_fd)
                    if (
                        not stat.S_ISDIR(entry.st_mode)
                        or not stat.S_ISDIR(info.st_mode)
                        or info.st_uid != self.trusted_uid
                        or (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino)
                    ):
                        raise OSError(
                            errno.EPERM,
                            f"{current} must be a directory owned by uid "
                            f"{self.trusted_uid} and no symlink",
                        )
                    if not allow_shared_write and info.st_mode & (
                        stat.S_IWGRP | stat.S_IWOTH
                    ):
                        raise OSError(
                            errno.EPERM,
                            f"{current} is writable by group or others; "
                            f"{SHARED_WRITE_FIX}",
                        )
                except BaseException:
                    os.close(next_fd)
                    raise
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except BaseException:
            os.close(current_fd)
            raise

    def repo_rel_parts(self, path: Path) -> tuple[str, ...] | None:
        """Where an approved repository may live, as parts under the root, or
        None when it may not live there at all."""
        if (
            not path.is_absolute()
            or ".." in path.parts
            or not path.is_relative_to(self.root)
        ):
            return None
        parts = path.relative_to(self.root).parts
        if not parts or parts[0] in self.reserved_dirs:
            return None
        return parts

    def _refuse_run_dir(self, path: Path, cause: object = None) -> NoReturn:
        raise RunError(
            "store_unavailable",
            f"{path} must be a directory owned by uid {self.trusted_uid} with "
            f"group {self.run_user} and mode {oct(HOST_RUN_DIR_MODE)}"
            + (f": {cause}" if cause is not None else ""),
        )

    def _check_run_dir(self, fd: int, path: Path) -> None:
        """D8's rule for the host's runs directory and for each run directory
        inside it: the trusted user owns it, the run group may only search it."""
        info = os.fstat(fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != self.trusted_uid
            or info.st_gid != self.run_gid
            or stat.S_IMODE(info.st_mode) != HOST_RUN_DIR_MODE
        ):
            self._refuse_run_dir(path)

    def _open_checked_run_dir(self, parent_fd: int, name: str, path: Path) -> int:
        fd = _open_dir(parent_fd, name)
        try:
            self._check_run_dir(fd, path)
            info = os.fstat(fd)
            entry = os.lstat(name, dir_fd=parent_fd)
            if (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino):
                self._refuse_run_dir(path, "it changed while opening")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _open_host_state_dir(self) -> int:
        name = _HOST_STATE_PARTS[-1]
        try:
            parent_fd = self.open_dir_chain(self.root_fd, _HOST_STATE_PARTS[:-1])
        except OSError as error:
            self._refuse_run_dir(self.state_dir, error)
        try:
            try:
                return self._open_checked_run_dir(parent_fd, name, self.state_dir)
            except OSError as error:
                self._refuse_run_dir(self.state_dir, error)
        finally:
            os.close(parent_fd)

    def open_state_dir(self, *, create: bool) -> int:
        """Open the directory that holds the database and the run directories.
        A host never creates it: the installer does, and the owner, group and
        mode it must have are the daemon's proof that it is the right one."""
        if self.mode is RunsMode.HOST:
            return self._open_host_state_dir()
        return open_private_subdir(self.root_fd, _STATE_DIR, create=create)

    def open_logs_dir(self) -> int:
        """Open the directory that holds the audit log. It is private to its
        owner in both modes, and outside the run tree on a host."""
        if self.mode is RunsMode.HOST:
            logs_fd = self.open_dir_chain(
                self.root_fd, _HOST_LOGS_PARTS, allow_shared_write=True
            )
        else:
            check_private_dir(self.root_fd, "audit directory")
            try:
                os.mkdir(_LOGS_DIR, 0o700, dir_fd=self.root_fd)
            except FileExistsError:
                pass
            logs_fd = _open_dir(self.root_fd, _LOGS_DIR)
        try:
            check_private_dir(logs_fd, "audit directory")
            return logs_fd
        except BaseException:
            os.close(logs_fd)
            raise

    def open_service_dir(self, *, create: bool) -> int:
        """Open the directory that holds what one daemon owns while it serves:
        its lock and its listening socket.

        On a host that is the unit's runtime directory, which systemd creates
        private to root and removes on every stop, so a reboot leaves neither
        behind. A local root keeps both in its state directory, which is the
        caller's own. Either way the directory is private to its owner, so
        nobody else can reach the lock or the socket.
        """
        if self.mode is RunsMode.HOST:
            holder_fd = self.open_dir_chain(self.root_fd, _HOST_RUNTIME_PARTS)
            try:
                check_private_dir(holder_fd, "run service directory")
            except BaseException:
                os.close(holder_fd)
                raise
            return holder_fd
        return self.open_state_dir(create=create)

    def open_daemon_lock(self, *, create: bool) -> int:
        """Open the file the run daemon holds locked while it serves this
        root."""
        holder_fd = self.open_service_dir(create=create)
        try:
            return _open_lock_file(holder_fd, _DAEMON_LOCK, create=create)
        finally:
            os.close(holder_fd)

    def open_worker_lock(self, run_dir_fd: int, *, create: bool) -> int:
        """Open the file a run's worker holds locked, through a descriptor it
        inherits, while any worker process can still write to the run
        directory. A free lock is the proof that the worker is gone."""
        return _open_lock_file(run_dir_fd, _WORKER_LOCK, create=create)

    def _create_host_run_dir(self, state_fd: int, run_id: str) -> None:
        """Create one run directory. The service runs with UMask=0077, so the
        group and the mode are set on the open descriptor and never left to
        mkdir. B19 hands worktree and home to the run account."""
        os.mkdir(run_id, HOST_RUN_DIR_MODE, dir_fd=state_fd)
        fd = _open_dir(state_fd, run_id)
        try:
            os.fchown(fd, self.trusted_uid, self.run_gid if self.run_gid else 0)
            os.fchmod(fd, HOST_RUN_DIR_MODE)
        finally:
            os.close(fd)

    def open_run_dir(self, run_id: str, *, create: bool) -> int:
        """Open a run's directory. With create, the run directory must be new."""
        if self.mode is RunsMode.HOST:
            _safe_component(run_id)
            state_fd = self._open_host_state_dir()
            try:
                if create:
                    self._create_host_run_dir(state_fd, run_id)
                # A missing run directory still reads as missing: recovery asks
                # for runs whose worker may never have started.
                return self._open_checked_run_dir(
                    state_fd, run_id, self.run_dir(run_id)
                )
            finally:
                os.close(state_fd)
        state_fd = self.open_state_dir(create=create)
        try:
            runs_fd = open_private_subdir(state_fd, _RUNS_DIR, create=create)
        finally:
            os.close(state_fd)
        try:
            return open_private_subdir(runs_fd, run_id, create=create, exclusive=create)
        finally:
            os.close(runs_fd)

    def open_run_subdir(
        self, run_dir_fd: int, name: str, *, create: bool = False
    ) -> int:
        """Open one directory inside a run directory. Those stay private to
        their owner in both modes, so a run directory the run account may
        search still holds nothing that account can read."""
        if self.mode is RunsMode.LOCAL:
            return open_private_subdir(
                run_dir_fd, name, create=create, exclusive=create
            )
        _safe_component(name)
        if create:
            os.mkdir(name, 0o700, dir_fd=run_dir_fd)
        sub_fd = _open_dir(run_dir_fd, name)
        try:
            check_private_dir(sub_fd)
            info = os.fstat(sub_fd)
            entry = os.lstat(name, dir_fd=run_dir_fd)
            if not stat.S_ISDIR(entry.st_mode) or (entry.st_dev, entry.st_ino) != (
                info.st_dev,
                info.st_ino,
            ):
                raise OSError(errno.EPERM, "directory changed while opening")
            return sub_fd
        except BaseException:
            os.close(sub_fd)
            raise

    def give_worker_dirs(self, run_dir_fd: int, run_dir: Path) -> None:
        """Hand the two directories a worker writes to the run account, and
        prove the handover, before the run is marked ready.

        Only root has touched them at this point and no worker has run, so
        nothing inside can be a link or a special file. Everything else in the
        run directory stays root's: the snapshot store, the locks and the
        database are never in a worker's reach.
        """
        if self.mode is RunsMode.LOCAL:
            # The worker is the caller, so both directories are already its own.
            return
        for name in (WORKTREE, HOME):
            path = run_dir / name
            fd = self.open_run_subdir(run_dir_fd, name)
            try:
                _give_tree(fd, path, self.worker_uid, self.run_gid or 0)
                os.fchmod(fd, WORKER_DIR_MODE)
                _check_given_tree(fd, path, self.worker_uid, self.run_gid or 0)
                if stat.S_IMODE(os.fstat(fd).st_mode) != WORKER_DIR_MODE:
                    raise RunError(
                        "store_unavailable",
                        f"{path} must have mode {oct(WORKER_DIR_MODE)} after "
                        "the handover",
                    )
            finally:
                os.close(fd)

    def verify_run_dir(self, run_dir_fd: int, run_dir: Path) -> None:
        """Prove this descriptor is still the directory its path names, by
        walking the root down to it with each directory's own rule."""
        if (
            not run_dir.is_absolute()
            or ".." in run_dir.parts
            or not run_dir.is_relative_to(self.root)
            or not run_dir.relative_to(self.root).parts
        ):
            self._refuse_run_path(run_dir)
        rel_parts = run_dir.relative_to(self.root).parts
        # The whole path, not only its last part: another path that ends in the
        # same run id names a directory that is not this run's.
        if run_dir != self.run_dir(rel_parts[-1]):
            self._refuse_run_path(run_dir)
        try:
            expected = os.fstat(run_dir_fd)
        except OSError:
            self._refuse_run_path(run_dir, "descriptor is no longer valid")
        if self.mode is RunsMode.HOST:
            check_fd = self.open_run_dir(rel_parts[-1], create=False)
        else:
            ceiling_fd = self.reopen_root()
            try:
                check_fd = _walk_private_dirs(ceiling_fd, rel_parts)
            except OSError:
                raise RunError(
                    "invalid_local_root",
                    "run directory path could not be verified under local root",
                ) from None
            finally:
                os.close(ceiling_fd)
        try:
            actual = os.fstat(check_fd)
        finally:
            os.close(check_fd)
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            self._refuse_run_path(run_dir, "path changed since opening")

    def _refuse_run_path(self, run_dir: Path, cause: str | None = None) -> NoReturn:
        if self.mode is RunsMode.HOST:
            self._refuse_run_dir(run_dir, cause)
        raise RunError(
            "invalid_local_root",
            "run directory path is outside the local root"
            if cause is None
            else f"run directory {cause}",
        )

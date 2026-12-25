"""How a run's worker process starts.

Without a sandbox the worker runs as the caller, in its own process group, with
the run's directories where they live. With one it runs inside bubblewrap: its
own user, IPC, PID, network, UTS and cgroup namespaces, a read-only /usr, and
only two directories of the host, its own checkout and its own home, mounted
from descriptors the caller already holds. The sandbox's network namespace is
its own and starts empty, so no abstract socket, no loopback listener and no
address of the host is in a worker's reach. A path name socket needs no
network, so the one host directory the sandbox mounts is checked for sockets
before a host run starts.

A root that configures a way out gives the worker one: a helper beside the
sandbox carries its traffic, and a resolver file rendered in memory names who
answers. The helper runs as the worker's own account in the host's namespace,
so the firewall judges its sockets like any other of that account, and it is
attached before the worker can send a byte. Without that configuration a
worker still has no network at all.

Each worker's Codex home is a tmpfs of its own sandbox, so a credential and
whatever Codex writes beside it end with the sandbox. Only the thread rollouts
and the databases outlive the turn, in the run home, and bwrap links them into
place inside the sandbox, so a link a worker leaves there resolves in the
sandbox's own view. A credential reaches the home only as a file bwrap copies
from a memfd.

One builder owns the sandbox argv, because the worker and the host snapshot
walker must run inside the same sandbox.

A host worker runs further out: its own transient systemd scope, bound to the
run daemon's service, then setpriv down to the run account, then the profiled
bubblewrap copy. The whole chain is one process until bubblewrap execs the
worker, so the daemon holds one handle for it and the scope owns the tree.
"""

import contextlib
import hashlib
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from romper.runs import (
    COMMAND_FIELD_RE,
    DISPLAY_UNAVAILABLE,
    PROMPT_FILE_ARG,
    SESSION_ARG,
    RunError,
    SandboxConfig,
    scopes,
)
from romper.runs.adapters import CODEX_CREDENTIAL
from romper.runs.adapters.hermes import Runtime
from romper.runs.egress import HELPER_FLAGS, WorkerEgress
from romper.runs.layout import HOME_MOUNT, WORKTREE_MOUNT, RunsLayout, RunsMode

COMMAND_MOUNT = "/opt/romper-worker"
PROMPT_MOUNT = "/run/romper-prompt"
NDJSON_WRAPPER_MOUNT = "/opt/romper-ndjson-worker.py"
_NDJSON_WRAPPER = Path(__file__).resolve().with_name("_ndjson_worker.py")
MAX_COMMAND_BYTES = 1024 * 1024 * 1024
HASH_CHUNK_BYTES = 1024 * 1024
FIXTURE_MOUNT = "/opt/romper-fixture/codex_fixture.py"
WALKER_MOUNT = "/opt/romper-walker/walker.py"
LOGIN_MOUNT = "/opt/romper-login/codex_login.py"
# Where a worker reads its resolvers, and the certificate store it checks a
# public name against. The resolver file is rendered in memory and reaches no
# disk; the store is the host's own, read only.
# Neither directory is part of the writable set, so both are made read only.
ETC_MOUNT = "/etc"
RESOLV_CONF_MOUNT = f"{ETC_MOUNT}/resolv.conf"
SSL_DIR = f"{ETC_MOUNT}/ssl"
SSL_CERTS_DIR = f"{SSL_DIR}/certs"
# The launcher that attaches a worker's egress helper to its sandbox. It runs
# outside the sandbox, as the run account, so it is read from romper's own
# installed tree next to this module.
_NETNS_LAUNCHER = Path(__file__).resolve().with_name("_netns_launcher.py")
# The uid switch. setpriv runs as root, drops every supplementary group, sets
# the gid and then the uid, clears the inheritable capabilities and sets
# NO_NEW_PRIVS, which still allows the AppArmor transition out of unconfined.
SETPRIV = "/usr/bin/setpriv"
# What a host launch needs on its PATH beyond the absolute paths above.
HOST_LAUNCH_TOOLS = ("systemd-run", "systemctl")
HOST_LAUNCH_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
# The bundled scripts use the standard library alone, so they run under the
# interpreter that /usr carries. The caller's own interpreter, a uv tool
# virtual environment, is not mounted.
SANDBOX_PYTHON = "/usr/bin/python3"
# None is optional. Without --bind-fd a run's directories cannot be mounted
# from a descriptor, and without --unshare-net the worker would share the host
# network. The private Codex home needs a tmpfs with a mode, a file copied from
# a descriptor and a link, and a resolver file rendered in memory needs
# --ro-bind-data. --disable-userns prevents workers from creating user namespaces.
REQUIRED_SANDBOX_OPTIONS = (
    "--bind-fd",
    "--disable-userns",
    "--unshare-net",
    "--file",
    "--perms",
    "--symlink",
    "--ro-bind-data",
)
# The worker's private Codex home, and the two places in its run home that
# outlive the turn.
CODEX_HOME_MOUNT = str(CODEX_CREDENTIAL.path.parent)
CODEX_AUTH_FILE = str(CODEX_CREDENTIAL.path)
CODEX_AUTH_PERMS = format(CODEX_CREDENTIAL.mode, "04o")
# Where the run home's rollouts appear inside the sandbox, which is the
# path Codex writes them through.
CODEX_SESSIONS_MOUNT = f"{CODEX_HOME_MOUNT}/sessions"
CODEX_SESSIONS_DIR = f"{HOME_MOUNT}/codex-sessions"
CODEX_SQLITE_HOME = f"{HOME_MOUNT}/codex-state"
# Where the verified agent binary alone is bound, read only, for a readiness
# handshake, and what it is asked: the app-server protocol, no update check,
# and a credential store that keeps the key in its own memory and no file.
CODEX_BINARY_MOUNT = "/opt/codex/codex"
# The second executable the agent spawns to run an agent's commands, which it
# looks for beside its own binary. The app catalog installs it under this name
# next to the binary, and a sandbox that lets an agent run a command binds it
# next to the binary's own mount; without it the agent's code mode fails closed
# and a turn runs nothing at all (measured on HOST at C15's Tier 2A).
CODEX_CODE_MODE_HOST = "codex-code-mode-host"
CODEX_CODE_MODE_HOST_MOUNT = f"/opt/codex/{CODEX_CODE_MODE_HOST}"
CODEX_UPDATE_ARGS = ("-c", "check_for_update_on_startup=false")
CODEX_HANDSHAKE_ARGS = (
    *CODEX_UPDATE_ARGS,
    "-c",
    "cli_auth_credentials_store=ephemeral",
    "app-server",
)
# What an account handshake is asked instead: the credential is already a file
# in the private Codex home, so the agent reads its login from the file store.
CODEX_ACCOUNT_HANDSHAKE_ARGS = (
    *CODEX_UPDATE_ARGS,
    "-c",
    "cli_auth_credentials_store=file",
    "app-server",
)
# The device-code login, which writes its own account file into that home.
CODEX_LOGIN_ARGS = (
    *CODEX_UPDATE_ARGS,
    "-c",
    "cli_auth_credentials_store=file",
    "login",
    "--device-auth",
)
# The login wrapper, mounted read-only like the fixture. It hands the account
# file out on a pipe the caller created and named on its argv: the number is
# whatever `pass_fds` kept it at, and nothing inside the sandbox can redirect
# a descriptor it was handed.
_CODEX_LOGIN = Path(__file__).resolve().with_name("_codex_login.py")
# A sandbox that mounts /usr needs the usrmerge links as well, because the ELF
# interpreter of every /usr binary is named under /lib64.
USRMERGE_LINKS = ("/bin", "/sbin", "/lib", "/lib64", "/lib32", "/libx32")
# bubblewrap makes the sandbox root and its /dev itself, and a directory it
# makes belongs to the worker, which can widen any mode it was given. So both
# are remounted read only, after every other mount is in place: a remount
# reaches one mount alone, which leaves the five writable mounts writable and
# every directory bubblewrap made along the way read only.
SANDBOX_REMOUNTS = ("--remount-ro", "/dev", "--remount-ro", "/")
SANDBOX_ENV = {
    "HOME": HOME_MOUNT,
    "TMPDIR": "/tmp",
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
}
# Where a worker with a screen reaches X. The socket directory is inside the
# sandbox's own /tmp, which is a fresh tmpfs, so the single bound socket is the
# only one that exists in there. The cookie is its own mount, outside /tmp, so
# nothing the worker writes in /tmp can stand in for it.
X11_DIR = "/tmp/.X11-unix"
RUN_X_DIR = "/run/run-x"
XAUTHORITY_MOUNT = f"{RUN_X_DIR}/Xauthority"
# An X authority file holds one entry for one display. A larger file is not
# one romper's cookie helper wrote.
MAX_COOKIE_BYTES = 4096
HELP_TIMEOUT_SECONDS = 10.0
# A /usr with more entries than this is refused rather than walked.
MAX_SANDBOX_MOUNT_ENTRIES = 4_000_000


def check_sandbox_available(sandbox: SandboxConfig) -> None:
    """Refuse a sandbox binary that cannot do what a run needs, before the
    daemon claims anything. Ubuntu backported --bind-fd into bubblewrap 0.9.0;
    an older build would leave no safe way to mount a run's directories."""
    try:
        help_run = subprocess.run(
            [str(sandbox.bwrap), "--help"],
            capture_output=True,
            env={},
            timeout=HELP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise RunError(
            "sandbox_unavailable",
            f"the run sandbox binary {sandbox.bwrap} could not be run",
        ) from None
    # Each help line names one option first. A whole name is matched, because
    # --file is a prefix of --file-label.
    text = (help_run.stdout + help_run.stderr).decode("utf-8", "replace")
    listed = {
        line.split()[0] for line in text.splitlines() if line.lstrip().startswith("--")
    }
    missing = [option for option in REQUIRED_SANDBOX_OPTIONS if option not in listed]
    if missing:
        raise RunError(
            "sandbox_unavailable",
            f"the run sandbox binary {sandbox.bwrap} does not support "
            f"{' and '.join(missing)}",
        )


@dataclass(frozen=True)
class WorkerLaunch:
    """The sandbox one worker runs inside, and, on a host, the scope that owns
    it and the account it drops to. A local root with no `[runs.sandbox]` has
    no launch at all: its worker runs as the caller in its own process group.

    A readiness probe on a host drops to the run account with no scope of its
    own, because it owns no run, writes nothing that outlives it, and dies
    with the command that asked for it."""

    bwrap: Path
    scope: scopes.ScopeRecord | None = None
    run_ids: tuple[int, int] | None = None
    egress: WorkerEgress | None = None

    def __post_init__(self) -> None:
        if self.scope is not None and self.run_ids is None:
            raise ValueError("only a host launch has a scope and a run account")


def local_launch(
    sandbox: SandboxConfig | None, egress: WorkerEgress | None = None
) -> WorkerLaunch | None:
    if sandbox is None:
        return None
    return WorkerLaunch(bwrap=sandbox.bwrap, egress=egress)


def host_launch(
    layout: RunsLayout,
    scope: scopes.ScopeRecord,
    egress: WorkerEgress | None = None,
) -> WorkerLaunch:
    return WorkerLaunch(
        bwrap=layout.sandbox_binary,
        scope=scope,
        run_ids=run_ids(layout),
        egress=egress,
    )


def run_ids(layout: RunsLayout) -> tuple[int, int]:
    """The run account's user and group id, as the layout resolved them once.
    The uid switch takes numbers, so no name is looked up a second time: a
    `romper-run` group whose id differed from the account's primary group
    would leave the worker unable to reach the directories it was given."""
    if layout.run_gid is None:
        raise ValueError("only a host layout has a run account")
    return (layout.worker_uid, layout.run_gid)


def check_worker_launch(layout: RunsLayout) -> None:
    """Refuse a run whose worker this launcher cannot start, before anything is
    materialized, so the run settles failed with nothing to clean up. A local
    run starts its worker here, with or without a sandbox. A host run needs the
    installed sandbox copy, the uid switch and systemd."""
    if layout.mode is RunsMode.LOCAL:
        return
    # The trusted executable first: the two runs of the binary below happen as
    # the trusted user, before the uid switch.
    layout.check_sandbox_binary()
    check_sandbox_available(SandboxConfig(bwrap=layout.sandbox_binary))
    check_sandbox_mounts(layout)
    if not os.access(SETPRIV, os.X_OK):
        raise RunError(
            "sandbox_unavailable",
            f"{SETPRIV} is missing, so a host worker cannot drop to the run "
            f"account {layout.run_user}",
        )
    missing = [tool for tool in HOST_LAUNCH_TOOLS if shutil.which(tool) is None]
    if missing:
        raise RunError(
            "sandbox_unavailable",
            f"{' and '.join(missing)} is missing, so a host worker has no scope "
            "of its own to run in",
        )


def check_sandbox_mounts(layout: RunsLayout) -> None:
    """Refuse the one host directory the sandbox mounts while it holds a path
    name socket.

    `/usr` is the whole of the host inside a worker's sandbox: everything else
    it sees is its own two directories, a fresh `/proc`, `/dev` and `/tmp`.
    A path name socket in there is a host endpoint the worker can reach, which
    `--unshare-net` does not stop, because the abstract namespace belongs to
    the network namespace and a path name socket does not. A read-only mount
    does not stop it either: `connect` asks the socket's own permissions.

    Only the trusted user can write under `/usr`, so the walk happens once per
    launch and not again while the worker runs. It is the mitigation this slice
    carries, not a proof: a socket a host service creates after the walk is
    reachable until the run ends (issue #74).

    Every error refuses as well. A directory this walk cannot list or read an
    entry of is a directory that may hold a socket, and walking past it would
    mount the one tree the worker shares with the host unchecked.
    """
    path = layout.usr_dir
    found = _first_socket(path)
    if found is not None:
        raise RunError(
            "sandbox_unavailable",
            f"{found} is a socket under {path}, which every worker sandbox "
            "mounts, so a run worker could reach a host service through it. "
            "Remove it, then start the run daemon again.",
        )


def _first_socket(root: Path) -> Path | None:
    """The first path name socket under this directory, or None. It follows no
    symbolic link and reads a directory entry's type, so a tree of regular
    files and directories costs one pass and no stat call. Anything it cannot
    read refuses the launch."""
    pending = [root]
    seen = 0
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as scan:
                entries = list(scan)
        except OSError as error:
            raise _unchecked_mount(root, current, error) from None
        for entry in entries:
            seen += 1
            if seen > MAX_SANDBOX_MOUNT_ENTRIES:
                raise RunError(
                    "sandbox_unavailable",
                    f"{root} holds more than {MAX_SANDBOX_MOUNT_ENTRIES} "
                    "entries, so a run worker's mounts cannot be checked",
                )
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.is_symlink() or entry.is_file(follow_symlinks=False):
                    continue
                elif stat.S_ISSOCK(entry.stat(follow_symlinks=False).st_mode):
                    return Path(entry.path)
            except OSError as error:
                raise _unchecked_mount(root, Path(entry.path), error) from None
    return None


def _unchecked_mount(root: Path, path: Path, cause: OSError) -> RunError:
    """The refusal for a part of the mounted tree this walk cannot read."""
    return RunError(
        "sandbox_unavailable",
        f"{path} cannot be read ({cause.strerror}), so romper cannot tell "
        f"whether {root}, which every worker sandbox mounts, holds a socket a "
        "run worker could reach a host service through. Make it readable by "
        "the run daemon, then start the run again.",
    )


def setpriv_argv(ids: tuple[int, int]) -> list[str]:
    """The uid switch between the scope and the sandbox."""
    uid, gid = ids
    return [
        SETPRIV,
        f"--reuid={uid}",
        f"--regid={gid}",
        "--clear-groups",
        "--inh-caps=-all",
        "--no-new-privs",
        "--",
    ]


def sandbox_argv(bwrap: Path) -> list[str]:
    """The argv every sandboxed process shares, up to its own mounts."""
    argv = [
        str(bwrap),
        "--unshare-user",
        "--disable-userns",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
    ]
    for name, value in SANDBOX_ENV.items():
        argv += ["--setenv", name, value]
    argv += ["--ro-bind", "/usr", "/usr"]
    for link in USRMERGE_LINKS:
        if os.path.islink(link):
            argv += ["--symlink", os.readlink(link), link]
    # /dev/shm is a plain directory inside the /dev bubblewrap makes, so the
    # remount below would leave it read only and a worker's ordinary programs
    # with no POSIX shared memory. A tmpfs of its own keeps it writable,
    # because a remount reaches one mount alone.
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm"]
    argv += ["--tmpfs", "/tmp"]
    return argv


@dataclass(frozen=True)
class DisplayLease:
    """One run's display, while it holds it: the number, the generation its
    record was written with, the two descriptors the acquire checked, the
    paths they were opened from, and the invocation the display's unit started
    with.

    The descriptors are what a launch uses, because a path is checked once and
    opened again: a unit replaced between the check and the launch would
    otherwise hand the worker whatever answered to those two names. The paths
    stay for what a message or a recorder names. `socket_fd` is `O_PATH` (a
    socket cannot be opened for reading) and `authority_fd` is open for
    reading; a lease that binds nothing, as a recorder's is, carries neither.

    It lives in the daemon's memory and is passed to a launch. No adapter and
    no worker learns anything about the display but `DISPLAY` and the two
    mounts; the generation and the invocation are what let a teardown stop the
    display this run was given and no other. The run that took the lease
    closes it.
    """

    display: int
    generation: str
    socket: Path
    authority: Path
    invocation_id: str
    socket_fd: int | None = None
    authority_fd: int | None = None

    def close(self) -> None:
        """Give up the two descriptors. A lease is closed once, by the run
        that took it, after its display is released."""
        for fd in (self.socket_fd, self.authority_fd):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)

    def _bound(self) -> tuple[int, int]:
        if self.socket_fd is None or self.authority_fd is None:
            raise RunError(
                DISPLAY_UNAVAILABLE,
                "a worker's display is bound from the descriptors its own "
                "unit was checked by",
            )
        return self.socket_fd, self.authority_fd


def display_argv(lease: DisplayLease, cookie_fd: int) -> list[str]:
    """What a worker with a screen sees of X, and nothing more: the one socket
    of its own display, bound inside the fresh `/tmp` every sandbox already
    has, and the one cookie for it, read-only.

    `/tmp/.X11-unix` inside the sandbox is made here and holds exactly one
    entry, so no path to a sibling's `X<M>` exists at all. The abstract address
    every X server also binds belongs to the network namespace, and
    `--unshare-net` gives the worker its own, so the abstract namespace it
    reaches holds nothing (3B measured this; Decision 18). That is why
    `DISPLAY=:<N>` is enough: the X client libraries try the abstract address
    first and fall back to this path.

    The socket is bound from the descriptor the acquire checked, through this
    process's own `/proc`, so bubblewrap mounts that one socket however its
    path answers by now.
    """
    socket_fd, _ = lease._bound()
    number = lease.display
    socket_mount = f"{X11_DIR}/X{number}"
    return [
        "--dir",
        X11_DIR,
        "--bind",
        f"/proc/self/fd/{socket_fd}",
        socket_mount,
        "--ro-bind-data",
        str(cookie_fd),
        XAUTHORITY_MOUNT,
        "--setenv",
        "DISPLAY",
        f":{number}",
        "--setenv",
        "XAUTHORITY",
        XAUTHORITY_MOUNT,
    ]


def display_cookie_fd(lease: DisplayLease) -> int:
    """A descriptor holding this display's cookie, for the read-only mount.

    The bytes are read from the descriptor the acquire opened on the
    authority file the display's own unit wrote, never from its path again,
    and they reach no disk of romper's: bubblewrap copies them into the
    sandbox's tmpfs and closes the descriptor before it execs, so the worker
    holds the file and nothing else.
    """
    _, authority_fd = lease._bound()
    try:
        cookie = os.pread(authority_fd, MAX_COOKIE_BYTES + 1, 0)
    except OSError:
        raise RunError(
            DISPLAY_UNAVAILABLE, "a display cookie could not be read"
        ) from None
    if not cookie or len(cookie) > MAX_COOKIE_BYTES:
        raise RunError(DISPLAY_UNAVAILABLE, "a display cookie is not one romper wrote")
    return _memfd_holding(cookie, "romper-run-xauth")


def _leased_fds(display: "DisplayLease | None") -> tuple[int, ...]:
    """The descriptors a launch with a screen inherits from its lease. Only
    the socket is mounted from one: the cookie travels as a memfd of its own
    bytes, as every credential does."""
    if display is None:
        return ()
    socket_fd, _ = display._bound()
    return (socket_fd,)


def netns_argv(egress: WorkerEgress, keep_fds: Sequence[int]) -> list[str]:
    """The launcher that attaches a worker's way out, and what it starts the
    helper with. It spawns bubblewrap itself, so every descriptor the sandbox
    mounts from has to travel through it by name."""
    argv = [
        SANDBOX_PYTHON,
        "-I",
        "-B",
        str(_NETNS_LAUNCHER),
        "--helper",
        str(egress.helper),
    ]
    for flag in HELPER_FLAGS:
        argv += ["--helper-flag", flag]
    for fd in keep_fds:
        argv += ["--keep-fd", str(fd)]
    return [*argv, "--"]


@dataclass(frozen=True)
class CommandLaunch:
    program: int | Runtime
    arguments: tuple[str, ...]
    session: str
    prompt_fd: int | None
    interrupt_fd: int | None
    credentials: tuple[tuple[Path, int], ...]
    prompt_stdin: bool = False

    @property
    def fds(self) -> tuple[int, ...]:
        return (
            *(
                fd
                for fd in (self.program, self.prompt_fd, self.interrupt_fd)
                if isinstance(fd, int)
            ),
            *(fd for _, fd in self.credentials),
        )


def worker_argv(
    launch: WorkerLaunch,
    *,
    script: Path | None = None,
    worktree_fd: int,
    home_fd: int,
    auth_fd: int | None = None,
    resolv_fd: int | None = None,
    binary: Path | None = None,
    code_mode_host: Path | None = None,
    display: DisplayLease | None = None,
    cookie_fd: int | None = None,
    keep_fds: Sequence[int] = (),
    launch_command: CommandLaunch | None = None,
) -> list[str]:
    """How one sandboxed worker runs. Its checkout and its home are mounted
    from descriptors the caller already holds, and the bundled fixture is
    mounted read-only; nothing else of the host is in its reach. Its Codex
    home is a tmpfs, with a credential copied in from `auth_fd` when the
    launch carries one. A host launch wraps the same sandbox in its own scope
    and drops to the run account first.

    A launch with a way out mounts its resolver file from `resolv_fd` and the
    host's certificate store read-only, and runs inside the netns launcher,
    which starts the helper. `keep_fds` names the descriptors the worker
    inherits that no mount names, the run's worker lock, because that launcher
    spawns bubblewrap and would otherwise close them.

    With `code_mode_host` the second executable the agent spawns to run a
    command is mounted read only beside the agent's own binary, where the
    agent looks for it."""
    if launch_command is not None:
        program = launch_command.program
        if isinstance(program, int):
            entry = COMMAND_MOUNT
            executable = ["--ro-bind", f"/proc/self/fd/{program}", entry]
        else:
            entry = str(program.sandbox_tree / program.binary.relative_to(program.tree))
            executable = ["--ro-bind", str(program.tree), str(program.sandbox_tree)]
        if launch_command.prompt_fd is not None:
            executable += [
                "--ro-bind-data",
                str(launch_command.prompt_fd),
                PROMPT_MOUNT,
            ]
        for path, credential_fd in launch_command.credentials:
            executable += ["--ro-bind-data", str(credential_fd), str(path)]
        fields = {PROMPT_FILE_ARG: PROMPT_MOUNT, SESSION_ARG: launch_command.session}
        command = [
            entry,
            *(
                COMMAND_FIELD_RE.sub(lambda match: fields[match[0]], arg)
                for arg in launch_command.arguments
            ),
        ]
        if launch_command.interrupt_fd is not None:
            executable += ["--ro-bind", str(_NDJSON_WRAPPER), NDJSON_WRAPPER_MOUNT]
            command = [
                SANDBOX_PYTHON,
                "-I",
                "-B",
                NDJSON_WRAPPER_MOUNT,
                str(launch_command.interrupt_fd),
                str(keep_fds[0]),
                PROMPT_MOUNT if launch_command.prompt_stdin else "",
                *command,
            ]
    elif binary is None:
        assert script is not None
        executable = ["--ro-bind", str(script), FIXTURE_MOUNT]
        command = [SANDBOX_PYTHON, "-I", "-B", FIXTURE_MOUNT]
    else:
        executable = ["--ro-bind", str(binary), CODEX_BINARY_MOUNT]
        args = CODEX_HANDSHAKE_ARGS if auth_fd is None else CODEX_ACCOUNT_HANDSHAKE_ARGS
        command = [CODEX_BINARY_MOUNT, *args]
    inner = sandbox_argv(launch.bwrap)
    if launch_command is None:
        inner += [
            "--setenv",
            "CODEX_HOME",
            CODEX_HOME_MOUNT,
            "--setenv",
            "CODEX_SQLITE_HOME",
            CODEX_SQLITE_HOME,
        ]
    inner += [
        "--bind-fd",
        str(worktree_fd),
        WORKTREE_MOUNT,
        "--bind-fd",
        str(home_fd),
        HOME_MOUNT,
        *executable,
    ]
    if launch_command is None:
        inner += [
            "--perms",
            "0700",
            "--tmpfs",
            CODEX_HOME_MOUNT,
            "--dir",
            CODEX_SESSIONS_DIR,
            "--symlink",
            CODEX_SESSIONS_DIR,
            CODEX_SESSIONS_MOUNT,
        ]
    if code_mode_host is not None:
        inner += ["--ro-bind", str(code_mode_host), CODEX_CODE_MODE_HOST_MOUNT]
    if auth_fd is not None:
        inner += ["--perms", CODEX_AUTH_PERMS, "--file", str(auth_fd), CODEX_AUTH_FILE]
    if display is not None:
        if cookie_fd is None:
            raise RunError(
                DISPLAY_UNAVAILABLE,
                "a worker with a screen needs the cookie of the display it was given",
            )
        inner += display_argv(display, cookie_fd)
    if launch.egress is not None:
        if resolv_fd is None:
            raise RunError(
                "egress_unavailable",
                "a worker with a way out needs the resolver file its way out "
                "was rendered with",
            )
        # The two mounts below are under /etc, so bubblewrap needs that
        # directory and the one the certificates are under. Both are the
        # worker's own, because bubblewrap made them, so the /etc that holds
        # them is remounted read only once its two mounts are in place. That
        # remount is the whole guard: a mode would leave them the worker's to
        # widen, and once /etc is read only no mode can be widened at all.
        inner += [
            "--tmpfs",
            ETC_MOUNT,
            "--dir",
            SSL_DIR,
            "--ro-bind-data",
            str(resolv_fd),
            RESOLV_CONF_MOUNT,
            "--ro-bind",
            SSL_CERTS_DIR,
            SSL_CERTS_DIR,
            "--remount-ro",
            ETC_MOUNT,
        ]
    inner += [
        *SANDBOX_REMOUNTS,
        "--chdir",
        WORKTREE_MOUNT,
        "--",
        *command,
    ]
    if launch.egress is not None:
        mounted = [worktree_fd, home_fd, auth_fd, resolv_fd, cookie_fd]
        if display is not None:
            # The socket is bound from this descriptor, so the helper that
            # spawns bubblewrap has to keep it too.
            mounted.append(display.socket_fd)
        if launch_command is not None:
            mounted.extend(launch_command.fds)
        inner = [
            *netns_argv(
                launch.egress,
                [*(fd for fd in mounted if fd is not None), *keep_fds],
            ),
            *inner,
        ]
    if launch.scope is None or launch.run_ids is None:
        return inner
    return scopes.launch_argv(launch.scope, [*setpriv_argv(launch.run_ids), *inner])


def _agent_sandbox_argv(
    launch: WorkerLaunch,
    *,
    binary: Path,
    auth_fd: int | None,
    resolv_fd: int | None,
    code_mode_host: Path | None = None,
    mounts: Sequence[str] = (),
) -> list[str]:
    """The sandbox the pinned agent binary runs in with no run of its own:
    a readiness handshake or a login.

    Its home and its Codex home are both tmpfs of its own sandbox, so
    everything the agent writes ends with the process and nothing needs
    removing. It has no scope and no run directory. With `auth_fd` the Codex
    home starts with the stored account login, copied in from a descriptor.
    With a way out it mounts the resolver file its plan was rendered into and
    the host's certificate store, read only, under an `/etc` of its own.

    With `code_mode_host` the second executable the agent spawns to run a
    command is mounted read only beside the binary, where the agent looks for
    it.

    `mounts` is what the caller adds of its own, placed before the remounts
    that close what bubblewrap made: a mount after them would need a directory
    under a read-only root.
    """
    argv = [
        *sandbox_argv(launch.bwrap),
        "--setenv",
        "CODEX_HOME",
        CODEX_HOME_MOUNT,
        "--setenv",
        "CODEX_SQLITE_HOME",
        CODEX_SQLITE_HOME,
        "--tmpfs",
        HOME_MOUNT,
        "--dir",
        CODEX_SESSIONS_DIR,
        "--perms",
        "0700",
        "--tmpfs",
        CODEX_HOME_MOUNT,
        "--symlink",
        CODEX_SESSIONS_DIR,
        CODEX_SESSIONS_MOUNT,
        "--ro-bind",
        str(binary),
        CODEX_BINARY_MOUNT,
    ]
    if code_mode_host is not None:
        argv += ["--ro-bind", str(code_mode_host), CODEX_CODE_MODE_HOST_MOUNT]
    if auth_fd is not None:
        argv += ["--perms", CODEX_AUTH_PERMS, "--file", str(auth_fd), CODEX_AUTH_FILE]
    if resolv_fd is not None:
        argv += [
            "--tmpfs",
            ETC_MOUNT,
            "--dir",
            SSL_DIR,
            "--ro-bind-data",
            str(resolv_fd),
            RESOLV_CONF_MOUNT,
            "--ro-bind",
            SSL_CERTS_DIR,
            SSL_CERTS_DIR,
            "--remount-ro",
            ETC_MOUNT,
        ]
    return argv + [*mounts, *SANDBOX_REMOUNTS, "--chdir", HOME_MOUNT]


def probe_argv(
    launch: WorkerLaunch,
    *,
    binary: Path,
    auth_fd: int | None = None,
    resolv_fd: int | None = None,
    code_mode_host: Path | None = None,
) -> list[str]:
    """How a readiness handshake runs: the pinned agent binary, inside the
    same sandbox a worker gets, with no run directory of its own.

    With an account login it reads the credential from the file store; with an
    API key the key reaches it over stdin and its store keeps nothing.

    A launch with a way out runs inside the netns launcher and mounts the
    resolver file its plan was rendered into, like a login; one without has no
    network but its own empty one, so a start-up fetch of the agent's fails
    inside.
    """
    argv = [
        *_agent_sandbox_argv(
            launch,
            binary=binary,
            auth_fd=auth_fd,
            resolv_fd=resolv_fd,
            code_mode_host=code_mode_host,
        ),
        "--",
        CODEX_BINARY_MOUNT,
        *(CODEX_HANDSHAKE_ARGS if auth_fd is None else CODEX_ACCOUNT_HANDSHAKE_ARGS),
    ]
    if launch.egress is not None:
        if resolv_fd is None:
            raise RunError(
                "egress_unavailable",
                "a handshake with a way out needs the resolver file its way "
                "out was rendered with",
            )
        kept = [fd for fd in (auth_fd, resolv_fd) if fd is not None]
        argv = [*netns_argv(launch.egress, kept), *argv]
    if launch.run_ids is None:
        return argv
    return [*setpriv_argv(launch.run_ids), *argv]


def login_argv(
    launch: WorkerLaunch,
    *,
    binary: Path,
    result_fd: int,
    resolv_fd: int | None = None,
) -> list[str]:
    """How a device-code login runs: the pinned agent binary under romper's
    own login wrapper, inside the same sandbox, with a way out.

    A login is the one agent process that has to reach the provider, so it
    gets the worker's egress helper and resolver. It writes its account file
    into the private Codex home, a tmpfs that ends with the sandbox, and the
    wrapper hands that file out on `result_fd`, a pipe the caller created.
    """
    argv = [
        *_agent_sandbox_argv(
            launch,
            binary=binary,
            auth_fd=None,
            resolv_fd=resolv_fd,
            mounts=("--ro-bind", str(_CODEX_LOGIN), LOGIN_MOUNT),
        ),
        "--",
        SANDBOX_PYTHON,
        "-I",
        "-B",
        LOGIN_MOUNT,
        "--auth-file",
        CODEX_AUTH_FILE,
        "--result-fd",
        str(result_fd),
        "--",
        CODEX_BINARY_MOUNT,
        *CODEX_LOGIN_ARGS,
    ]
    if launch.egress is not None:
        if resolv_fd is None:
            raise RunError(
                "egress_unavailable",
                "a login with a way out needs the resolver file its way out "
                "was rendered with",
            )
        argv = [*netns_argv(launch.egress, [resolv_fd, result_fd]), *argv]
    if launch.run_ids is None:
        return argv
    return [*setpriv_argv(launch.run_ids), *argv]


def start_probe(
    launch: WorkerLaunch,
    *,
    binary: Path,
    auth_file: bytes | None = None,
    code_mode_host: Path | None = None,
) -> subprocess.Popen[bytes]:
    """Start the pinned agent binary for a readiness handshake, in its own
    process group, so the caller can end the whole sandbox at once.

    `auth_file` is the stored account login. bubblewrap copies it from a memfd
    into the private Codex home's tmpfs and closes the memfd before it execs,
    so the agent holds the file and no descriptor, and nothing of it reaches a
    disk. A launch with a way out gets its resolver file the same way.
    """
    opened: list[int] = []
    try:
        auth_fd = None
        if auth_file is not None:
            auth_fd = _memfd_holding(auth_file, "romper-auth")
            opened.append(auth_fd)
        resolv_fd = None
        if launch.egress is not None:
            resolv_fd = _memfd_holding(launch.egress.resolv_conf, "romper-probe-resolv")
            opened.append(resolv_fd)
        return _popen(
            probe_argv(
                launch,
                binary=binary,
                auth_fd=auth_fd,
                resolv_fd=resolv_fd,
                code_mode_host=code_mode_host,
            ),
            cwd=None,
            env={},
            pass_fds=tuple(opened),
        )
    finally:
        for fd in opened:
            os.close(fd)


def start_login(
    launch: WorkerLaunch, *, binary: Path
) -> tuple[subprocess.Popen[bytes], int]:
    """Start a device-code login, in its own session, with two pipes the
    caller owns: its whole output on stdout, and the account file it ends with
    on the descriptor its argv names.

    The login gets no terminal. Its stdin is `/dev/null`, its output is a
    pipe, the sandbox is started in a session of its own, and bubblewrap's
    `--new-session` leaves it no controlling terminal to open, so nothing
    inside it can read a keystroke or write to the operator's terminal.

    The read end of the result pipe comes back beside the process; the caller
    closes it.
    """
    opened: list[int] = []
    result_read, result_write = os.pipe()
    opened.append(result_write)
    try:
        resolv_fd = None
        if launch.egress is not None:
            resolv_fd = _memfd_holding(launch.egress.resolv_conf, "romper-login-resolv")
            opened.append(resolv_fd)
        argv = login_argv(
            launch, binary=binary, result_fd=result_write, resolv_fd=resolv_fd
        )
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env={},
                pass_fds=tuple(opened),
            )
        except OSError:
            raise RunError("worker_failed", "could not start the agent login") from None
    except BaseException:
        os.close(result_read)
        raise
    finally:
        for fd in opened:
            os.close(fd)
    return proc, result_read


def walker_argv(
    layout: RunsLayout,
    *,
    script: Path,
    worktree: Path,
    worktree_fd: int,
    limits: list[str],
) -> list[str]:
    """How the snapshot walker runs. A host runs it in the same sandbox as the
    worker, as the run account, with the checkout mounted read-only and no
    scope of its own: it is a child of the daemon and dies with it."""
    if layout.mode is RunsMode.LOCAL:
        return [
            sys.executable,
            "-I",
            "-B",
            str(script),
            "--root",
            str(worktree),
            *limits,
        ]
    return [
        *setpriv_argv(run_ids(layout)),
        *sandbox_argv(layout.sandbox_binary),
        "--ro-bind-fd",
        str(worktree_fd),
        WORKTREE_MOUNT,
        "--ro-bind",
        str(script),
        WALKER_MOUNT,
        *SANDBOX_REMOUNTS,
        "--chdir",
        WORKTREE_MOUNT,
        "--",
        SANDBOX_PYTHON,
        "-I",
        "-B",
        WALKER_MOUNT,
        "--root",
        WORKTREE_MOUNT,
        *limits,
    ]


def _open_worker_dir(path: Path) -> int:
    """A descriptor for one directory the sandbox mounts. bubblewrap checks
    each mount against the descriptor's device and inode, so nothing can swap
    the directory between this open and the mount."""
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise RunError(
            "worker_failed", "a worker directory could not be opened"
        ) from None


def _popen(
    argv: list[str],
    *,
    cwd: Path | None,
    env: dict[str, str],
    pass_fds: tuple[int, ...],
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=pass_fds,
        )
    except OSError:
        raise RunError("worker_failed", "could not launch worker") from None


def _memfd_holding(content: bytes, name: str) -> int:
    """A memfd that holds these bytes, read from its start. It has no path,
    so the bytes reach no disk."""
    fd = os.memfd_create(name, os.MFD_CLOEXEC)
    try:
        view = memoryview(content)
        while view:
            view = view[os.write(fd, view) :]
        os.lseek(fd, 0, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return fd


def pinned_digest(fd: int, *, byte_limit: int) -> str:
    """Hash at most the limit, and read one extra byte to detect growth."""
    digest = hashlib.sha256()
    remaining = byte_limit
    while chunk := os.read(fd, min(HASH_CHUNK_BYTES, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise RunError("binary_mismatch", "the pinned file exceeds its byte limit")
        digest.update(chunk)
    return digest.hexdigest()


def open_command(path: Path, digest: str, trusted_uid: int) -> int:
    """Return the checked descriptor so the sandbox mounts the same file."""
    if not path.is_absolute():
        raise RunError("binary_mismatch", "the worker command must be absolute")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:
        raise RunError(
            "binary_mismatch", "the worker command cannot be opened"
        ) from None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != trusted_uid
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or not info.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            or info.st_size > MAX_COMMAND_BYTES
        ):
            raise RunError(
                "binary_mismatch", "the worker command is not a trusted executable"
            )
        checked = pinned_digest(fd, byte_limit=MAX_COMMAND_BYTES)
        if checked != digest:
            raise RunError(
                "binary_mismatch", "the worker command does not match its digest"
            )
        return fd
    except BaseException:
        os.close(fd)
        raise


def start_worker(
    *,
    script: Path | None = None,
    worktree: Path,
    home_dir: Path,
    lock_fd: int,
    sandbox: WorkerLaunch | None,
    auth_file: bytes | None = None,
    binary: Path | None = None,
    code_mode_host: Path | None = None,
    display: DisplayLease | None = None,
    launch_command: CommandLaunch | None = None,
) -> subprocess.Popen[bytes]:
    """Start the worker in its own process group, holding the run's
    worker lock through an inherited descriptor, so the lock stays taken while
    any process of that group can still write to the run.

    bubblewrap closes the descriptors it mounts from before it execs, so the
    worker keeps the lock descriptor and nothing else of the host. On a host
    the descriptors travel through systemd-run and setpriv first, and
    bubblewrap resolves each one inside its new user namespace, which is why
    the run account needs search permission on the run directories (D8).

    `auth_file` is the credential file the worker's Codex home starts with.
    bubblewrap copies it from a memfd into the home's tmpfs and closes the
    memfd before it execs, so the worker holds the file and no descriptor.
    Without a sandbox there is no such home, so a credential is refused.
    """
    if sandbox is None:
        if auth_file is not None or binary is not None or launch_command is not None:
            raise RunError(
                "sandbox_unavailable",
                "a pinned worker or credential requires the run sandbox",
            )
        if display is not None:
            raise RunError(
                "sandbox_unavailable",
                "a display reaches a worker only inside the run sandbox",
            )
        assert script is not None
        return _popen(
            [sys.executable, "-I", "-B", str(script)],
            cwd=worktree,
            env={
                "HOME": str(home_dir),
                "TMPDIR": str(home_dir),
                "PATH": "/usr/bin:/bin",
                "LC_ALL": "C",
            },
            pass_fds=(lock_fd,),
        )
    opened: list[int] = []
    try:
        worktree_fd = _open_worker_dir(worktree)
        opened.append(worktree_fd)
        home_fd = _open_worker_dir(home_dir)
        opened.append(home_fd)
        auth_fd = None
        if auth_file is not None:
            auth_fd = _memfd_holding(auth_file, "romper-codex-auth")
            opened.append(auth_fd)
        cookie_fd = None
        if display is not None:
            cookie_fd = display_cookie_fd(display)
            opened.append(cookie_fd)
        resolv_fd = None
        if sandbox.egress is not None:
            resolv_fd = _memfd_holding(
                sandbox.egress.resolv_conf, "romper-worker-resolv"
            )
            opened.append(resolv_fd)
        inherited = () if launch_command is None else launch_command.fds
        return _popen(
            worker_argv(
                sandbox,
                script=script,
                worktree_fd=worktree_fd,
                home_fd=home_fd,
                auth_fd=auth_fd,
                resolv_fd=resolv_fd,
                binary=binary,
                code_mode_host=code_mode_host,
                display=display,
                cookie_fd=cookie_fd,
                keep_fds=(lock_fd,),
                launch_command=launch_command,
            ),
            cwd=None,
            env={} if sandbox.scope is None else dict(HOST_LAUNCH_ENV),
            # The lease's own descriptor travels with the launch and is not
            # one of `opened`: it belongs to the run, which closes it when its
            # display is released.
            pass_fds=(lock_fd, *opened, *inherited, *_leased_fds(display)),
        )
    finally:
        for fd in opened:
            os.close(fd)

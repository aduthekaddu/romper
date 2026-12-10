"""How a run's worker process starts.

Without a sandbox the worker runs as the caller, in its own process group, with
the run's directories where they live. With one it runs inside bubblewrap: its
own user, IPC, PID, network, UTS and cgroup namespaces, a read-only /usr, and
only two directories of the host, its own checkout and its own home, mounted
from descriptors the caller already holds. The sandbox has no network at all
in 3B, so no abstract socket, no loopback listener and no address of the host
is in a worker's reach.

One builder owns the sandbox argv, because the worker and the host snapshot
walker must run inside the same sandbox.

A host worker runs further out: its own transient systemd scope, bound to the
run daemon's service, then setpriv down to the run account, then the profiled
bubblewrap copy. The whole chain is one process until bubblewrap execs the
worker, so the daemon holds one handle for it and the scope owns the tree.
"""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from romper.runs import RunError, SandboxConfig, scopes
from romper.runs.layout import HOME_MOUNT, WORKTREE_MOUNT, RunsLayout, RunsMode

FIXTURE_MOUNT = "/opt/romper-fixture/codex_fixture.py"
WALKER_MOUNT = "/opt/romper-walker/walker.py"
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
# Without these two a run's directories cannot be mounted from a descriptor,
# and the worker would share the host network, so neither is optional.
REQUIRED_SANDBOX_OPTIONS = ("--bind-fd", "--unshare-net")
# A sandbox that mounts /usr needs the usrmerge links as well, because the ELF
# interpreter of every /usr binary is named under /lib64.
USRMERGE_LINKS = ("/bin", "/sbin", "/lib", "/lib64", "/lib32", "/libx32")
SANDBOX_ENV = {
    "HOME": HOME_MOUNT,
    "TMPDIR": "/tmp",
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
}
HELP_TIMEOUT_SECONDS = 10.0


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
    listed = help_run.stdout + help_run.stderr
    missing = [
        option
        for option in REQUIRED_SANDBOX_OPTIONS
        if option.encode("utf-8") not in listed
    ]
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
    no launch at all: its worker runs as the caller in its own process group."""

    bwrap: Path
    scope: scopes.ScopeRecord | None = None
    run_user: str = ""

    def __post_init__(self) -> None:
        if (self.scope is None) != (self.run_user == ""):
            raise ValueError("only a host launch has a scope and a run account")


def local_launch(sandbox: SandboxConfig | None) -> WorkerLaunch | None:
    return None if sandbox is None else WorkerLaunch(bwrap=sandbox.bwrap)


def host_launch(layout: RunsLayout, scope: scopes.ScopeRecord) -> WorkerLaunch:
    return WorkerLaunch(
        bwrap=layout.sandbox_binary, scope=scope, run_user=layout.run_user
    )


def check_worker_launch(layout: RunsLayout) -> None:
    """Refuse a run whose worker this launcher cannot start, before anything is
    materialized, so the run settles failed with nothing to clean up. A local
    run starts its worker here, with or without a sandbox. A host run needs the
    installed sandbox copy, the uid switch and systemd."""
    if layout.mode is RunsMode.LOCAL:
        return
    binary = layout.sandbox_binary
    if not binary.is_file() or binary.is_symlink():
        raise RunError(
            "sandbox_unavailable",
            f"the run sandbox {binary} is missing, so a host run has no sandbox "
            "to start. Run setup again.",
        )
    check_sandbox_available(SandboxConfig(bwrap=binary))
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


def setpriv_argv(run_user: str) -> list[str]:
    """The uid switch between the scope and the sandbox."""
    return [
        SETPRIV,
        f"--reuid={run_user}",
        f"--regid={run_user}",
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
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    return argv


def worker_argv(
    launch: WorkerLaunch, *, script: Path, worktree_fd: int, home_fd: int
) -> list[str]:
    """How one sandboxed worker runs. Its checkout and its home are mounted
    from descriptors the caller already holds, and the bundled fixture is
    mounted read-only; nothing else of the host is in its reach. A host launch
    wraps the same sandbox in its own scope and drops to the run account
    first."""
    inner = [
        *sandbox_argv(launch.bwrap),
        "--bind-fd",
        str(worktree_fd),
        WORKTREE_MOUNT,
        "--bind-fd",
        str(home_fd),
        HOME_MOUNT,
        "--ro-bind",
        str(script),
        FIXTURE_MOUNT,
        "--chdir",
        WORKTREE_MOUNT,
        "--",
        SANDBOX_PYTHON,
        "-I",
        "-B",
        FIXTURE_MOUNT,
    ]
    if launch.scope is None:
        return inner
    return scopes.launch_argv(launch.scope, [*setpriv_argv(launch.run_user), *inner])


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
        *setpriv_argv(layout.run_user),
        *sandbox_argv(layout.sandbox_binary),
        "--ro-bind-fd",
        str(worktree_fd),
        WORKTREE_MOUNT,
        "--ro-bind",
        str(script),
        WALKER_MOUNT,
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
        raise RunError("worker_failed", "could not launch codex fixture") from None


def start_worker(
    *,
    script: Path,
    worktree: Path,
    home_dir: Path,
    lock_fd: int,
    sandbox: WorkerLaunch | None,
) -> subprocess.Popen[bytes]:
    """Start the bundled worker in its own process group, holding the run's
    worker lock through an inherited descriptor, so the lock stays taken while
    any process of that group can still write to the run.

    bubblewrap closes the descriptors it mounts from before it execs, so the
    worker keeps the lock descriptor and nothing else of the host. On a host
    the descriptors travel through systemd-run and setpriv first, and
    bubblewrap resolves each one inside its new user namespace, which is why
    the run account needs search permission on the run directories (D8).
    """
    if sandbox is None:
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
    worktree_fd = _open_worker_dir(worktree)
    try:
        home_fd = _open_worker_dir(home_dir)
        try:
            return _popen(
                worker_argv(
                    sandbox,
                    script=script,
                    worktree_fd=worktree_fd,
                    home_fd=home_fd,
                ),
                cwd=None,
                env={} if sandbox.scope is None else dict(HOST_LAUNCH_ENV),
                pass_fds=(lock_fd, worktree_fd, home_fd),
            )
        finally:
            os.close(home_fd)
    finally:
        os.close(worktree_fd)

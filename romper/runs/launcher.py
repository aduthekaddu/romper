"""How a run's worker process starts.

Without a sandbox the worker runs as the caller, in its own process group, with
the run's directories where they live. With one it runs inside bubblewrap: its
own user, IPC, PID, network, UTS and cgroup namespaces, a read-only /usr, and
only two directories of the host, its own checkout and its own home, mounted
from descriptors the caller already holds. The sandbox has no network at all
in 3B, so no abstract socket, no loopback listener and no address of the host
is in a worker's reach.

One builder owns the sandbox argv, because the worker and, later, the host
snapshot walker must run inside the same sandbox.

A host run needs a chain this module does not have yet: a transient systemd
scope, setpriv to the run account, and the profiled bubblewrap copy. Until it
lands, a host run is refused before its workspace is built.
"""

import os
import subprocess
import sys
from pathlib import Path

from romper.runs import RunError, SandboxConfig
from romper.runs.layout import HOME_MOUNT, WORKTREE_MOUNT, RunsLayout, RunsMode

FIXTURE_MOUNT = "/opt/romper-fixture/codex_fixture.py"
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


def check_worker_launch(layout: RunsLayout) -> None:
    """Refuse a run whose worker this launcher cannot start. A local run starts
    its worker here, with or without a sandbox. A host run needs the scope and
    uid chain that lands with B19, so it is refused before anything is
    materialized and the run settles failed with nothing to clean up."""
    if layout.mode is RunsMode.HOST:
        raise RunError(
            "sandbox_unavailable",
            "a host run has no launch chain yet: it needs its own systemd scope "
            "and the profiled run sandbox",
        )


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
    sandbox: SandboxConfig | None,
) -> subprocess.Popen[bytes]:
    """Start the bundled worker in its own process group, holding the run's
    worker lock through an inherited descriptor, so the lock stays taken while
    any process of that group can still write to the run.

    bubblewrap closes the descriptors it mounts from before it execs, so the
    worker keeps the lock descriptor and nothing else of the host.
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
                [
                    *sandbox_argv(sandbox.bwrap),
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
                ],
                cwd=None,
                env={},
                pass_fds=(lock_fd, worktree_fd, home_fd),
            )
        finally:
            os.close(home_fd)
    finally:
        os.close(worktree_fd)

"""Start a worker's sandbox and attach its egress helper to it.

usage: python3 -I -B _netns_launcher.py --helper PATH [--helper-flag F]...
                                        [--keep-fd N]... [--ready-timeout S]
                                        -- BWRAP ARGV...

This runs between the uid switch and bubblewrap, as the run account, under the
interpreter /usr carries: the standard library alone, because the caller's own
virtual environment is not in the sandbox's reach. It is one process for the
whole launch, so the daemon still holds one handle for its worker and passes
the worker's own stdin and stdout straight through.

The sandbox has its own network namespace, so the only way out is a helper in
the host namespace that holds the other end of a tap device inside it. The
helper runs as this process does, so every socket it opens is judged by the
firewall like any other socket of the run account.

Order, and why: bubblewrap reports the pid of its sandbox init on `--info-fd`
once the namespaces exist, and waits on `--block-fd` before it execs the
worker. So the helper attaches to a namespace that exists and is configured
before the worker can send a byte.

Lifetime: the helper's `--exit-fd` is the read end of a pipe this process
holds. Whatever ends this process closes it, so the helper goes too, with no
pid file and no sweep. bubblewrap's `--die-with-parent` closes the other
direction. And this process dies with the one that started it, because that
one is killed outright in the cases nothing else covers: a `romper run
credential login` the operator interrupts has no systemd scope to end the
tree, so the kernel's parent-death signal is what ends it.
"""

import ctypes
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

MAX_INFO_BYTES = 64 * 1024
# The descriptor of the user namespace that owns a namespace (linux/nsfs.h).
NS_GET_USERNS = 0xB701
DEFAULT_READY_TIMEOUT = 10.0
# prctl(PR_SET_PDEATHSIG, ...) from <linux/prctl.h>.
PR_SET_PDEATHSIG = 1
# The process the kernel hands an orphan to, on a host and inside the pid
# namespace a test's jail makes.
REAPER_PID = 1
HELPER_EXIT_TIMEOUT = 5.0
# The device inside the sandbox the helper owns the other end of.
TAP_DEVICE = "tap0"
# What this process exits with when the way out could not be built. The worker
# never ran, so the caller reads this as a launch that failed, not a turn that
# did (sysexits.h EX_UNAVAILABLE).
EX_UNAVAILABLE = 69


class LaunchError(Exception):
    pass


def _die_with_caller() -> None:
    """Ask the kernel to kill this process when the process that started it
    goes, so a launch whose caller was killed outright leaves no sandbox and
    no helper behind.

    A caller that died between the fork and this call would never have
    triggered the signal: the kernel has already made the reaper this
    process's parent, and the signal would bind to the reaper, which outlives
    everything. Such a launch is refused here instead of running on with
    nothing watching it. A reparent shows as the reaper's own pid: a launch of
    romper's always has the process that built it as its parent, and no
    process between the two makes itself a subreaper.

    The parent is read again after the bind, so a caller that dies inside this
    call is caught as well.
    """
    started_by = os.getppid()
    if started_by == REAPER_PID:
        raise LaunchError("the caller of this launch is already gone")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.restype = ctypes.c_int
    libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    if libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        raise LaunchError("this launch could not be bound to its caller")
    if os.getppid() != started_by:
        raise LaunchError("the caller of this launch is already gone")


def _read_child_pid(info_fd: int) -> int:
    """The pid of the sandbox init, as bubblewrap reports it. Read from the
    host's namespace, which is where the helper has to name it."""
    chunks = []
    size = 0
    while size < MAX_INFO_BYTES:
        chunk = os.read(info_fd, 4096)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    try:
        info = json.loads(b"".join(chunks).decode("utf-8"))
        pid = info["child-pid"]
    except (ValueError, KeyError, TypeError):
        raise LaunchError("the sandbox reported no child pid") from None
    if not isinstance(pid, int) or pid <= 1:
        raise LaunchError("the sandbox reported no child pid")
    return pid


def _wait_loopback(child_pid: int, deadline: float) -> None:
    """Wait until bubblewrap has finished with the new network namespace.

    bubblewrap brings the namespace's loopback up itself, over the same
    netlink socket family the helper uses, and a helper that attached in the
    middle of that made bubblewrap fail its own `RTM_NEWADDR` once in about
    sixty launches on this host. The loopback address is what it writes last,
    and it is there in under a millisecond.
    """
    while True:
        try:
            with open(f"/proc/{child_pid}/net/fib_trie", encoding="utf-8") as handle:
                if "127.0.0.1" in handle.read():
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise LaunchError("the sandbox's network namespace never came up")
        time.sleep(0.001)


def _wait_ready(ready_fd: int, helper: subprocess.Popen, deadline: float) -> None:
    """Wait for the helper to say the namespace is configured. A helper that
    died or never answered is a launch that fails, never one that runs with no
    way out."""
    os.set_blocking(ready_fd, False)
    while True:
        try:
            if os.read(ready_fd, 1):
                return
            raise LaunchError("the egress helper closed its ready pipe")
        except BlockingIOError:
            pass
        if helper.poll() is not None:
            raise LaunchError(f"the egress helper exited {helper.returncode}")
        if time.monotonic() > deadline:
            raise LaunchError("the egress helper did not configure the namespace")
        time.sleep(0.01)


def main(argv: list[str]) -> int:
    _die_with_caller()
    helper_binary = None
    helper_flags: list[str] = []
    keep_fds: list[int] = []
    ready_timeout = DEFAULT_READY_TIMEOUT
    rest: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            rest = argv[index + 1 :]
            break
        if token == "--helper":
            helper_binary = argv[index + 1]
        elif token == "--helper-flag":
            helper_flags.append(argv[index + 1])
        elif token == "--keep-fd":
            # A descriptor the caller opened for the sandbox, such as a run
            # directory or a file rendered in memory. It travels through this
            # process to bubblewrap and no further.
            keep_fds.append(int(argv[index + 1]))
        elif token == "--ready-timeout":
            ready_timeout = float(argv[index + 1])
        else:
            raise LaunchError(f"unknown option {token}")
        index += 2
    if helper_binary is None or not rest:
        raise LaunchError("a helper and a sandbox argv are required")

    info_r, info_w = os.pipe()
    block_r, block_w = os.pipe()
    exit_r, exit_w = os.pipe()
    ready_r, ready_w = os.pipe()
    sandbox = None
    helper = None
    child_pid = None
    try:
        sandbox_argv = [
            rest[0],
            "--info-fd",
            str(info_w),
            "--block-fd",
            str(block_r),
            *rest[1:],
        ]
        sandbox = subprocess.Popen(sandbox_argv, pass_fds=(info_w, block_r, *keep_fds))
        os.close(info_w)
        os.close(block_r)
        child_pid = _read_child_pid(info_r)
        _wait_loopback(child_pid, time.monotonic() + ready_timeout)
        # The namespace and the account that owns it, both by descriptor.
        # bubblewrap creates its final user namespace after the mounts, so the
        # sandbox process ends up inside a namespace that does not own its
        # network namespace, and a helper that joined the process's user
        # namespace would get capabilities in the wrong one (EPERM on the
        # network namespace, about half the time on this host). The network
        # namespace's own owner never changes, so it is the one to join.
        net_fd = os.open(f"/proc/{child_pid}/ns/net", os.O_RDONLY)
        owner_fd = fcntl.ioctl(net_fd, NS_GET_USERNS)
        os.set_inheritable(net_fd, True)
        os.set_inheritable(owner_fd, True)
        helper_argv = [
            helper_binary,
            *helper_flags,
            "--netns-type=path",
            f"--userns-path=/proc/self/fd/{owner_fd}",
            "--exit-fd",
            str(exit_r),
            "--ready-fd",
            str(ready_w),
            f"/proc/self/fd/{net_fd}",
            TAP_DEVICE,
        ]
        # The helper's own chatter never reaches the worker's stdout: that is
        # the channel the caller reads the worker's frames on.
        helper = subprocess.Popen(
            helper_argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            pass_fds=(exit_r, ready_w, net_fd, owner_fd),
        )
        os.close(exit_r)
        os.close(ready_w)
        os.close(net_fd)
        os.close(owner_fd)
        _wait_ready(ready_r, helper, time.monotonic() + ready_timeout)
        # The worker runs only now, with the way out already in place.
        os.close(block_w)
        block_w = -1
        status = sandbox.wait()
    except BaseException:
        # Fail closed. Closing the block pipe below releases bubblewrap as
        # surely as writing to it, so the sandbox has to be gone first, and
        # killing bubblewrap's own process is not enough: its child sits in
        # that read with its own pid namespace behind it.
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except OSError:
                pass
        if sandbox is not None:
            sandbox.kill()
            sandbox.wait()
        raise
    finally:
        for fd in (info_r, block_w, exit_w, ready_r):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if helper is not None:
            try:
                helper.wait(timeout=HELPER_EXIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                helper.kill()
                helper.wait()
    if status < 0:
        # The worker died of a signal; die of the same one, so the caller's
        # one handle reports what happened to it.
        signal.signal(-status, signal.SIG_DFL)
        os.kill(os.getpid(), -status)
    return status


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except LaunchError as error:
        print(f"netns-launcher: {error}", file=sys.stderr)
        sys.exit(EX_UNAVAILABLE)

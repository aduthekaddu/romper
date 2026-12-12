"""Forward an interrupt inside the sandbox's session boundary."""

import os
import selectors
import signal
import subprocess
import sys
from contextlib import nullcontext


def main(control_fd: int, lock_fd: int, prompt_file: str, command: list[str]) -> int:
    with open(prompt_file, "rb") if prompt_file else nullcontext() as stdin:
        proc = subprocess.Popen(
            command, stdin=stdin, start_new_session=True, pass_fds=(lock_fd,)
        )
    os.close(0)
    os.close(1)
    pidfd = os.pidfd_open(proc.pid)
    try:
        with selectors.DefaultSelector() as poll:
            poll.register(pidfd, selectors.EVENT_READ)
            poll.register(control_fd, selectors.EVENT_READ)
            while True:
                ready = {key.fd for key, _ in poll.select()}
                if pidfd in ready:
                    rc = proc.wait()
                    return rc if rc >= 0 else 128 - rc
                if not os.read(control_fd, 1):
                    return 1
                # The unreaped child's PID is the process group we started.
                try:
                    os.killpg(proc.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
    finally:
        os.close(pidfd)
        os.close(control_fd)


if __name__ == "__main__":
    raise SystemExit(
        main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4:])
    )

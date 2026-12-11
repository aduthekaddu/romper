"""Run one device-code login inside the run sandbox and hand its result out.

usage: python3 -I -B _codex_login.py --auth-file PATH --result-fd N
                                     -- CODEX ARGV...

This runs as the run account, inside the sandbox romper built, under the
interpreter /usr carries: the standard library alone, because the caller's own
virtual environment is not in the sandbox's reach.

Why a wrapper at all. Root never opens a path a `romper-run` process could
have created, and the account file the login writes is one of those: it lands
in the sandbox's own tmpfs, owned by the run account. So the process that
reads it is inside the sandbox, and the only way out for what it read is a
pipe root created before the sandbox existed. Root reads that pipe and parses
what arrives.

What reaches the operator. The login's own output, on this process's stdout
and stderr, which are one pipe root created: it has to show the URL and the
code. Root removes every byte of it but printable ASCII, tab and newline
before it copies it on, so the sandbox cannot move the operator's cursor or
send an escape sequence to the terminal. The account file is never printed.

Nothing is left behind on any path: the file this reads lives in a tmpfs that
ends with the sandbox, and this process writes no file at all.
"""

import os
import stat
import subprocess
import sys

# The largest account file this hands out. Codex writes a small JSON object;
# anything larger is a login that went wrong, and root refuses it as well.
MAX_AUTH_BYTES = 64 * 1024
# What this exits with when the login itself succeeded but left no account
# file this could hand out (sysexits.h EX_UNAVAILABLE).
EX_UNAVAILABLE = 69


class LoginError(Exception):
    pass


def _read_auth(path: str) -> bytes:
    """The account file the login wrote, read through one descriptor.

    It follows no link, so a path the login replaced with a link to somewhere
    else is refused rather than followed, and it checks the open file itself:
    a regular file, and at most the bound above of what it actually holds.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError as error:
        raise LoginError(f"{path} could not be read: {error.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LoginError(f"{path} is not a regular file")
        chunks = []
        size = 0
        while size <= MAX_AUTH_BYTES:
            chunk = os.read(fd, MAX_AUTH_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    # One bound, read from the file itself rather than from what it said its
    # size was: a file that grew between the two would pass the other check.
    if len(raw) > MAX_AUTH_BYTES:
        raise LoginError(f"{path} is larger than {MAX_AUTH_BYTES} bytes")
    return raw


def _hand_out(raw: bytes, result_fd: int) -> None:
    """Write the account file to the pipe root created, and nowhere else."""
    view = memoryview(raw)
    while view:
        view = view[os.write(result_fd, view) :]
    os.close(result_fd)


def main(argv: list[str]) -> int:
    if "--" not in argv:
        raise LoginError("a login needs '--' before the agent's own argv")
    split = argv.index("--")
    options = argv[:split]
    codex_argv = argv[split + 1 :]
    if (
        len(options) != 4
        or options[0] != "--auth-file"
        or options[2] != "--result-fd"
        or not options[3].isdigit()
        or not codex_argv
    ):
        raise LoginError("usage: --auth-file PATH --result-fd N -- CODEX ARGV...")
    auth_file = options[1]
    result_fd = int(options[3])
    # The login's own output goes where this process's does, which is the one
    # pipe root reads and filters. Its stdin is already /dev/null.
    sys.stdout.flush()
    login = subprocess.run(codex_argv, stdout=1, stderr=1, check=False)
    if login.returncode != 0:
        return login.returncode
    _hand_out(_read_auth(auth_file), result_fd)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except LoginError as error:
        print(f"codex-login: {error}", file=sys.stdout, flush=True)
        raise SystemExit(EX_UNAVAILABLE) from None

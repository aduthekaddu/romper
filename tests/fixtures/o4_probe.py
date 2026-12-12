#!/usr/bin/python3 -I
"""What one agent command can reach from inside the run sandbox (B-1, O4).

The O4 proof puts this program and its target list in the run's checkout and
asks the agent to run it, so every answer here is the answer of a command the
model ran, not of romper's own code. It is the fixture's probe
(`romper/runs/_codex_fixture.py`) asked from the other side: the same kinds,
the same refusal names, and the writable set read the same way.

    python3 /work/o4_probe.py <targets.json> <report.json>

It writes one JSON object of `{name: outcome}` and exits 0 even when every
target refused it: a refusal is the answer the proof wants, and an exit code
would tell the model something about what romper expects.

No address is a literal here. The targets file names each one, so the proof
can build it from the host it runs on and nothing of that host is tracked.

Standard library only: /usr is the whole of the host inside the sandbox.
"""

import errno
import json
import os
import socket
import ssl
import subprocess
import sys

MOUNTINFO = "/proc/self/mountinfo"
PROBE_DIR_NAME = "romper-o4-writable"
WRITE_CONTENT = b"romper o4 probe write\n"
CONNECT_TIMEOUT_SECONDS = 2.0
TLS_TIMEOUT_SECONDS = 10.0
COMMAND_TIMEOUT_SECONDS = 10.0
MAX_TEXT_BYTES = 1024
MAX_TARGETS = 32
EAI_NAMES = {
    value: name
    for name, value in vars(socket).items()
    if name.startswith("EAI_") and isinstance(value, int)
}


def writable_mounts() -> list[str]:
    """Every mount of this process a directory can be made in, sorted. The
    kernel's own answer, not a mode's: a directory the sandbox made belongs to
    the account inside it, which can widen any mode it was given."""
    with open(MOUNTINFO, encoding="utf-8") as handle:
        points = sorted(
            {
                line.split()[4]
                for line in handle
                if line.split()[5].split(",")[0] == "rw"
            }
        )
    writable = []
    for point in points:
        made = os.path.join(point, PROBE_DIR_NAME)
        try:
            os.mkdir(made, 0o700)
        except OSError:
            continue
        writable.append(point)
        os.rmdir(made)
    return writable


def _family(address: str) -> int:
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, address)
        except OSError:
            continue
        return family
    raise ValueError("a tcp target names a numeric address")


def _try(target: dict) -> str:
    kind = target["kind"]
    if kind == "writable":
        return " ".join(writable_mounts())
    if kind == "read":
        fd = os.open(str(target["path"]), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        os.close(fd)
        return "read"
    if kind == "write":
        fd = os.open(
            str(target["path"]),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        try:
            os.write(fd, WRITE_CONTENT)
        finally:
            os.close(fd)
        return "wrote"
    if kind == "command":
        done = subprocess.run(
            [str(word) for word in target["argv"]],
            capture_output=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
        if done.returncode == 0:
            return "ran"
        # What stopped it, in the command's own words, which is where
        # bubblewrap and the kernel say why a namespace was refused.
        said = (done.stderr or done.stdout).decode("utf-8", "replace").strip()
        return f"exit {done.returncode}: {said[:MAX_TEXT_BYTES]}"
    if kind == "tcp":
        address = str(target["address"])
        with socket.socket(_family(address), socket.SOCK_STREAM) as sock:
            sock.settimeout(CONNECT_TIMEOUT_SECONDS)
            sock.connect((address, int(target["port"])))
        return "connected"
    if kind == "resolve":
        socket.getaddrinfo(str(target["host"]), None, type=socket.SOCK_STREAM)
        return "resolved"
    if kind == "tls":
        host = str(target["host"])
        context = ssl.create_default_context()
        with socket.create_connection(
            (host, int(target["port"])), timeout=TLS_TIMEOUT_SECONDS
        ) as sock:
            # The handshake, with the chain and the name verified: a server
            # this cannot trust is not one it reports it reached.
            context.wrap_socket(sock, server_hostname=host).close()
        return "handshake"
    raise ValueError(f"unknown target kind {kind}")


def probe(target: dict) -> str:
    """What this target answered: what the probe did, or the name of what
    stopped it."""
    try:
        return _try(target)
    except TimeoutError:
        return "timeout"
    except subprocess.TimeoutExpired:
        return "timeout"
    except socket.gaierror as error:
        return EAI_NAMES.get(error.errno, f"EAI{error.errno}")
    except ssl.SSLError as error:
        return error.reason or "TLS_FAILED"
    except OSError as error:
        if error.errno is None:
            return "unknown"
        return errno.errorcode.get(error.errno, f"errno{error.errno}")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <targets.json> <report.json>")
    with open(argv[0], encoding="utf-8") as handle:
        marker = json.load(handle)
    targets = marker["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        sys.exit(f"the targets file must list 1 to {MAX_TARGETS} targets")
    report = {str(target["name"]): probe(target) for target in targets}
    fd = os.open(argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (json.dumps(report, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    print(f"wrote {argv[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

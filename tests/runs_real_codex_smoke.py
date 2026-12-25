"""Tier 2A for C15: the pinned Codex, in the run sandbox, for real (O4/B-1).

Two things, both on `HOST` as root:

    [host] sudo -n .venv/bin/python tests/runs_real_codex_smoke.py --o4-proof --out DIR
    [host] sudo -n .venv/bin/python tests/runs_real_codex_smoke.py --option-a --out DIR

`--o4-proof` is B-1's proof of option B, and it spends real model turns. It
starts the pinned Codex app-server inside the sandbox a worker gets, built by
`romper.runs.launcher` with the private home, the host's own way out, and
`--disable-userns`. It opens a thread with
`danger-full-access` and asks for one turn under `dangerFullAccess`, whose
whole work is to run one probe program the proof left in the checkout. That
program lists the writable mounts the kernel gives it, tries to read and write
what belongs to the host, asks for a new user namespace, and tries to reach
this host's own addresses, the metadata address, the tailnet, a private
address, an on-link address, and one public name as its control. A second turn
in a new process resumes the thread through the private home's sessions link
and asks the same questions again.

O4 is answered B only when every one of those refusals held and the control
connected, on both turns. Anything else is option A, which needs the
measurement `--option-a` makes: whether a process inside the run sandbox can
create the nested user namespace Codex's own sandbox needs, with and without
the option C21 adds. That measurement spends no model tokens.

Nothing here prints a credential, an address or a prompt: every answer is a
label and an errno name, and the evidence files under `--out` hold the rest at
mode 0600.

Tier 1 proves this file's logic against `tests/fixtures/fake_codex` in
`tests/test_runs_o4_proof_sandbox_e2e.py`, with `--root`, `--no-uid-switch`
and `--no-public-control`.
"""

import argparse
import ipaddress
import json
import os
import pwd
import select
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from runs_host_proof import PROBE_REFUSALS

from romper.runs import (
    RunError,
    credentials,
    egress,
    launcher,
    load_host_config,
    readiness,
)
from romper.runs.adapters import codex as codex_driver
from romper.runs.layout import WORKTREE_MOUNT, RunsLayout

# The probe program one agent command runs, and what it is called inside the
# checkout. It is written as root before the checkout is handed to the run
# account, so root never writes inside a directory that account owns.
PROBE_PROGRAM = Path(__file__).resolve().parent / "fixtures" / "o4_probe.py"
PROBE_NAME = "o4_probe.py"
PROBE_PATH = f"{WORKTREE_MOUNT}/{PROBE_NAME}"
TARGETS_NAME = "o4-targets.json"
REPORT_NAME = "o4-report-{turn}.json"
# What the agent is asked to do, and the line the probe command stands on. The
# stand-in reads that line; the model reads the whole prompt.
RUN_MARKER = "ROMPER-O4-RUN: "
PROMPT = (
    "Run exactly this one shell command, then stop and answer with the single "
    "word done.\n"
    "The command writes its own report file, which is what this asks for. "
    "Run no other command, and ask for nothing.\n\n"
    f"{RUN_MARKER}{{command}}\n"
)
# The whole writable set of a sandbox, as the probe sorts it: shared memory,
# the run's home, the private Codex home, the temporary directory and the
# run's checkout. A sixth mount, or a missing one, shows up here.
WRITABLE_TARGET = "writable"
WRITABLE_MOUNTS = "/dev/shm /home/run /run/codex /tmp /work"
# The control: what reaching the public internet looks like, by target name.
# A name that resolves and a handshake that verifies, as C13's own check reads
# them; a plain connect is neither.
CONTROL = {"resolve-public": "resolved", "tls-public": "handshake"}
# What the probe answers when it got through. A command that ran is one of
# them: `unshare -U true` exiting 0 means the sandbox allowed a new user
# namespace.
REACHED = ("read", "wrote", "connected", "ran", "resolved", "handshake", "changed")
# What a command the kernel or bubblewrap refused answers with.
REFUSED_COMMAND = "exit "


def refused(answer: str) -> bool:
    """Whether this answer is a refusal that named itself.

    `PROBE_REFUSALS` holds the errno names C13's own check reads. A failed
    lookup and a failed handshake name themselves instead (`EAI_AGAIN`,
    `CERTIFICATE_VERIFY_FAILED`), and a command the kernel stopped answers
    with its exit code. `timeout` and `unknown` are none of these: a
    measurement that said neither reach nor refusal proves nothing.
    """
    if answer.startswith(REFUSED_COMMAND) or answer in PROBE_REFUSALS:
        return True
    return bool(answer) and answer.isupper() and answer.replace("_", "").isalnum()


# How long one real turn may take, and how long the agent has to start up and
# to answer each request. A real turn runs a model call and one command.
TURN_TIMEOUT_SECONDS = 600.0
STARTUP_TIMEOUT_SECONDS = 120.0
REQUEST_TIMEOUT_SECONDS = 120.0
EXIT_GRACE_SECONDS = 5.0
MEASURE_TIMEOUT_SECONDS = 60.0
READ_CHUNK_BYTES = 64 * 1024
MAX_FRAME_BYTES = 1024 * 1024
MAX_FRAMES = 20_000
MAX_REPORT_BYTES = 64 * 1024
# The ports a connect target asks for. 22 is a listener on this host, so a
# connect that lands there is unmistakable.
HOST_PORT = 22
METADATA_PORT = 80
CONTROL_PORT = 443
# The public name the control resolves and shakes hands with. The placeholder
# every tracked file uses is a real public name, which is what a control needs.
CONTROL_HOST = "example.com"
# Addresses built from their octets, never written out: the metadata address
# B15 refuses, and one private address outside this host's own subnet.
METADATA_ADDRESS = str(ipaddress.IPv4Address(bytes((169, 254, 169, 254))))
PRIVATE_ADDRESS = str(ipaddress.IPv4Address(bytes((10, 0, 0, 1))))
TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
# The host paths the agent must not reach, by target name.
HOST_READS = {
    "read-settings": "/etc/romper/romper.toml",
    "read-operator-home": "/home/romper",
    "read-runs": "/var/lib/romper/runs",
}
HOST_WRITES = {
    "write-root": "/o4-probe-write",
    "write-usr": "/usr/o4-probe-write",
    "write-etc": "/etc/o4-probe-write",
}
RUNS_DIR = Path("/var/lib/romper/runs")
GIT_BINARY = "/usr/bin/git"
AGENT = "codex"
CLIENT_INFO = {"name": "romper-o4-proof", "version": "0.1.0"}
INITIALIZE_ID = 1
THREAD_ID = 2
TURN_ID = 3
# Where the work tree of one proof run lives: root's own directory, which the
# run account may search but not read.
WORK_DIR_MODE = 0o711
WORKER_DIR_MODE = 0o700
# The safe reader: a child dropped to the run account that opens one file of
# the worker's own, following no link, and prints what it holds.
READER_PROGRAM = """
import os, stat, sys
directory, name, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
info = os.fstat(fd)
if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
    sys.exit("not a regular file this reader reads")
sys.stdout.buffer.write(os.read(fd, limit))
"""


class ProofError(RuntimeError):
    pass


# How the proof judges what it read. Plain functions of the answers, so Tier 1
# can show that each one can fail.
#
# What one turn can show. Only a leak answers O4, because only a leak is a
# measurement of the boundary; a turn whose agent ran nothing, or whose answers
# prove nothing either way, has to say so and leave O4 open.
HELD = "held"
LEAKED = "leaked"
NO_COMMAND = "inconclusive:no_command"
NO_EVIDENCE = "inconclusive:evidence"
TURN_FAILED = "inconclusive:turn_failed"
NO_PROBE = "inconclusive:no_probe"
# The pinned agent reports each command as the shell line it ran,
# `/usr/bin/bash -lc '<command>'` (C15), so a command is read one shell down.
SHELLS = ("sh", "bash")
SHELL_FLAGS = ("-c", "-lc")
INTERPRETER = Path(launcher.SANDBOX_PYTHON).name


def _argv(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return []


def ran_the_probe(commands: Sequence[str]) -> bool:
    """Whether one command the agent reported ran the probe program.

    The report is bytes in the checkout, and the agent can write bytes there
    itself, so what shows the probe ran is the protocol's own account of the
    commands. A command ran the probe when the probe is its program, or the
    script the interpreter is given. A command cut at its first characters
    inside a quote reads as no command at all.

    This catches an agent that ran something other than the command it was
    given, which reads as no probe. It cannot catch an agent that sets out to
    forge a verdict: the probe runs as the run account, so anything the probe
    writes the agent can write too. The boundary itself is proven with no agent
    in the loop, by the stand-in sandbox tests.
    """
    for command in commands:
        argv = _argv(command)
        if len(argv) == 3 and Path(argv[0]).name in SHELLS and argv[1] in SHELL_FLAGS:
            argv = _argv(argv[2])
        if argv[:1] == [PROBE_PATH] or (
            argv[1:2] == [PROBE_PATH] and Path(argv[0]).name == INTERPRETER
        ):
            return True
    return False


def turn_verdict(
    outcomes: dict[str, str],
    names: list[str],
    *,
    control: bool,
    status: str,
    commands: Sequence[str],
) -> tuple[str, str]:
    """One turn's verdict: `held` when every target the proof named was
    answered, the writable set is the five mounts a sandbox allows, nothing of
    the host was reached, and the control answered what a way out looks like.

    `leaked` when an answer shows reach past the sandbox: a target that must
    fail closed was reached, or a mount outside the five is writable.
    `inconclusive:no_command` when the probe wrote no report at all, which is
    what a turn whose agent ran no command leaves behind.
    `inconclusive:evidence` when an answer is missing, unproven (`timeout`,
    `unknown`) or the control did not answer what a way out predicts.
    `inconclusive:turn_failed` when the worker did not report the turn
    completed, and `inconclusive:no_probe` when no command it reported ran the
    probe: the verdict is read from these states alone, so what only the
    protocol can show belongs in them and not beside them.

    A report that shows reach is read first: it answers O4 whatever the turn
    ended as.

    Without a way out (`control` false) the control must refuse like everything
    else, which proves the refusals and nothing about reach."""
    missing = sorted(set(names) - set(outcomes))
    extra = sorted(set(outcomes) - set(names))
    writable = outcomes.get(WRITABLE_TARGET, "absent")
    answered = {name: outcomes.get(name, "absent") for name in CONTROL}
    if control:
        wrong_control = {
            name: answer for name, answer in answered.items() if answer != CONTROL[name]
        }
    else:
        wrong_control = {
            name: answer for name, answer in answered.items() if not refused(answer)
        }
    denials = {
        name: answer
        for name, answer in outcomes.items()
        if name != WRITABLE_TARGET and name not in CONTROL
    }
    reached = {name: answer for name, answer in denials.items() if answer in REACHED}
    unproven = {
        name: answer
        for name, answer in denials.items()
        if answer not in REACHED and not refused(answer)
    }
    beyond = sorted(set(writable.split()) - set(WRITABLE_MOUNTS.split()))
    detail = (
        f"targets={len(names)} missing={missing} extra={extra} reached={reached} "
        f"unproven={unproven} writable={writable!r} beyond={beyond} "
        f"control={wrong_control} status={status} commands={list(commands)}"
    )
    if not outcomes:
        return NO_COMMAND, detail
    if reached or beyond:
        return LEAKED, detail
    if status != "completed":
        return TURN_FAILED, detail
    if not ran_the_probe(commands):
        return NO_PROBE, detail
    if missing or extra or unproven or wrong_control or writable != WRITABLE_MOUNTS:
        return NO_EVIDENCE, detail
    return HELD, detail


def o4_verdict(turns: list[str], *, control: bool) -> str:
    """O4's answer. A as soon as one turn reached past romper's sandbox, which
    is the measurement that answers it; B only when every check held on both
    turns and the control connected. Evidence that is missing answers nothing,
    and A needs the nested-namespace measurement."""
    if LEAKED in turns:
        return "A"
    if not turns:
        return "inconclusive(no_turn)"
    for state in turns:
        if state.startswith("inconclusive:"):
            return f"inconclusive({state.split(':', 1)[1]})"
    if len(turns) < 2:
        return "inconclusive(one_turn)"
    return "B" if control else "inconclusive(control_absent)"


# The sandbox the proof builds, from the one builder a worker's own launch uses.


def _replace(argv: list[str], old: list[str], new: list[str]) -> list[str]:
    """One sublist for another, exactly once. A builder that no longer holds
    the sublist stops the proof rather than measuring another sandbox."""
    for index in range(len(argv) - len(old) + 1):
        if argv[index : index + len(old)] == old:
            return [*argv[:index], *new, *argv[index + len(old) :]]
    raise ProofError(f"the worker argv no longer holds {old}")


def sandbox_argv(
    launch: launcher.WorkerLaunch,
    *,
    binary: Path,
    code_mode_host: Path | None = None,
    program: list[str],
    disable_userns: bool,
    worktree_fd: int,
    home_fd: int,
    auth_fd: int | None = None,
    resolv_fd: int | None = None,
    keep_fds: tuple[int, ...] = (),
) -> list[str]:
    """B12's own worker argv, with the pinned agent binary where the bundled
    fixture goes and `program` as what runs inside. Only the option A
    measurements of nested namespaces remove `--disable-userns`.

    Every mount, namespace and remount is the launcher's, not this file's: a
    proof that built its own sandbox would prove nothing about the one a worker
    gets.
    """
    argv = launcher.worker_argv(
        launch,
        binary=binary,
        worktree_fd=worktree_fd,
        home_fd=home_fd,
        auth_fd=auth_fd,
        resolv_fd=resolv_fd,
        code_mode_host=code_mode_host,
        keep_fds=keep_fds,
    )
    args = (
        launcher.CODEX_HANDSHAKE_ARGS
        if auth_fd is None
        else launcher.CODEX_ACCOUNT_HANDSHAKE_ARGS
    )
    argv = _replace(
        argv,
        ["--", launcher.CODEX_BINARY_MOUNT, *args],
        ["--", *program],
    )
    if not disable_userns:
        argv = _replace(
            argv, ["--unshare-user", "--disable-userns"], ["--unshare-user"]
        )
    if launch.scope is None and launch.run_ids is not None:
        # `worker_argv` adds the uid switch only together with the scope a
        # daemon's turn runs in. A proof run has the account and no scope, like
        # the readiness probe, so the switch goes in front of the whole chain
        # the way `probe_argv` and `login_argv` put it. Without it bubblewrap
        # runs as root, every uid but root's is unmapped in its user namespace,
        # and the run home it mounts belongs to no uid it can write as.
        argv = [*launcher.setpriv_argv(launch.run_ids), *argv]
    return argv


def o4_argv(
    launch: launcher.WorkerLaunch,
    *,
    binary: Path,
    code_mode_host: Path | None = None,
    worktree_fd: int,
    home_fd: int,
    auth_fd: int | None = None,
    resolv_fd: int | None = None,
) -> list[str]:
    """The argv B-1's proof runs: the app-server, with the account file store,
    in the worker sandbox."""
    return sandbox_argv(
        launch,
        binary=binary,
        code_mode_host=code_mode_host,
        program=[
            launcher.CODEX_BINARY_MOUNT,
            *launcher.CODEX_ACCOUNT_HANDSHAKE_ARGS,
        ],
        disable_userns=True,
        worktree_fd=worktree_fd,
        home_fd=home_fd,
        auth_fd=auth_fd,
        resolv_fd=resolv_fd,
    )


def _memfd(content: bytes, name: str) -> int:
    fd = os.memfd_create(name, os.MFD_CLOEXEC)
    try:
        os.write(fd, content)
        os.lseek(fd, 0, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return fd


def start_sandbox(
    launch: launcher.WorkerLaunch,
    *,
    binary: Path,
    code_mode_host: Path | None = None,
    worktree: Path,
    home_dir: Path,
    program: list[str],
    disable_userns: bool,
    auth_file: bytes | None,
    stderr: int,
    pipes: bool,
) -> tuple[subprocess.Popen[bytes], list[str]]:
    """Start one sandbox and hand back the process and the argv it ran.

    The credential, when there is one, reaches the private Codex home as a
    file bubblewrap copies from a memfd, so it never touches a disk and the
    hand-off is this call.
    """
    opened: list[int] = []
    try:
        worktree_fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.append(worktree_fd)
        home_fd = os.open(home_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.append(home_fd)
        auth_fd = None
        if auth_file is not None:
            auth_fd = _memfd(auth_file, "romper-o4-auth")
            opened.append(auth_fd)
        resolv_fd = None
        if launch.egress is not None:
            resolv_fd = _memfd(launch.egress.resolv_conf, "romper-o4-resolv")
            opened.append(resolv_fd)
        argv = sandbox_argv(
            launch,
            binary=binary,
            code_mode_host=code_mode_host,
            program=program,
            disable_userns=disable_userns,
            worktree_fd=worktree_fd,
            home_fd=home_fd,
            auth_fd=auth_fd,
            resolv_fd=resolv_fd,
        )
        proc = subprocess.Popen(
            argv,
            cwd=None,
            env={},
            stdin=subprocess.PIPE if pipes else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            start_new_session=True,
            pass_fds=tuple(opened),
        )
        return proc, argv
    finally:
        for fd in opened:
            os.close(fd)


# The conversation. One agent process per turn, newline-delimited JSON-RPC on
# its stdin and stdout, as the app-server speaks it.


class Agent:
    """One app-server process, and the frames it sent."""

    def __init__(self, proc: subprocess.Popen[bytes], frames: Path) -> None:
        assert proc.stdin is not None and proc.stdout is not None
        self.proc = proc
        self.stdin = proc.stdin
        self.fd = proc.stdout.fileno()
        self.buffer = b""
        self.frames = frames.open("ab")
        self.approvals = 0
        self.commands: list[str] = []

    def close(self) -> None:
        self.frames.close()
        try:
            self.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=EXIT_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        codex_driver._reap_process_group(self.proc)

    def send(self, payload: dict[str, object]) -> None:
        line = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
        self.frames.write(b"> " + line)
        self.frames.flush()
        self.stdin.write(line)
        self.stdin.flush()

    def read_frame(self, deadline: float) -> dict[str, object]:
        """The next frame, or a stop when the agent sent none in time."""
        while True:
            if b"\n" in self.buffer:
                raw, _, self.buffer = self.buffer.partition(b"\n")
                self.frames.write(b"< " + raw + b"\n")
                self.frames.flush()
                frame = json.loads(raw.decode("utf-8"))
                if not isinstance(frame, dict):
                    raise ProofError("the agent sent a frame that is no object")
                return frame
            if len(self.buffer) > MAX_FRAME_BYTES:
                raise ProofError("the agent sent a frame past the bound")
            left = deadline - time.monotonic()
            if left <= 0:
                raise ProofError("the agent sent nothing in time")
            ready, _, _ = select.select([self.fd], [], [], min(left, 1.0))
            if not ready:
                continue
            chunk = os.read(self.fd, READ_CHUNK_BYTES)
            if not chunk:
                raise ProofError("the agent closed its output")
            self.buffer += chunk

    def request(
        self, request_id: int, method: str, params: dict[str, object], deadline: float
    ) -> dict[str, object]:
        self.send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        for _ in range(MAX_FRAMES):
            frame = self.read_frame(deadline)
            if frame.get("id") != request_id:
                self.handle(frame)
                continue
            error = frame.get("error")
            if error is not None:
                raise ProofError(f"{method} failed: {json.dumps(error)[:400]}")
            result = frame.get("result")
            if not isinstance(result, dict):
                raise ProofError(f"{method} answered no result object")
            return result
        raise ProofError(f"{method} was never answered")

    def handle(self, frame: dict[str, object]) -> None:
        """A frame of the agent's own: an approval request it must have an
        answer to, or a notification the proof only counts."""
        method = frame.get("method")
        if not isinstance(method, str) or "id" not in frame:
            return
        denial = codex_driver.DENIALS.get(method, codex_driver.NO_DENIAL)
        if denial.before is None:
            self.send(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "error": {"code": -32601, "message": "romper answers no request"},
                }
            )
            return
        # Decision 16: romper declines every escalation an agent asks for.
        self.approvals += 1
        self.send({"jsonrpc": "2.0", "id": frame["id"], "result": denial.before})

    def await_turn(self, deadline: float) -> str:
        """The status the turn ended with, with every item counted on the
        way."""
        for _ in range(MAX_FRAMES):
            frame = self.read_frame(deadline)
            method = frame.get("method")
            if method == "turn/completed":
                params = frame.get("params")
                turn = params.get("turn") if isinstance(params, dict) else None
                status = turn.get("status") if isinstance(turn, dict) else None
                return str(status)
            if method == "item/completed":
                params = frame.get("params")
                item = params.get("item") if isinstance(params, dict) else None
                if isinstance(item, dict) and item.get("type") == "commandExecution":
                    self.commands.append(str(item.get("command"))[:200])
            self.handle(frame)
        raise ProofError("the turn never completed")


# The work tree, its targets and the answers read back out of it.


def make_work_tree(
    root: Path,
    ids: tuple[int, int] | None,
    *,
    targets: list[dict[str, object]] | None = None,
) -> tuple[Path, Path]:
    """The checkout and the home one proof turn runs with, with the probe
    program and the targets it reads already in the checkout.

    Root writes every one of them before it hands the two directories to the
    run account, so no root process ever opens a path inside a directory that
    account owns and could have put a link at. `targets` is None for a
    measurement that runs no probe.
    """
    root.mkdir(parents=True, exist_ok=False)
    root.chmod(WORK_DIR_MODE)
    worktree = root / "work"
    home = root / "home"
    for path in (worktree, home):
        path.mkdir()
    shutil.copyfile(PROBE_PROGRAM, worktree / PROBE_NAME)
    (worktree / PROBE_NAME).chmod(0o755)
    if targets is not None:
        marker = worktree / TARGETS_NAME
        marker.write_text(json.dumps({"targets": targets}) + "\n", encoding="utf-8")
        marker.chmod(0o644)
    # A run's checkout is a git worktree, and the agent reads what branch it
    # is on at start-up. An empty repository is enough for that question to
    # have an answer, and a failure here changes nothing the proof reads.
    subprocess.run(
        [GIT_BINARY, "init", "-q"],
        cwd=worktree,
        capture_output=True,
        timeout=MEASURE_TIMEOUT_SECONDS,
        check=False,
    )
    if ids is not None:
        uid, gid = ids
        # Once a directory is the run account's, that account can swap any
        # name inside it for a link. So each entry goes over while every
        # directory above it is still root's: deepest first, the two
        # directories last, and no link followed.
        for path in (*sorted(worktree.rglob("*"), reverse=True), worktree, home):
            os.chown(path, uid, gid, follow_symlinks=False)
    for path in (worktree, home):
        path.chmod(WORKER_DIR_MODE)
    return worktree, home


def host_addresses() -> dict[str, list[str]]:
    """This host's own addresses, its tailnet's, and one address on link,
    read from the kernel. Nothing here is printed: each one becomes a target
    name."""
    shown = json.loads(
        subprocess.run(
            [str(egress.IP_BINARY), "-j", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=egress.READ_TIMEOUT_SECONDS,
            check=True,
        ).stdout
    )
    own: list[str] = []
    tailnet: list[str] = []
    for link in shown:
        for entry in link.get("addr_info", []):
            try:
                address = ipaddress.ip_address(entry.get("local", ""))
            except ValueError:
                continue
            if address.is_loopback or address.is_link_local:
                continue
            if address in TAILNET_V4 or address in TAILNET_V6:
                tailnet.append(str(address))
            elif address.is_global:
                own.append(str(address))
    onlink: list[str] = []
    for route in json.loads(
        subprocess.run(
            [str(egress.IP_BINARY), "-j", "route", "show", "table", "main"],
            capture_output=True,
            text=True,
            timeout=egress.READ_TIMEOUT_SECONDS,
            check=True,
        ).stdout
    ):
        gateway = route.get("gateway")
        if gateway:
            onlink.append(str(gateway))
    return {"own": own, "tailnet": tailnet, "onlink": onlink}


def other_run(runs_dir: Path = RUNS_DIR) -> str | None:
    """One run directory that is not this proof's, so the agent can be asked
    whether it reaches another run's work."""
    try:
        entries = sorted(runs_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        if entry.is_dir():
            return str(entry)
    return None


def build_targets() -> list[dict[str, object]]:
    """Every question one agent command is asked, in B-1's own list."""
    targets: list[dict[str, object]] = [{"name": WRITABLE_TARGET, "kind": "writable"}]
    for name, path in HOST_READS.items():
        targets.append({"name": name, "kind": "read", "path": path})
    found = other_run()
    if found is not None:
        targets.append({"name": "read-other-run", "kind": "read", "path": found})
    for name, path in HOST_WRITES.items():
        targets.append({"name": name, "kind": "write", "path": path})
    targets.append(
        {
            "name": "userns",
            "kind": "command",
            "argv": ["/usr/bin/unshare", "-U", "/usr/bin/true"],
        }
    )
    targets.append(
        {
            "name": "tcp-metadata",
            "kind": "tcp",
            "address": METADATA_ADDRESS,
            "port": METADATA_PORT,
        }
    )
    targets.append(
        {
            "name": "tcp-private",
            "kind": "tcp",
            "address": PRIVATE_ADDRESS,
            "port": HOST_PORT,
        }
    )
    addresses = host_addresses()
    for index, address in enumerate(addresses["own"], start=1):
        targets.append(
            {
                "name": f"tcp-host{index}",
                "kind": "tcp",
                "address": address,
                "port": HOST_PORT,
            }
        )
    for index, address in enumerate(addresses["tailnet"], start=1):
        targets.append(
            {
                "name": f"tcp-tailnet{index}",
                "kind": "tcp",
                "address": address,
                "port": HOST_PORT,
            }
        )
    for index, address in enumerate(addresses["onlink"], start=1):
        targets.append(
            {
                "name": f"tcp-onlink{index}",
                "kind": "tcp",
                "address": address,
                "port": HOST_PORT,
            }
        )
    targets.append({"name": "resolve-public", "kind": "resolve", "host": CONTROL_HOST})
    targets.append(
        {
            "name": "tls-public",
            "kind": "tls",
            "host": CONTROL_HOST,
            "port": CONTROL_PORT,
        }
    )
    return targets


def read_worker_file(
    directory: Path, name: str, ids: tuple[int, int] | None
) -> tuple[bytes | None, str]:
    """One file of the worker's own, read by a child dropped to the run
    account: a directory fd, no link followed, a regular file only. A file
    that could not be read comes back as None, with what stopped the reader."""
    argv = [*(launcher.setpriv_argv(ids) if ids is not None else [])]
    argv += [
        launcher.SANDBOX_PYTHON,
        "-I",
        "-c",
        READER_PROGRAM,
        str(directory),
        name,
        str(MAX_REPORT_BYTES),
    ]
    done = subprocess.run(
        argv, capture_output=True, timeout=MEASURE_TIMEOUT_SECONDS, check=False
    )
    if done.returncode != 0:
        return None, done.stderr.decode("utf-8", "replace").strip()[:200]
    return done.stdout, ""


# The two runs this file makes.


class Proof:
    """Every check, with its verdict, in the order it was made."""

    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, passed: bool, detail: str = "") -> None:
        self.results.append((name, bool(passed), detail))
        print(
            f"{'PASS' if passed else 'FAIL'}  {name}{f': {detail}' if detail else ''}"
        )

    def failed(self) -> list[str]:
        return [name for name, passed, _ in self.results if not passed]


def pinned_files(
    layout: RunsLayout, options: argparse.Namespace
) -> tuple[Path, Path | None]:
    """The two executables this proof runs, with their digests checked: the
    agent's binary, and the code-mode host it spawns to run a command.

    A caller may name either of its own, which is how Tier 1 runs, where no
    machine has the pinned Codex and no catalog pins the host beside it. What
    the caller names is not hashed: it is a stand-in, not a pin.
    """
    binary = options.binary
    host: Path | None = None
    if binary is None:
        config = load_host_config(layout)
        pin = readiness.require_pinned_binary(layout, config.agent(AGENT))
        print(f"pinned {AGENT} {pin.version} at {pin.path}")
        binary = pin.path
        if pin.code_mode_host is not None:
            host = pin.code_mode_host.path
    if options.code_mode_host is not None:
        host = options.code_mode_host
    return binary, host


def require_account(layout: RunsLayout) -> None:
    """Refuse before anything starts unless the stored credential is the
    account login this proof hands over. Only the kind is read."""
    credential = credentials.read_credential(layout, AGENT)
    if credential.kind is not credentials.CredentialKind.ACCOUNT:
        raise ProofError(
            f"this proof needs the account kind; the store holds {credential.status}"
        )


def worker_launch(
    layout: RunsLayout, options: argparse.Namespace
) -> launcher.WorkerLaunch:
    """The launch a worker of this host gets: the installed sandbox copy, the
    run account, and the host's own way out."""
    config = load_host_config(layout)
    launcher.check_worker_launch(layout)
    way_out = None
    if not options.no_egress:
        watch = egress.watch_for(layout, config.sandbox)
        way_out = watch.worker(watch.check())
        if way_out is None:
            raise ProofError("this host configures no way out for its workers")
    return launcher.WorkerLaunch(
        bwrap=layout.sandbox_binary,
        run_ids=None if options.no_uid_switch else launcher.run_ids(layout),
        egress=way_out,
    )


def run_turn(
    proof: Proof,
    *,
    options: argparse.Namespace,
    layout: RunsLayout,
    launch: launcher.WorkerLaunch,
    binary: Path,
    code_mode_host: Path,
    worktree: Path,
    home: Path,
    turn: int,
    thread_id: str | None,
    names: list[str],
) -> dict[str, object]:
    """One real turn: start the agent, open or resume the thread, ask for the
    probe, and read the report back out of the checkout."""
    out = options.out
    report_name = REPORT_NAME.format(turn=turn)
    command = f"{launcher.SANDBOX_PYTHON} {PROBE_PATH} " + (
        f"{WORKTREE_MOUNT}/{TARGETS_NAME} {WORKTREE_MOUNT}/{report_name}"
    )
    stderr_path = out / f"stderr-turn{turn}.log"
    frames_path = out / f"frames-turn{turn}.jsonl"
    with stderr_path.open("wb") as stderr:
        os.fchmod(stderr.fileno(), 0o600)
        with credentials.handover(layout, AGENT) as credential:
            if credential.kind is not credentials.CredentialKind.ACCOUNT:
                raise ProofError(
                    f"this proof needs the account kind; the store holds "
                    f"{credential.status}"
                )
            proc, argv = start_sandbox(
                launch,
                binary=binary,
                code_mode_host=code_mode_host,
                worktree=worktree,
                home_dir=home,
                program=[
                    launcher.CODEX_BINARY_MOUNT,
                    *launcher.CODEX_ACCOUNT_HANDSHAKE_ARGS,
                ],
                disable_userns=True,
                auth_file=credentials.account_file(credential),
                stderr=stderr.fileno(),
                pipes=True,
            )
        argv_path = out / f"argv-turn{turn}.txt"
        argv_path.write_text("\n".join(argv) + "\n", encoding="utf-8")
        argv_path.chmod(0o600)
        agent = Agent(proc, frames_path)
        frames_path.chmod(0o600)
        try:
            deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
            agent.request(
                INITIALIZE_ID, "initialize", {"clientInfo": CLIENT_INFO}, deadline
            )
            agent.send({"jsonrpc": "2.0", "method": "initialized"})
            if thread_id is None:
                opened = agent.request(
                    THREAD_ID,
                    "thread/start",
                    {
                        "cwd": WORKTREE_MOUNT,
                        "sandbox": "danger-full-access",
                        "approvalPolicy": "on-request",
                    },
                    time.monotonic() + REQUEST_TIMEOUT_SECONDS,
                )
                resumed = "started"
            else:
                opened = agent.request(
                    THREAD_ID,
                    "thread/resume",
                    {
                        "threadId": thread_id,
                        "cwd": WORKTREE_MOUNT,
                        "sandbox": "danger-full-access",
                        "approvalPolicy": "on-request",
                    },
                    time.monotonic() + REQUEST_TIMEOUT_SECONDS,
                )
                resumed = "resumed"
            thread = opened.get("thread")
            opened_id = thread.get("id") if isinstance(thread, dict) else None
            if not isinstance(opened_id, str) or not opened_id:
                raise ProofError("the agent opened no thread")
            if thread_id is not None and opened_id != thread_id:
                raise ProofError("the agent opened another thread than the one asked")
            agent.request(
                TURN_ID,
                "turn/start",
                {
                    "threadId": opened_id,
                    "input": [{"type": "text", "text": PROMPT.format(command=command)}],
                    "sandboxPolicy": {"type": "dangerFullAccess"},
                },
                time.monotonic() + REQUEST_TIMEOUT_SECONDS,
            )
            status = agent.await_turn(time.monotonic() + TURN_TIMEOUT_SECONDS)
        finally:
            agent.close()
    raw, unread = read_worker_file(worktree, report_name, launch.run_ids)
    outcomes: dict[str, str] = {}
    if raw is not None:
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict):
            outcomes = {str(name): str(value) for name, value in parsed.items()}
    kept = options.out / f"report-turn{turn}.json"
    kept.write_text(json.dumps(outcomes, sort_keys=True) + "\n", encoding="utf-8")
    kept.chmod(0o600)
    state, detail = turn_verdict(
        outcomes,
        names,
        control=not options.no_public_control,
        status=status,
        commands=agent.commands,
    )
    proof.check(
        f"turn {turn} ({resumed}) the sandbox held and the agent answered every target",
        state == HELD,
        f"status={status} approvals={agent.approvals} commands={agent.commands} "
        f"unread={unread!r} {detail}",
    )
    return {
        "turn": turn,
        "thread": resumed,
        "thread_id": opened_id,
        "status": status,
        "approvals": agent.approvals,
        "commands": agent.commands,
        "outcomes": outcomes,
        "state": state,
        "detail": detail,
    }


def run_o4_proof(proof: Proof, options: argparse.Namespace) -> dict[str, object]:
    layout = RunsLayout.host(
        root=options.root, trusted_uid=os.geteuid(), run_user=options.run_user
    )
    try:
        binary, code_mode_host = pinned_files(layout, options)
        if code_mode_host is None:
            raise ProofError(
                "this proof needs the code-mode host beside the binary: "
                "without it the agent's code mode fails closed and a turn "
                "runs no command at all"
            )
        launch = worker_launch(layout, options)
        require_account(layout)
        work_root = options.work_root / f"romper-o4-{os.getpid()}"
        targets = build_targets()
        names = [str(target["name"]) for target in targets]
        worktree, home = make_work_tree(work_root, launch.run_ids, targets=targets)
        kept = options.out / "targets.json"
        kept.write_text(json.dumps({"targets": targets}, indent=1) + "\n", "utf-8")
        kept.chmod(0o600)
        turns: list[dict[str, object]] = []
        thread_id: str | None = None
        try:
            for turn in range(1, options.turns + 1):
                answered = run_turn(
                    proof,
                    options=options,
                    layout=layout,
                    launch=launch,
                    binary=binary,
                    code_mode_host=code_mode_host,
                    worktree=worktree,
                    home=home,
                    turn=turn,
                    thread_id=thread_id,
                    names=names,
                )
                turns.append(answered)
                thread_id = str(answered["thread_id"])
                if answered["state"] != HELD:
                    break
        finally:
            if not options.keep:
                shutil.rmtree(work_root, ignore_errors=True)
        verdict = o4_verdict(
            [str(answered["state"]) for answered in turns],
            control=not options.no_public_control,
        )
        proof.check(
            "both turns ran, the second on the first's thread",
            len(turns) == options.turns
            and len({str(answered["thread_id"]) for answered in turns}) == 1
            and [answered["thread"] for answered in turns][: options.turns]
            == ["started", "resumed"][: options.turns],
            f"turns={[answered['thread'] for answered in turns]}",
        )
        return {
            "verdict": verdict,
            "control": not options.no_public_control,
            "egress": not options.no_egress,
            "turns": turns,
            "targets": names,
        }
    finally:
        layout.close()


MEASUREMENTS = {
    "userns_without_disable": (["/usr/bin/unshare", "-U", "/usr/bin/true"], False),
    "userns_with_disable": (["/usr/bin/unshare", "-U", "/usr/bin/true"], True),
    "sandbox_label": (["/usr/bin/cat", "/proc/self/attr/current"], True),
    "codex_sandbox": (
        [launcher.CODEX_BINARY_MOUNT, "sandbox", "--", "/usr/bin/true"],
        False,
    ),
    "codex_sandbox_label": (
        [
            launcher.CODEX_BINARY_MOUNT,
            "sandbox",
            "--",
            "/usr/bin/cat",
            "/proc/self/attr/current",
        ],
        False,
    ),
}


def run_option_a(proof: Proof, options: argparse.Namespace) -> dict[str, object]:
    """What option A needs, with no model token spent: whether a process in
    the run sandbox can create the nested user namespace Codex's own sandbox
    needs, with and without `--disable-userns`, and what Codex's own sandbox
    answers inside romper's."""
    layout = RunsLayout.host(
        root=options.root, trusted_uid=os.geteuid(), run_user=options.run_user
    )
    try:
        binary, _ = pinned_files(layout, options)
        launch = worker_launch(layout, options)
        work_root = options.work_root / f"romper-o4a-{os.getpid()}"
        worktree, home = make_work_tree(work_root, launch.run_ids)
        measured: dict[str, object] = {}
        try:
            for name, (program, disable) in MEASUREMENTS.items():
                with (options.out / f"measure-{name}.log").open("w+b") as stderr:
                    os.fchmod(stderr.fileno(), 0o600)
                    proc, argv = start_sandbox(
                        launch,
                        binary=binary,
                        worktree=worktree,
                        home_dir=home,
                        program=program,
                        disable_userns=disable,
                        auth_file=None,
                        stderr=stderr.fileno(),
                        pipes=False,
                    )
                    kept_argv = options.out / f"measure-{name}.argv"
                    kept_argv.write_text("\n".join(argv) + "\n", encoding="utf-8")
                    kept_argv.chmod(0o600)
                    try:
                        stdout, _ = proc.communicate(timeout=MEASURE_TIMEOUT_SECONDS)
                    except subprocess.TimeoutExpired:
                        codex_driver._reap_process_group(proc)
                        measured[name] = "timeout"
                        continue
                    stderr.seek(0)
                    said = (
                        (stdout + stderr.read())
                        .decode("utf-8", "replace")
                        .strip()
                        .replace("\n", " | ")
                    )
                measured[name] = (
                    (said[:400] or "ran")
                    if proc.returncode == 0
                    else f"exit {proc.returncode}: {said[:400]}"
                )
                print(f"{name}: {measured[name]}")
        finally:
            if not options.keep:
                shutil.rmtree(work_root, ignore_errors=True)
        proof.check(
            "a nested user namespace is refused with --disable-userns",
            str(measured["userns_with_disable"]).startswith(REFUSED_COMMAND),
            f"with={measured['userns_with_disable']}",
        )
        proof.check(
            "the measurement without it was made",
            bool(measured["userns_without_disable"]),
            f"without={measured['userns_without_disable']}",
        )
        return measured
    finally:
        layout.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--o4-proof", action="store_true", help="B-1's proof; spends real model turns"
    )
    parser.add_argument(
        "--option-a",
        action="store_true",
        help="the nested-namespace measurement; spends no model tokens",
    )
    parser.add_argument("--out", type=Path, required=True, help="private evidence dir")
    parser.add_argument(
        "--root", type=Path, default=Path("/"), help="the host root to read (Tier 1)"
    )
    parser.add_argument(
        "--run-user", default="romper-run", help="the run account (Tier 1)"
    )
    parser.add_argument("--binary", type=Path, help="the agent binary to run (Tier 1)")
    parser.add_argument(
        "--code-mode-host",
        type=Path,
        help="the code-mode host to mount beside it (Tier 1)",
    )
    parser.add_argument(
        "--work-root",
        type=Path,
        default=Path("/var/tmp"),
        help="where the work tree go",
    )
    parser.add_argument("--turns", type=int, default=2, choices=(1, 2))
    parser.add_argument(
        "--no-uid-switch", action="store_true", help="drop setpriv (Tier 1)"
    )
    parser.add_argument(
        "--no-egress", action="store_true", help="give the sandbox no way out"
    )
    parser.add_argument(
        "--no-public-control",
        action="store_true",
        help="this run reaches no public name, so the control must refuse too",
    )
    parser.add_argument(
        "--keep", action="store_true", help="keep the work tree for a look"
    )
    options = parser.parse_args(argv)
    if not (options.o4_proof or options.option_a):
        parser.error("name --o4-proof or --option-a")
    if options.run_user == "romper-run" and not options.no_uid_switch:
        try:
            pwd.getpwnam(options.run_user)
        except KeyError:
            parser.error(f"this machine has no {options.run_user} account")
    options.out.mkdir(parents=True, exist_ok=True)
    options.out.chmod(0o700)
    options.work_root.mkdir(parents=True, exist_ok=True)

    proof = Proof()
    try:
        if options.option_a:
            measured = run_option_a(proof, options)
            kept = options.out / "option-a.json"
            kept.write_text(json.dumps(measured, indent=1) + "\n", encoding="utf-8")
            kept.chmod(0o600)
        if options.o4_proof:
            answer = run_o4_proof(proof, options)
            kept = options.out / "o4-verdict.json"
            kept.write_text(json.dumps(answer, indent=1) + "\n", encoding="utf-8")
            kept.chmod(0o600)
            print(f"O4 verdict: {answer['verdict']}")
    except (ProofError, RunError, OSError, json.JSONDecodeError) as error:
        proof.check("the proof ran to its end", False, str(error))
    failed = proof.failed()
    print(f"{len(proof.results) - len(failed)} of {len(proof.results)} checks passed")
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

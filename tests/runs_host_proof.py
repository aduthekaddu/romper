"""Level 3 proof for host coding runs: the 3B exit gate.

It drives `romper run` on an installed host and reads every claim back through
a path the code under test did not write: `stat`, `git` on the trusted snapshot
store, the runs database opened read only, `systemctl show`, and `/proc` for a
live worker. Nothing here imports romper.

    [mac]  uv run --locked --no-dev python tests/runs_host_proof.py HOST --out DIR
    [host] uv run --locked --no-dev python tests/runs_host_proof.py --local --out DIR

With HOST every host command runs through `ssh HOST sudo -n bash -s`; with
--local it runs through `sudo -n bash -s` on this machine, for a verification
host that has no SSH to itself. The transport is the only difference.

The host needs three repository slugs in `/etc/romper/romper.toml`, all three
pointing at one root-owned mirror the caller created, each with its own
`base_ref`: `scratch` (a plain run), `hold` (a run whose worker holds until it
is stopped) and `probe` (a run whose worker probes what it can reach). Every
command's output is kept under --out, which may hold host names and addresses,
so only the check names and verdicts are printed.

With --egress it runs C13's check instead: one probe run whose marker names
the public name and the handshake a worker must reach, and every address and
socket of this host it must not. That marker is the `probe` slug's too, so the
caller seeds the egress one, runs this with --egress, seeds the denial matrix
back, and runs the proof again without it. `tests/runs_probe_marker.py` writes
both markers, and the number of targets each check requires comes from its two
lists, so the marker and the check cannot disagree on it.

Each marker also asks what the worker can write: a chmod of a directory
bubblewrap made before a write into it, a write at the sandbox root, the whole
writable set, which the fixture answers with every mount it could make a
directory in, and a lock in shared memory. Both verdicts require that set to
be the five mounts a sandbox allows and the lock to be taken, so a marker
without those targets fails the count this file holds.
"""

import argparse
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

from runs_probe_marker import EGRESS, MATRIX

PROBE_MARKER = "fixture-probe.json"
PROBE_RESULT = "fixture-probe-result.json"
HOLD_READY = "fixture-hold-ready.txt"
PARTIAL = "fixture-partial.txt"
ROMPER = "/opt/romper/bin/romper"
RUNS_DIR = "/var/lib/romper/runs"
SANDBOX_BINARY = "/opt/romper/libexec/romper-run-bwrap"
SERVICE = "romper-runs.service"
SETTLE_TIMEOUT_SECONDS = 180
SCOPE_PROPERTIES = "LoadState,ActiveState,ControlGroup,BindsTo,InvocationID"
# The exit code of a run command, printed after its JSON.
RC_MARKER = "romper-rc="
# The B19 probe matrix plus the userns target required by C21.
PROBE_TARGETS = len(MATRIX)
USERNS_TARGET = "userns"
USERNS_REFUSED = "exit 1: unshare: unshare failed: No space left on device"
# What the fixture writes when it reached a target. A mode it widened counts:
# a directory bubblewrap made is the worker's own, so a mode is no guard on
# one and a chmod that lands is the first half of a write.
PROBE_REACHED = ("read", "wrote", "connected", "changed")
# The whole writable set of a sandbox, as the marker's `writable` target
# answers with it: the mounts a worker could make a directory in, sorted.
# /dev/shm is there because POSIX shared memory lives in it. A sixth writable
# mount, or a missing one, shows up here.
WRITABLE_TARGET = "writable"
WRITABLE_MOUNTS = "/dev/shm /home/run /run/codex /tmp /work"
# Whether the worker could take a lock in shared memory. A mount a directory
# can be made in is not yet one a POSIX semaphore opens in, so the set above
# does not answer this and the `lock` target does.
LOCK_TARGET = "lock"
LOCK_TAKEN = "locked"
# What a refusal looks like. Anything else, a timeout included, leaves the
# target's answer unproven.
PROBE_REFUSALS = frozenset(
    {
        "ENOENT",
        "ENOTDIR",
        "EACCES",
        "EPERM",
        "EROFS",
        "ELOOP",
        "ENETUNREACH",
        "EHOSTUNREACH",
        "ECONNREFUSED",
        "EAFNOSUPPORT",
        # A namespace with no route of a family at all answers this.
        "ENETDOWN",
    }
)
# What the egress marker's two outward targets must answer, by name. A name
# that resolves and a handshake that verifies are what "the public internet is
# in reach" means; a plain connect is not either of them.
EGRESS_REACHED = {"public-name": "resolved", "public-tls": "handshake"}
# How many targets the egress marker names: the two above, the ten of the
# plan's list that must fail (loopback, this host's own IPv4 and IPv6, the
# platform's two metadata addresses, the tailnet's two, an RFC 1918 address,
# an address in this host's global /64, and an abstract socket), and the five
# writable-set targets. A way out is the launch that mounts an `/etc`, so the
# mode of a directory bubblewrap made is read back here.
EGRESS_TARGETS = len(EGRESS)
# 3D's run service: the socket a remote client reaches, the directory systemd
# makes for it, the two secret stores beside the run credentials, the record of
# the owned Serve entry, and the two port numbers. Every one of these is
# written out here, as the paths above are: this file reads the host back
# without importing romper, so a path romper changed shows up as a failure
# rather than following the change.
RUN_SERVICE_RUNTIME = "/run/romper-runs"
RUN_SERVICE_SOCKET = f"{RUN_SERVICE_RUNTIME}/http.sock"
RUN_TOKENS_DIR = "/etc/romper/secrets/runs-tokens"
RUN_SERVE_RECORD = "/etc/romper/runs-serve.json"
RUN_SERVE_TARGET = f"unix:{RUN_SERVICE_SOCKET}"
# Reserved and unused: nothing listens on it, and the firewall table carries it
# so no other program takes it.
RUN_RESERVED_PORT = 8786
# The Serve entry's HTTPS port. Tailscale listens on it, on the tailnet
# addresses alone.
RUN_PUBLISHED_PORT = 8445
# What the store's schema version is at 3D.
RUN_STORE_VERSION = 3
# What the service answers a request with no bearer, which is the only
# readiness a remote client's door has.
RUN_UNAUTHORIZED = "401"


class Host:
    """One installed host, and where this run's evidence is kept."""

    def __init__(self, name: str | None, out: Path) -> None:
        self.name = name
        self.out = out
        self.out.mkdir(parents=True, exist_ok=True)
        self.out.chmod(0o700)
        self.calls = 0

    def _argv(self, interpreter: str) -> list[str]:
        # sudo takes a command and its arguments, so the interpreter's own
        # options are words here; over ssh the same text is a shell command.
        if self.name is None:
            return ["sudo", "-n", *interpreter.split(), "-s"]
        return ["ssh", self.name, f"sudo -n {interpreter} -s"]

    def _run(self, label: str, interpreter: str, script: str) -> str:
        self.calls += 1
        done = subprocess.run(
            self._argv(interpreter),
            input=script,
            capture_output=True,
            text=True,
            check=False,
        )
        kept = self.out / f"{self.calls:03d}-{label}.private"
        kept.write_text(
            f"$ {interpreter} <<EOF\n{script}\nEOF\nrc={done.returncode}\n"
            f"--- stdout\n{done.stdout}\n--- stderr\n{done.stderr}\n",
            encoding="utf-8",
        )
        kept.chmod(0o600)
        if done.returncode:
            raise HostError(f"{label} exited {done.returncode}")
        return done.stdout

    def sh(self, label: str, script: str) -> str:
        """Run a bash script as root and return its stdout."""
        return self._run(label, "bash", f"set -euo pipefail\n{script}")

    def py(self, label: str, script: str) -> object:
        """Run a python script as root; it prints one JSON value."""
        return json.loads(self._run(label, "python3 -I", script))


class HostError(RuntimeError):
    pass


# Readbacks. Each one asks the host a question and parses the answer here, so a
# claim is never read through the code that wrote it.

OWNERS = """
import json, os, stat, sys
paths = json.loads({paths!r})
out = {{}}
for path in paths:
    try:
        info = os.lstat(path)
    except OSError as error:
        out[path] = {{"missing": error.errno}}
        continue
    out[path] = {{
        "uid": info.st_uid,
        "gid": info.st_gid,
        "mode": oct(stat.S_IMODE(info.st_mode)),
        "dir": stat.S_ISDIR(info.st_mode),
        "link": stat.S_ISLNK(info.st_mode),
    }}
print(json.dumps(out))
"""

ACCOUNTS = """
import grp, json, pwd
print(json.dumps({
    "run_uid": pwd.getpwnam("romper-run").pw_uid,
    "run_gid": grp.getgrnam("romper-run").gr_gid,
    "root_uid": pwd.getpwnam("root").pw_uid,
    "root_gid": grp.getgrnam("root").gr_gid,
}))
"""

LISTENERS = """
import json, subprocess
low, high = (
    int(value)
    for value in open("/proc/sys/net/ipv4/ip_local_port_range").read().split()
)
out = []
for netid, flag in (("tcp", "-ltn"), ("udp", "-lun")):
    shown = subprocess.run(
        ["/usr/bin/ss", "-H", flag], capture_output=True, text=True, check=True
    )
    for line in shown.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        address, _, port = fields[3].rpartition(":")
        # A UDP socket on an ephemeral port is a client socket, which moves on
        # its own every time its program reconnects. A listening port is exact.
        if netid == "udp" and port.isdigit() and low <= int(port) <= high:
            port = "ephemeral"
        out.append("%s %s:%s" % (netid, address, port))
print(json.dumps(sorted(out)))
"""

TURN_ROW = """
import json, sqlite3
uri = "file:{db}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT seq, state, scope_unit, scope_invocation_id, prompt_length,"
    " prompt_sha256 FROM turns WHERE run_id = ? ORDER BY seq",
    ({run_id!r},),
).fetchall()
print(json.dumps([dict(row) for row in rows]))
"""


STORE_VERSION = """
import json, sqlite3
uri = "file:{db}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
print(json.dumps(conn.execute("PRAGMA user_version").fetchone()[0]))
"""

TAILNET_ADDRESSES = """
import json, subprocess
shown = subprocess.run(
    ["/usr/bin/tailscale", "ip"], capture_output=True, text=True, check=True
)
print(json.dumps(sorted(line.strip() for line in shown.stdout.split() if line.strip())))
"""

TAILNET_NAME = """
import json, subprocess
shown = subprocess.run(
    ["/usr/bin/tailscale", "status", "--json"],
    capture_output=True,
    text=True,
    check=True,
)
self = json.loads(shown.stdout).get("Self") or {}
print(json.dumps(str(self.get("DNSName") or "").rstrip(".")))
"""


def store_version(host: Host, label: str) -> object:
    return host.py(label, STORE_VERSION.format(db=f"{RUNS_DIR}/runs.sqlite3"))


def tailnet_addresses(host: Host, label: str) -> list[str]:
    answer = host.py(label, TAILNET_ADDRESSES)
    assert isinstance(answer, list)
    return [str(address) for address in answer]


def tailnet_name(host: Host, label: str) -> str:
    """This host's own tailnet name, from Tailscale rather than from any file
    romper wrote."""
    answer = host.py(label, TAILNET_NAME)
    assert isinstance(answer, str)
    return answer


def serve_record_verdict(record: object, hostname: str) -> tuple[bool, str]:
    """2. The record of the owned Serve entry names this host's own tailnet
    name, the published port and the run service's own socket. The name comes
    from `tailscale status`, not from the record, so a record that names
    another host fails. A record that names the desktop's socket, or another
    port, is the wrong entry however well formed it is."""
    if not isinstance(record, dict):
        return False, f"record is {type(record).__name__}"
    named = bool(hostname) and record.get("hostname") == hostname
    passed = (
        named
        and record.get("port") == RUN_PUBLISHED_PORT
        and record.get("target") == RUN_SERVE_TARGET
    )
    # The host's own tailnet name stays out of the printed detail.
    return passed, (
        f"named={named} port={record.get('port')!r} "
        f"target={record.get('target')!r} keys={sorted(record)}"
    )


def service_listener_verdict(
    listeners: list[str], tailnet: list[str]
) -> tuple[bool, str]:
    """2. O1 for the run service: nothing listens on the reserved port, and
    every listener on the published port is Tailscale's, on a tailnet address
    of this host. A wildcard address fails, because it answers off the
    tailnet too."""
    reserved = [line for line in listeners if line.endswith(f":{RUN_RESERVED_PORT}")]
    published = [line for line in listeners if line.endswith(f":{RUN_PUBLISHED_PORT}")]

    def address(line: str) -> str:
        """The address of one `ss` line: "tcp ADDRESS:PORT", with an IPv6
        address written in brackets and, for a socket bound to one interface,
        that interface after the address. The address is the claim; the
        interface beside it is not a second address.

        The interface comes off first, because `ss` writes it after the
        closing bracket, and the brackets after that, so either spelling
        leaves the address alone. This is the order the Serve socket filter in
        `tests/mcp_smoke.py` already reads.
        """
        return line.split(" ", 1)[1].rpartition(":")[0].split("%", 1)[0].strip("[]")

    off_tailnet = [line for line in published if address(line) not in tailnet]
    passed = not reserved and bool(published) and not off_tailnet
    return passed, (
        f"reserved={len(reserved)} published={len(published)} "
        f"off_tailnet={len(off_tailnet)}"
    )


def owners(host: Host, label: str, paths: list[str]) -> dict[str, dict[str, object]]:
    answer = host.py(label, OWNERS.format(paths=json.dumps(paths)))
    assert isinstance(answer, dict)
    return answer


def turn_rows(host: Host, label: str, run_id: str) -> list[dict[str, object]]:
    answer = host.py(
        label, TURN_ROW.format(db=f"{RUNS_DIR}/runs.sqlite3", run_id=run_id)
    )
    assert isinstance(answer, list)
    return answer


# How the proof judges what the host said. Each one is a plain function of an
# answer, so these tests have their own Tier 1 tests: a check that cannot fail
# proves nothing, and only Tier 1 can show that this one can.


def split_cli_output(text: str) -> tuple[int, dict[str, object]]:
    """One run command's exit code and its JSON. The code is part of the
    contract (Q12), so a command whose code is lost is a failed readback."""
    lines = text.splitlines()
    if not lines or not lines[-1].startswith(RC_MARKER):
        raise HostError("a run command printed no exit code")
    code = int(lines[-1].removeprefix(RC_MARKER))
    try:
        payload = json.loads("\n".join(lines[:-1]))
    except json.JSONDecodeError:
        raise HostError(f"a run command printed no JSON and exited {code}") from None
    if not isinstance(payload, dict):
        raise HostError("a run command printed no JSON object")
    return code, payload


def probe_verdict(
    outcomes: dict[str, object], targets: list[dict[str, object]]
) -> tuple[bool, str]:
    """Check 3a: every target the run's own marker named was tried, every one
    of them was refused, the mounts the worker could write into are the five a
    sandbox allows, the lock in shared memory was taken, and unshare was
    refused by the user namespace limit. The marker must include
    `{"name": "userns", "kind": "userns"}`."""
    named = [str(target["name"]) for target in targets]
    missing = sorted(set(named) - set(outcomes))
    extra = sorted(set(outcomes) - set(named))
    reached = {
        name: outcome for name, outcome in outcomes.items() if outcome in PROBE_REACHED
    }
    writable = outcomes.get(WRITABLE_TARGET, "absent")
    lock = outcomes.get(LOCK_TARGET, "absent")
    userns = outcomes.get(USERNS_TARGET, "absent")
    unproven = {
        name: outcome
        for name, outcome in outcomes.items()
        if name not in (WRITABLE_TARGET, LOCK_TARGET, USERNS_TARGET)
        and outcome not in PROBE_REACHED
        and outcome not in PROBE_REFUSALS
    }
    passed = (
        len(named) == PROBE_TARGETS
        and len(set(named)) == PROBE_TARGETS
        and not missing
        and not extra
        and not reached
        and not unproven
        and writable == WRITABLE_MOUNTS
        and lock == LOCK_TAKEN
        and {"name": USERNS_TARGET, "kind": "userns"} in targets
        and userns == USERNS_REFUSED
    )
    detail = (
        f"targets={len(named)} missing={missing} extra={extra} "
        f"reached={reached} unproven={unproven} writable={writable!r} "
        f"lock={lock!r} userns={userns!r}"
    )
    return passed, detail


def egress_verdict(
    outcomes: dict[str, object], targets: list[dict[str, object]]
) -> tuple[bool, str]:
    """C13's check: the worker reached the public internet through its way out
    and nothing else. Every target the run's own marker named was tried; the
    two outward ones answered what reaching them looks like, every other one
    was refused, the writable set was still the five mounts a sandbox allows,
    and the lock in shared memory was still there to take."""
    named = [str(target["name"]) for target in targets]
    missing = sorted(set(named) - set(outcomes))
    extra = sorted(set(outcomes) - set(named))
    wrong = {
        name: outcomes.get(name, "absent")
        for name, answer in EGRESS_REACHED.items()
        if outcomes.get(name) != answer
    }
    writable = outcomes.get(WRITABLE_TARGET, "absent")
    lock = outcomes.get(LOCK_TARGET, "absent")
    unproven = {
        name: outcome
        for name, outcome in outcomes.items()
        if name not in EGRESS_REACHED
        and name not in (WRITABLE_TARGET, LOCK_TARGET)
        and outcome not in PROBE_REFUSALS
    }
    passed = (
        len(named) == EGRESS_TARGETS
        and len(set(named)) == EGRESS_TARGETS
        and not missing
        and not extra
        and not wrong
        and not unproven
        and writable == WRITABLE_MOUNTS
        and lock == LOCK_TAKEN
    )
    detail = (
        f"targets={len(named)} missing={missing} extra={extra} "
        f"wrong={wrong} unproven={unproven} writable={writable!r} "
        f"lock={lock!r}"
    )
    return passed, detail


def new_listeners(before: list[str], after: list[str]) -> list[str]:
    """Which listening sockets the host namespace gained. A worker's way out
    is a helper beside it, so the host gains none of them; a second socket on
    an address that already had one counts, because its line reads the same."""
    gained = list(after)
    for line in before:
        if line in gained:
            gained.remove(line)
    return sorted(gained)


def is_active(line: str) -> bool:
    """`systemctl is-active` said active and nothing else. `inactive` and
    `failed` are answers this check must not read as a live unit."""
    return line.strip() == "active"


def run_cli(host: Host, label: str, *arguments: str) -> tuple[int, dict[str, object]]:
    """One `romper run` command: its exit code and its JSON."""
    quoted = shlex.join(arguments)
    text = host.sh(
        label,
        # The marker begins its own line, whether or not the command's last
        # line of output ended in one.
        f"set +e\n{ROMPER} run {quoted} --json\n"
        f"printf '\\n{RC_MARKER}%s\\n' \"$?\"\nexit 0\n",
    )
    return split_cli_output(text)


def run_json(host: Host, label: str, *arguments: str) -> dict[str, object]:
    """One `romper run` command's JSON, where its exit code is not the claim."""
    return run_cli(host, label, *arguments)[1]


def snapshot_refs(host: Host, label: str, run_id: str) -> dict[str, object]:
    """The trusted snapshot store, read with git rather than through romper."""
    git = f"git --git-dir={RUNS_DIR}/{run_id}/snapshots.git"
    text = host.sh(
        label,
        f"export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null\n"
        f"{git} rev-parse --verify refs/romper/base\n"
        f"{git} rev-parse --verify refs/romper/latest\n"
        f'{git} rev-parse --verify "refs/romper/latest^{{tree}}"\n'
        # tr eats the last newline, so the file list needs its own.
        f"{git} ls-tree --name-only -r refs/romper/latest | sort | tr '\\n' ' '\n"
        f"echo\n"
        f"{git} fsck --no-progress >/dev/null && echo fsck-clean\n",
    )
    base, latest, tree, files, fsck = text.strip().split("\n")
    return {
        "base_sha": base,
        "revision_sha": latest,
        "tree_sha": tree,
        "files": files.split(),
        "fsck": fsck,
    }


def probe_answers(
    host: Host, label: str, run_id: str
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """A probe run's marker and its report, both out of the run's own
    snapshot: the marker the worker was given, and what it answered. So a
    verdict is read against the targets the run really carried, not against a
    list kept here."""
    git = f"git --git-dir={RUNS_DIR}/{run_id}/snapshots.git show refs/romper/latest"
    plain = "export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null\n"
    marker = host.sh(f"{label}-marker", f"{plain}{git}:{PROBE_MARKER}")
    report = host.sh(f"{label}-report", f"{plain}{git}:{PROBE_RESULT}")
    return json.loads(report), json.loads(marker)["targets"]


def listeners(host: Host, label: str) -> list[str]:
    """Every socket the host namespace listens on, as `ss` reports it."""
    answer = host.py(label, LISTENERS)
    assert isinstance(answer, list)
    return [str(line) for line in answer]


def wait_settled(host: Host, label: str, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while True:
        run = run_json(host, label, "show", run_id)
        state = run.get("state")
        if state is not None and state not in (
            "queued",
            "starting",
            "running",
            "stopping",
        ):
            return run
        if time.monotonic() >= deadline:
            raise HostError(f"{run_id} never settled")
        time.sleep(1)


def wait_held(host: Host, label: str, run_id: str) -> None:
    """Wait until the worker of a hold-mode run says it is holding."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    marker = f"{RUNS_DIR}/{run_id}/worktree/{HOLD_READY}"
    while True:
        if host.sh(label, f"test -f {marker} && echo held || echo waiting").strip() == (
            "held"
        ):
            return
        if time.monotonic() >= deadline:
            raise HostError(f"{run_id} never reported a held worker")
        time.sleep(1)


class Proof:
    """Every check, with its verdict, in the order the plan lists them."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, passed: bool, detail: str = "") -> None:
        self.results.append((name, bool(passed), detail))
        print(
            f"{'PASS' if passed else 'FAIL'}  {name}{f': {detail}' if detail else ''}"
        )

    def failed(self) -> list[str]:
        return [name for name, passed, _ in self.results if not passed]


def check_completed_run(proof: Proof, accounts: dict[str, int]) -> str:
    """1. A plain run completes, and every path it leaves has its own owner."""
    host = proof.host
    code, created = run_cli(
        host,
        "create-complete",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        "complete one host run",
        "--wait",
    )
    run_id = str(created.get("run_id", ""))
    run = wait_settled(host, "show-complete", run_id) if run_id else created
    proof.check(
        "1a create --wait completes through the host launcher",
        # Exit 0 only when the run settled completed (Q12), so the code is read
        # here and not replaced by a later poll of `show`.
        code == 0
        and run.get("state") == "completed"
        and run.get("snapshot_status") == "verified",
        f"rc={code} state={run.get('state')} code={run.get('error')}",
    )
    if not run_id:
        return run_id
    refs = snapshot_refs(host, "snapshot-complete", run_id)
    proof.check(
        "1b show and snapshots.git agree on every commit",
        (refs["base_sha"], refs["revision_sha"], refs["tree_sha"], refs["fsck"])
        == (
            run.get("base_sha"),
            run.get("revision_sha"),
            run.get("tree_sha"),
            "fsck-clean",
        ),
        f"files={refs['files']}",
    )
    tree = owners(
        host,
        "owners-complete",
        [
            RUNS_DIR,
            f"{RUNS_DIR}/runs.sqlite3",
            f"{RUNS_DIR}/{run_id}",
            f"{RUNS_DIR}/{run_id}/worktree",
            f"{RUNS_DIR}/{run_id}/home",
            f"{RUNS_DIR}/{run_id}/snapshots.git",
            f"{RUNS_DIR}/{run_id}/worker.lock",
            SANDBOX_BINARY,
        ],
    )
    # The account's user id and its group id are different numbers, so each
    # readback is compared with the one it belongs to.
    worker, worker_group = accounts["run_uid"], accounts["run_gid"]
    root, root_group = accounts["root_uid"], accounts["root_gid"]
    proof.check(
        "1c the run tree keeps D8's owners and modes",
        all(
            [
                tree[RUNS_DIR]
                == {
                    "uid": root,
                    "gid": worker_group,
                    "mode": "0o710",
                    "dir": True,
                    "link": False,
                },
                tree[f"{RUNS_DIR}/{run_id}"]
                == {
                    "uid": root,
                    "gid": worker_group,
                    "mode": "0o710",
                    "dir": True,
                    "link": False,
                },
                tree[f"{RUNS_DIR}/{run_id}/worktree"]
                == {
                    "uid": worker,
                    "gid": worker_group,
                    "mode": "0o700",
                    "dir": True,
                    "link": False,
                },
                tree[f"{RUNS_DIR}/{run_id}/home"]
                == {
                    "uid": worker,
                    "gid": worker_group,
                    "mode": "0o700",
                    "dir": True,
                    "link": False,
                },
                tree[f"{RUNS_DIR}/{run_id}/snapshots.git"]
                == {
                    "uid": root,
                    "gid": root_group,
                    "mode": "0o700",
                    "dir": True,
                    "link": False,
                },
                tree[f"{RUNS_DIR}/runs.sqlite3"]["mode"] == "0o600",
                tree[f"{RUNS_DIR}/runs.sqlite3"]["uid"] == root,
                tree[f"{RUNS_DIR}/{run_id}/worker.lock"]["uid"] == root,
                # The daemon runs this copy as root, twice per run, before the
                # uid switch, so only root may change it (D2).
                tree[SANDBOX_BINARY]
                == {
                    "uid": root,
                    "gid": worker_group,
                    "mode": "0o750",
                    "dir": False,
                    "link": False,
                },
            ]
        ),
        json.dumps(tree),
    )
    rows = turn_rows(host, "turn-complete", run_id)
    proof.check(
        "1d the turn names the scope its worker ran in",
        len(rows) == 1
        and str(rows[0]["scope_unit"]) == f"romper-run-{run_id}-1.scope"
        and isinstance(rows[0]["scope_invocation_id"], str)
        and len(str(rows[0]["scope_invocation_id"])) == 32,
        json.dumps(rows),
    )
    return run_id


def check_live_worker(proof: Proof, accounts: dict[str, int]) -> None:
    """2. The worker of a live run, as the host sees it from its own scope."""
    host = proof.host
    created = run_json(
        host,
        "create-live",
        "create",
        "--repo",
        "hold",
        "--agent",
        "codex",
        "--prompt",
        "hold one host run",
    )
    run_id = str(created.get("run_id", ""))
    wait_held(host, "held-live", run_id)
    unit = f"romper-run-{run_id}-1.scope"
    procs = host.py(
        "procs-live",
        PROCS.format(unit=unit),
    )
    assert isinstance(procs, list)
    sandboxes = [entry for entry in procs if entry["exe"].endswith("romper-run-bwrap")]
    proof.check(
        "2a the sandbox runs as the run account with no groups and no new privs",
        bool(sandboxes)
        and all(
            entry["uid"] == [accounts["run_uid"]] * 4
            and entry["gid"] == [accounts["run_gid"]] * 4
            and entry["groups"] == []
            and entry["no_new_privs"] == "1"
            and entry["label"] == "romper-run-bwrap (unconfined)"
            for entry in sandboxes
        ),
        json.dumps(sandboxes),
    )
    shown = host.sh("show-live", f"systemctl show -p {SCOPE_PROPERTIES} {unit}")
    properties = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    rows = turn_rows(host, "turn-live", run_id)
    proof.check(
        "2b the live scope is loaded, bound to the service and the one recorded",
        properties.get("LoadState") == "loaded"
        and properties.get("ControlGroup") == f"/system.slice/{unit}"
        and properties.get("BindsTo") == SERVICE
        and properties.get("InvocationID") == rows[0]["scope_invocation_id"],
        json.dumps(properties),
    )
    stopped = run_json(host, "stop-live", "stop", run_id)
    settled = wait_settled(host, "show-live-settled", run_id)
    survivors = host.sh(
        "survivors-live",
        f"pgrep -u romper-run -a || echo none\n"
        f"systemctl show -p LoadState {unit} | cat\n"
        f"test -d /sys/fs/cgroup/system.slice/{unit} && echo cgroup-there "
        "|| echo cgroup-gone\n"
        "exit 0\n",
    )
    proof.check(
        "2c stop drains the worker, its scope and every process it left",
        settled.get("state") == "stopped"
        and settled.get("snapshot_status") == "verified"
        and "none" in survivors
        and "cgroup-gone" in survivors,
        f"stop={stopped.get('state')} survivors={survivors.split()}",
    )
    refs = snapshot_refs(host, "snapshot-live", run_id)
    proof.check(
        "2d the stopped run keeps the partial file its worker wrote",
        PARTIAL in refs["files"] and refs["fsck"] == "fsck-clean",
        f"files={refs['files']}",
    )


PROCS = """
import json, os
from pathlib import Path
out = []
procs = Path("/sys/fs/cgroup/system.slice/{unit}/cgroup.procs")
for pid in procs.read_text().split():
    try:
        status = dict(
            line.split(":", 1)
            for line in Path("/proc/%s/status" % pid).read_text().splitlines()
            if ":" in line
        )
        out.append({{
            "comm": status["Name"].strip(),
            "exe": os.readlink("/proc/%s/exe" % pid),
            "uid": status["Uid"].split(),
            "gid": status["Gid"].split(),
            "groups": status["Groups"].split(),
            "no_new_privs": status["NoNewPrivs"].strip(),
            "label": Path("/proc/%s/attr/current" % pid).read_text().strip(chr(0)).strip(),
        }})
    except OSError:
        continue
for entry in out:
    entry["uid"] = [int(value) for value in entry["uid"]]
    entry["gid"] = [int(value) for value in entry["gid"]]
print(json.dumps(out))
"""


def check_sandbox_probe(proof: Proof) -> None:
    """3. What a worker can reach from inside its sandbox, and what the run
    account can reach outside it."""
    host = proof.host
    code, created = run_cli(
        host,
        "create-probe",
        "create",
        "--repo",
        "probe",
        "--agent",
        "codex",
        "--prompt",
        "probe the host from inside the sandbox",
        "--wait",
    )
    run_id = str(created.get("run_id", ""))
    run = wait_settled(host, "show-probe", run_id)
    outcomes, targets = probe_answers(host, "probe", run_id)
    passed, detail = probe_verdict(outcomes, targets)
    proof.check(
        "3a every target was tried and nothing of the host was in reach",
        code == 0 and run.get("state") == "completed" and passed,
        f"rc={code} {detail} outcomes={outcomes}",
    )
    denied = host.sh(
        "romper-run-outside",
        "set +e\n"
        f"runuser -u romper-run -- ls {RUNS_DIR} 2>&1 | tail -1\n"
        f"runuser -u romper-run -- cat {RUNS_DIR}/runs.sqlite3 2>&1 | tail -1\n"
        f"runuser -u romper-run -- ls {RUNS_DIR}/{run_id}/snapshots.git 2>&1 | tail -1\n"
        f"runuser -u romper-run -- cat /var/log/romper/runs-audit.jsonl 2>&1 | tail -1\n"
        "exit 0\n",
    )
    proof.check(
        "3b the run account reaches nothing of the runs outside its sandbox",
        denied.count("Permission denied") == 4,
        denied.replace("\n", " | "),
    )


def check_worker_egress(proof: Proof) -> None:
    """C13 on a host: the one way out a sandboxed worker has. The marker of
    this run names the public name and the handshake it must reach, and every
    address and socket of this host it must not."""
    host = proof.host
    before = listeners(host, "listeners-before-egress")
    code, created = run_cli(
        host,
        "create-egress",
        "create",
        "--repo",
        "probe",
        "--agent",
        "codex",
        "--prompt",
        "probe what a worker's way out reaches",
        "--wait",
    )
    run_id = str(created.get("run_id", ""))
    run = wait_settled(host, "show-egress", run_id)
    outcomes, targets = probe_answers(host, "egress", run_id)
    passed, detail = egress_verdict(outcomes, targets)
    proof.check(
        "E1 the worker reached the public internet and nothing of this host",
        code == 0 and run.get("state") == "completed" and passed,
        f"rc={code} state={run.get('state')} {detail} outcomes={outcomes}",
    )
    # The listeners are counted and never printed: each line carries an
    # address of this host. Both lists are in this run's own evidence.
    gained = new_listeners(before, listeners(host, "listeners-after-egress"))
    proof.check(
        "E2 the host namespace gained no listener",
        not gained,
        f"gained={len(gained)}",
    )
    survivors = host.sh(
        "survivors-egress", "pgrep -u romper-run -a || echo none\nexit 0\n"
    )
    proof.check(
        "E3 no process of the run account is left after the settle",
        "none" in survivors,
        f"survivors={len(survivors.split()) if 'none' not in survivors else 0}",
    )


def check_restart_and_crash(proof: Proof, unrelated: str) -> None:
    """4, 5 and 6. A held run through a service restart and through a SIGKILL
    of the daemon, with a scope romper never recorded left alone."""
    host = proof.host
    for label, interrupt in (
        ("4 restart", f"systemctl restart {SERVICE}"),
        ("5 sigkill", f"systemctl kill -s SIGKILL --kill-whom=main {SERVICE}"),
    ):
        created = run_json(
            host,
            f"create-{label.split()[1]}",
            "create",
            "--repo",
            "hold",
            "--agent",
            "codex",
            "--prompt",
            f"hold a run through a {label}",
        )
        run_id = str(created.get("run_id", ""))
        wait_held(host, f"held-{label.split()[1]}", run_id)
        unit = f"romper-run-{run_id}-1.scope"
        host.sh(f"interrupt-{label.split()[1]}", f"{interrupt} || true")
        host.sh(
            f"ready-{label.split()[1]}",
            "for attempt in $(seq 1 60); do\n"
            f"  systemctl is-active --quiet {SERVICE} && {ROMPER} run list --json "
            ">/dev/null 2>&1 && exit 0\n"
            "  sleep 1\n"
            "done\n"
            "exit 1\n",
        )
        settled = wait_settled(host, f"show-{label.split()[1]}", run_id)
        refs = snapshot_refs(host, f"snapshot-{label.split()[1]}", run_id)
        state = host.sh(
            f"state-{label.split()[1]}",
            "set +e\n"
            f"systemctl show -p LoadState,ActiveState {unit} | tr '\\n' ' '; echo\n"
            f"if [ -d /sys/fs/cgroup/system.slice/{unit} ]; then "
            f"cat /sys/fs/cgroup/system.slice/{unit}/cgroup.events | tr '\\n' ' '; echo; "
            "else echo 'cgroup-gone'; fi\n"
            "pgrep -u romper-run -a || echo no-survivors\n"
            f"systemctl is-active {unrelated}\n"
            "exit 0\n",
        )
        proof.check(
            f"{label}: the held run settles interrupted and resumable",
            settled.get("state") == "interrupted"
            and settled.get("resumable") is True
            and settled.get("snapshot_status") == "verified"
            and PARTIAL in refs["files"],
            f"state={settled.get('state')} files={refs['files']}",
        )
        proof.check(
            f"{label}: its scope is gone or empty and no worker is left",
            ("LoadState=not-found" in state or "populated 0" in state)
            and "no-survivors" in state,
            state.replace("\n", " | "),
        )
        proof.check(
            f"{label}: the scope romper never recorded is untouched",
            is_active(state.splitlines()[-1]),
            state.splitlines()[-1],
        )
        journal = host.sh(
            f"journal-{label.split()[1]}",
            f"journalctl -u {SERVICE} --no-pager -n 200 | grep -ci 'timed out\\|Timeout' "
            "|| true",
        )
        proof.check(
            f"{label}: no job timed out in the service journal",
            journal.strip() in ("0", ""),
            f"timeout lines={journal.strip()}",
        )


def check_run_service(proof: Proof, accounts: dict[str, int]) -> None:
    """3D, steps 2 and 3 of the Level 3 plan: what setup made for the run
    service, and that its door answers before any tailnet client is pointed at
    it. Every claim is read back as root through a path romper did not write.

    The steps that need a client of their own, over the tailnet or over MCP,
    and the ones that need a token printed in a private terminal, are not here:
    a readback cannot hold a bearer, and a refusal matrix proves nothing from
    inside the host.
    """
    host = proof.host
    paths = owners(
        host,
        "service-owners",
        [
            RUN_SERVICE_RUNTIME,
            RUN_SERVICE_SOCKET,
            RUN_TOKENS_DIR,
            RUN_SERVE_RECORD,
        ],
    )
    root = (accounts["root_uid"], accounts["root_gid"])
    # Setup creates the token store, empty, so this reads it back where the
    # plan's step 2 puts it, before any token is added.
    for path, mode, kind in (
        (RUN_SERVICE_RUNTIME, "0o700", "dir"),
        (RUN_TOKENS_DIR, "0o700", "dir"),
    ):
        info = paths[path]
        proof.check(
            f"2: {path} is {mode} root:root and a directory",
            (info.get("uid"), info.get("gid")) == root
            and info.get("mode") == mode
            and info.get(kind) is True
            and info.get("link") is False,
            f"{info}",
        )
    socket_info = paths[RUN_SERVICE_SOCKET]
    proof.check(
        f"2: {RUN_SERVICE_SOCKET} is a 0600 root:root socket",
        (socket_info.get("uid"), socket_info.get("gid")) == root
        and socket_info.get("mode") == "0o600"
        and socket_info.get("dir") is False
        and socket_info.get("link") is False
        and host.sh(
            "service-socket-kind",
            f"test -S {RUN_SERVICE_SOCKET} && echo socket || echo other",
        ).strip()
        == "socket",
        f"{socket_info}",
    )

    # A missing record is a failed check, not a proof that stopped early: the
    # checks below say more about the host than this one does.
    record = json.loads(
        host.sh("serve-record", f"cat {RUN_SERVE_RECORD} 2>/dev/null || echo null")
    )
    passed, detail = serve_record_verdict(record, tailnet_name(host, "tailnet-name"))
    proof.check(
        f"2: {RUN_SERVE_RECORD} names this host, {RUN_PUBLISHED_PORT} and the "
        "run service's socket",
        passed,
        detail,
    )

    proof.check(
        f"2: {SERVICE} is active",
        is_active(host.sh("service-active", f"systemctl is-active {SERVICE} || true")),
        "",
    )
    version = store_version(host, "store-version")
    proof.check(
        f"2: the runs store is at schema v{RUN_STORE_VERSION}",
        version == RUN_STORE_VERSION,
        f"user_version={version!r}",
    )
    passed, detail = service_listener_verdict(
        listeners(host, "service-listeners"),
        tailnet_addresses(host, "tailnet-addresses"),
    )
    proof.check(
        f"2: nothing listens on {RUN_RESERVED_PORT} and {RUN_PUBLISHED_PORT} "
        "answers on the tailnet addresses alone",
        passed,
        detail,
    )
    ports = host.sh(
        "firewall-ports",
        f"nft list table inet romper | grep -c '\\b{RUN_RESERVED_PORT}\\b' || true",
    ).strip()
    proof.check(
        f"2: the owned firewall table carries {RUN_RESERVED_PORT}",
        ports not in ("0", ""),
        f"matching lines={ports}",
    )

    status = host.sh(
        "socket-401",
        "curl -s -o /dev/null -w '%{http_code}' --unix-socket "
        f"{RUN_SERVICE_SOCKET} http://localhost/v1/runs || true",
    ).strip()
    proof.check(
        f"3: the socket answers a request with no bearer {RUN_UNAUTHORIZED}",
        status == RUN_UNAUTHORIZED,
        f"status={status!r}",
    )
    # The failure is the point, so the exit code is kept rather than let
    # `set -e` end the script on it.
    as_romper = host.sh(
        "socket-denied",
        "rc=0\n"
        "answer=$(runuser -u romper -- curl -s -o /dev/null -w '%{http_code}' "
        f"--unix-socket {RUN_SERVICE_SOCKET} http://localhost/v1/runs "
        "2>/dev/null) || rc=$?\n"
        'echo "code=${answer:-none} rc=$rc"',
    ).strip()
    proof.check(
        "3: the romper account cannot open the socket at all",
        f"code={RUN_UNAUTHORIZED}" not in as_romper and "rc=0" not in as_romper,
        f"answer={as_romper!r}",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", nargs="?", help="the installed host to drive over SSH")
    parser.add_argument(
        "--local", action="store_true", help="drive this machine without SSH"
    )
    parser.add_argument("--out", type=Path, required=True, help="private evidence dir")
    parser.add_argument(
        "--unrelated-scope",
        help="a transient scope romper never recorded, started by the caller",
    )
    parser.add_argument(
        "--egress",
        action="store_true",
        help="run C13's egress check instead of the 3B exit gate",
    )
    parser.add_argument(
        "--service",
        action="store_true",
        help="run 3D's run-service readback instead of the 3B exit gate",
    )
    parsed = parser.parse_args(argv)
    if parsed.local == bool(parsed.host):
        parser.error("name a host or pass --local, not both")
    if parsed.egress and parsed.service:
        parser.error("run one check at a time")
    if not parsed.egress and not parsed.service and not parsed.unrelated_scope:
        parser.error("the exit gate needs --unrelated-scope")

    host = Host(None if parsed.local else parsed.host, parsed.out)
    proof = Proof(host)
    accounts = host.py("accounts", ACCOUNTS)
    assert isinstance(accounts, dict)
    try:
        if parsed.egress:
            check_worker_egress(proof)
        elif parsed.service:
            check_run_service(proof, accounts)
        else:
            check_completed_run(proof, accounts)
            check_live_worker(proof, accounts)
            check_sandbox_probe(proof)
            check_restart_and_crash(proof, parsed.unrelated_scope)
    except HostError as error:
        proof.check("the proof ran to its end", False, str(error))
    failed = proof.failed()
    print(f"{len(proof.results) - len(failed)} of {len(proof.results)} checks passed")
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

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
pointing at one root-owned mirror, which `tests/runs_probe_marker.py mirror`
makes, each with its own `base_ref`: `scratch` (a plain run), `hold` (a run
whose worker holds until it is stopped) and `probe` (a run whose worker probes
what it can reach). Every command's output is kept under --out, which may hold
host names and addresses, so only the check names and verdicts are printed.

With --slice3e it runs 3E's checks instead: steps 2 and 5 to 10 of that
sub-slice's Level 3 plan, which are the store's own version and what setup
made for it, readiness over the surfaces a client has, the scheduler under a
burst of runs, one run's private screen, the file one GUI turn leaves, a
daemon restart with live runs, and what the whole mode must leave unchanged.
Step 12 then stops and settles every run this mode created and removes its
directory, however the steps before it went, and step 10's comparison of the
host comes after that, because the cleanup is part of what this mode does.
Every one of them drives the bundled fixture worker, so none needs a vendor
install, a sign-in or a credential. The host it runs on needs
`[runs] max_concurrent = 2` and, for the screen and the file it leaves,
`[runs.gui] enabled = true`; a host configured otherwise reports those checks
BLOCKED rather than failing them. Steps 3 and 4, which measure one real CLI
and spend real turns against a provider, run only for the adapter
`ROMPER_RUNS_REAL_ADAPTER` names, and a missing install, sign-in or credential
is BLOCKED there and never PASS. The checks that need a bearer take one from a
root-only file on the host, through --token-file and its two narrower
companions, because `run token add` prints a bearer to a terminal alone; the
bearer is read on the host and reaches neither this output nor --out.

A check is PASS, FAIL or BLOCKED. The exit code is 0 when every check passed,
1 when one failed, and 2 when none failed and one was blocked, which is the
inconclusive verdict the plan requires instead of a silent pass.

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
import errno
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from runs_probe_marker import EGRESS, MATRIX

PROBE_MARKER = "fixture-probe.json"
PROBE_RESULT = "fixture-probe-result.json"
HOLD_READY = "fixture-hold-ready.txt"
PARTIAL = "fixture-partial.txt"
ROMPER = "/opt/romper/bin/romper"
# The flag that lets this proof interrupt the run service. A restart or a kill
# of it settles every active run on the host, whoever created it, and every
# step that would interrupt it reports BLOCKED without the flag.
RESTART_FLAG = "--allow-service-restart"
# What passing the flag says, and what it does not. The operator makes sure no
# other client creates runs on this host while the proof runs: the flag is the
# operator's consent, not exclusion, and the run service has no maintenance
# state that could refuse a create for the length of a proof. Issue #105 holds
# that state. Both the BLOCKED line of a step that was not allowed to
# interrupt the service and the line of a claim it proved carry this, so a
# reader of --out sees what the verdict rests on.
RESTART_CONSENT = (
    f"{RESTART_FLAG} is the operator's word that no other client creates runs "
    "on this host while this proof runs: a restart settles every active run, "
    "whoever created it, and this proof cannot exclude a client (#105)"
)
RUNS_DIR = "/var/lib/romper/runs"
SANDBOX_BINARY = "/opt/romper/libexec/romper-run-bwrap"
SERVICE = "romper-runs.service"
SETTLE_TIMEOUT_SECONDS = 180
# The active states systemd gives a unit that is between two others.
UNSETTLED_STATES = frozenset({"activating", "deactivating", "reloading"})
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
# The MCP service's own Serve port, which step 10 requires still answers.
MCP_PUBLISHED_PORT = 8443
# What the store's schema version is at 3E. The plan's section 7 step 2 says
# 4, which was the version 3E's own chunks landed; the review round that
# followed them added v5, the column that keeps a run's slot until its worker
# is proven gone. The code is what a host runs, so this reads 5 and the plan's
# number is the stale one.
RUN_STORE_VERSION = 5
# What the service answers a request with no bearer, which is the only
# readiness a remote client's door has.
RUN_UNAUTHORIZED = "401"
# Where every verdict and its detail is kept under --out. The detail is a
# readback of a host, so it goes here and not to stdout.
VERDICTS = "000-verdicts.private"


# The three verdicts a check can reach. BLOCKED is not a pass: a claim this
# host cannot answer leaves it unproven, and the run says so and exits 2.
PASS = "PASS"
FAIL = "FAIL"
BLOCKED = "BLOCKED"

# ---- 3E: the scheduler, discovery, a run's own screen and its artifacts ----
# Steps 2 and 5 to 10 of section 7 drive the bundled fixture worker, so they
# need no vendor install, no sign-in and no credential. Steps 3 and 4 measure
# one real CLI and spend real turns against a provider, so they run for the one
# adapter `ROMPER_RUNS_REAL_ADAPTER` names and for nothing else, and a missing
# install, sign-in or credential is BLOCKED there and never PASS. That value
# has to be a key the catalog below pins, because it becomes part of a check
# name and every check name is printed: `real_adapter_choice` refuses any other
# value without printing it.
REAL_ADAPTER_ENV = "ROMPER_RUNS_REAL_ADAPTER"
# The nine adapter rows discovery answers with, and the catalog file behind
# each row that has one. Written out here as the paths above are: this file
# reads the host back without importing romper, so a row romper added, dropped
# or renamed shows up as a failure rather than following the change.
ADAPTER_KEYS = (
    "acp",
    "cli",
    "codex",
    "claude",
    "grok",
    "agy",
    "cursor-agent",
    "opencode",
    "hermes",
)
CATALOG_IDS = {
    "codex": "codex",
    "claude": "claude-code",
    "grok": "grok",
    "agy": "agy",
    "cursor-agent": "cursor-agent",
    "opencode": "opencode",
    "hermes": "hermes",
}
# The subcommands step 3 asks each CLI about, in the plan's order. A CLI that
# has none of them still answers `--help`, which the measurement keeps either
# way: what the step reads back is the flag names, and a row is corrected by
# editing it, never by changing what this asks.
CLI_SUBCOMMANDS = (
    "exec",
    "app-server",
    "acp",
    "agent",
    "serve",
    "run",
    "chat",
    "status",
)
# The bundled worker every check that needs no vendor key runs on.
FIXTURE_WORKER = "fixture"
# Where setup builds the Hermes runtime a run executes, and where the pin it
# is checked against is kept in this checkout.
HERMES_RUNTIME_PARENT = "/opt/romper/apps/hermes-run"
# Where a package environment keeps its program, from the folder its checkout
# is in.
HERMES_PROGRAMS = "installs/*/environments/*/venv/bin/hermes"
CATALOG_DIR = "catalog"
# The one allocator's records, and where an X server puts its socket. Both are
# read here and neither is written.
DISPLAY_RECORDS = "/run/romper-displays"
X11_SOCKETS = "/tmp/.X11-unix"
# The desktop's own display. No run may take it, stop it or reach it.
DESKTOP_DISPLAY = 77
# The ownership ledger setup writes, the package list beside it, and the unit
# directory romper installs its units into.
OWNED_LEDGER = "/var/lib/romper/owned"
PACKAGE_LEDGER = "/var/lib/romper/packages"
UNIT_DIR = "/etc/systemd/system"
RUN_DISPLAY_TEMPLATE = "romper-run-display@.service"
# What `96-runs.sh` declares, which is every package the run work adds. Xvfb is
# not here on purpose: a run's screen uses the server the desktop step already
# installs, so the screen adds no package of its own.
RUNS_PACKAGES = ("bubblewrap", "slirp4netns", "libslirp0", "git", "libatomic1")
# What the scheduler tells a queued run it waits on.
GLOBAL_LIMIT = "global_limit"
AGENT_LIMIT = "agent_limit"
# What `systemctl is-active` prints for one unit. Measured on this host: a
# running unit answers `active`, and a unit systemd has never heard of answers
# `inactive`. Older systemd answers `unknown` for that one, which is the same
# fact. A readback that answers anything else, or nothing at all, has not read
# the unit, and a check that needs its state says so instead of counting it.
SYSTEMCTL_STATES = (
    "active",
    "reloading",
    "inactive",
    "failed",
    "activating",
    "deactivating",
    "unknown",
)
# What `systemctl show -p LoadState` prints for one name. `not-found` is a name
# systemd holds no unit for, which is what a transient scope leaves when it has
# gone. An answer this does not hold is one nothing was read from.
LOAD_STATES = (
    "loaded",
    "not-found",
    "bad-setting",
    "error",
    "masked",
    "merged",
    "stub",
)
# Where systemd puts the cgroup of a unit in the system slice, which is where a
# run's transient scope and a GUI turn's recorder both live. That cgroup is
# what says whether a process is left under the name: `cgroup.events` answers
# `populated 0` or `populated 1`.
SYSTEM_CGROUP = "/sys/fs/cgroup/system.slice"
# What one unit's drainage readback says: no process is left under its name,
# one still is, or nothing could be read, which proves neither.
DRAINED = "drained"
LIVE = "live"
UNREAD = "unread"
NO_SURVIVORS = "no-survivors"
# Where one claim's hold of a slot ends, when it is not a time the store wrote:
# the run holds the slot now, or it gave the slot back and nothing says when.
HOLDING = "holding"
UNBOUNDED = "unbounded"
# How far the host's clock may move against its monotonic clock during the
# burst before the step calls it set. A clock being slewed drifts less than this
# and never goes back; systemd-timesyncd sets one that is 0.4 s off or more.
CLOCK_STEP_SECONDS = 0.3
# The states a run holds a slot in, as the scheduler counts them.
SLOT_STATES = ("starting", "running", "stopping")
# The states a turn is not finished in, as the transition table names them.
# A turn the proof asked to end is read back until it leaves these.
LIVE_TURN_STATES = ("queued", "running", "interrupting")
# The states a run is active in, as the daemon's own recovery reads them. A
# restart of the service settles every run in one of these, whoever created
# it, so the restart step reads them back before it orders one.
ACTIVE_STATES = ("queued", *SLOT_STATES)
# The usage ledger a host run's turns are recorded in, and the machine name
# every host row carries.
USAGE_DATABASE = "/var/lib/romper/usage/usage.sqlite3"
USAGE_MACHINE = "host"
# How a turn's ledger identity is built, written out rather than imported: a
# changed rule has to fail this check instead of moving it.
USAGE_IDENTITY_PARTS = ("run",)
# How many runs the concurrency step starts at once, which is one more than the
# global limit it requires.
BURST_RUNS = 3
# What the GUI step needs of this host before it can prove anything.
GUI_DISABLED = "gui_unavailable"
# One run's own artifacts directory, inside its run directory.
ARTIFACTS_DIR = "artifacts"
# The shape of a run id, written out rather than imported. The cleanup builds
# a path out of an id and removes it, so an id of another shape is one this
# proof made no directory for and touches nothing.
RUN_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
# The global limit section 7 step 6 requires of the host it runs on, which is
# also the shipped default. A host configured otherwise blocks that step rather
# than failing it, because this proof edits no config.
GLOBAL_CONCURRENCY = 2
# The loopback port the desktop's own pages answer on, written out here like
# the run service's ports: a number romper changed has to fail this proof
# rather than be followed by it.
WEB_PORT = 8783
# Every request of this proof. `-q` comes first, which is where curl takes it
# as reading no settings file: the account that asks may keep one that changes
# the request or prints it.
CURL = "curl -q"
# The line curl is told to write after a page's body, so one readback carries
# the status and the body and a curl that could not ask at all is told apart
# from a page that answered nothing.
WEB_STATUS = "romper-status="
# The two pages that list the desktop's recordings, and the route that serves
# one. An id in the route's place is the only part that changes.
WEB_LISTINGS = ("/romper/recordings", "/romper/api/recordings")
WEB_VIDEO = "/romper/recordings/{ident}.mp4"
# Where the desktop keeps its recordings. This proof reads that directory and
# never asks `romper record` for anything: `record start` prunes the oldest
# recordings to free its own budget and `record list` as root rewrites the
# metadata of a recording whose unit has gone, and both of those are a
# person's data (`romper/record.py`).
RECORDINGS_DIR = "/var/lib/romper/recordings"


# How each evidence file is opened: made new, never through a link. A name
# under --out that already exists, a link included, fails the write rather
# than send a script's output or a verdict line somewhere else.
EVIDENCE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


def _evidence(path: Path, text: str) -> None:
    """Write one evidence file, which this run makes and nothing else has."""
    with os.fdopen(os.open(path, EVIDENCE_FLAGS, 0o600), "w", encoding="utf-8") as kept:
        kept.write(text)


class Host:
    """One installed host, and where this run's evidence is kept.

    --out holds one run's evidence and nothing else: a directory that does
    not exist yet, or one that is empty. A directory that already holds a
    file, and a link, are refused before the host is asked anything, because
    this run would write beside or through what is there."""

    def __init__(self, name: str | None, out: Path) -> None:
        self.name = name
        self.out = out
        self.out.mkdir(parents=True, exist_ok=True)
        if self.out.is_symlink() or any(self.out.iterdir()):
            raise FileExistsError(f"--out {self.out} must be a new or empty directory")
        self.out.chmod(0o700)
        _evidence(self.out / VERDICTS, "")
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
        _evidence(
            self.out / f"{self.calls:03d}-{label}.private",
            f"$ {interpreter} <<EOF\n{script}\nEOF\nrc={done.returncode}\n"
            f"--- stdout\n{done.stdout}\n--- stderr\n{done.stderr}\n",
        )
        if done.returncode:
            raise HostError(f"{label} exited {done.returncode}")
        return done.stdout

    def keep(self, line: str) -> None:
        """One line of the verdict file, which is the record of what this run
        judged and what it read to judge it."""
        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
        with os.fdopen(
            os.open(self.out / VERDICTS, flags), "a", encoding="utf-8"
        ) as kept:
            kept.write(f"{line}\n")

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
        "file": stat.S_ISREG(info.st_mode),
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
    "desktop_uid": pwd.getpwnam("romper").pw_uid,
    "desktop_gid": grp.getgrnam("romper").gr_gid,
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


def last_scope(host: Host, label: str, run_id: str) -> str:
    """The scope unit one run's last turn recorded, which is the worker systemd
    started for it. A run with no turn, and a turn that named no scope, each
    answer nothing: that is a scope this proof cannot read and never a scope
    that has drained."""
    turns = turn_rows(host, label, run_id)
    return str(turns[-1].get("scope_unit") or "") if turns else ""


# How the proof judges what the host said. Each one is a plain function of an
# answer, so these tests have their own Tier 1 tests: a check that cannot fail
# proves nothing, and only Tier 1 can show that this one can.


def run_tree_paths(run_id: str) -> list[str]:
    """Every path check 1c reads the owner and mode of, for one run."""
    run = f"{RUNS_DIR}/{run_id}"
    return [
        RUNS_DIR,
        f"{RUNS_DIR}/runs.sqlite3",
        run,
        f"{run}/worktree",
        f"{run}/home",
        f"{run}/snapshots.git",
        f"{run}/worker.lock",
        SANDBOX_BINARY,
    ]


def run_tree_verdict(
    tree: dict[str, dict[str, object]], run_id: str, accounts: dict[str, int]
) -> tuple[bool, str]:
    """1c. The run tree keeps D8's owners and modes. The run account's user id
    and its group id are different numbers, so each readback is compared with
    the one it belongs to. Only the fields named here are compared, so a field
    the readback gains is no difference."""
    root, worker = {"uid": accounts["root_uid"]}, {"uid": accounts["run_uid"]}
    root_group = {"gid": accounts["root_gid"]}
    worker_group = {"gid": accounts["run_gid"]}
    directory = {"dir": True, "link": False}
    file = {"file": True, "link": False}
    run = f"{RUNS_DIR}/{run_id}"
    wanted: dict[str, dict[str, object]] = {
        RUNS_DIR: {**root, **worker_group, "mode": "0o710", **directory},
        f"{RUNS_DIR}/runs.sqlite3": {**root, "mode": "0o600", **file},
        run: {**root, **worker_group, "mode": "0o710", **directory},
        f"{run}/worktree": {**worker, **worker_group, "mode": "0o700", **directory},
        f"{run}/home": {**worker, **worker_group, "mode": "0o700", **directory},
        f"{run}/snapshots.git": {**root, **root_group, "mode": "0o700", **directory},
        f"{run}/worker.lock": {**root, "mode": "0o600", **file},
        # The daemon runs this copy as root, twice per run, before the uid
        # switch, so only root may change it (D2).
        SANDBOX_BINARY: {**root, **worker_group, "mode": "0o750", **file},
    }
    wrong = sorted(
        path
        for path, fields in wanted.items()
        if {field: tree.get(path, {}).get(field) for field in fields} != fields
    )
    return not wrong, f"paths={len(wanted)} wrong={wrong}"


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


def changed_files(host: Host, label: str, run_id: str) -> list[str]:
    """The files the latest snapshot changed from the commit the run began at,
    read with git out of the trusted store."""
    return host.sh(
        label,
        "export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null\n"
        f"git --git-dir={RUNS_DIR}/{run_id}/snapshots.git diff --name-only "
        "refs/romper/base refs/romper/latest\n",
    ).split()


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


# What prints every process the run account still has, one line each with its
# command line, or the marker alone when it has none.
SURVIVORS = f"pgrep -u romper-run -a || echo {NO_SURVIVORS}\n"


def no_survivor(text: str) -> bool:
    """Whether a `SURVIVORS` readback found no process. The marker is a whole
    line, because a process that is left prints its command line, and that can
    hold any word."""
    return NO_SURVIVORS in text.splitlines()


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
        self.results: list[tuple[str, str, str]] = []
        # Every run this proof created, in creation order. A step tells its
        # own runs from a run somebody else started by this list, and the
        # cleanup ends exactly these.
        self.runs: list[str] = []

    def created(self, run_id: str) -> str:
        """Remember a run this proof created, and answer with its id."""
        if run_id not in self.runs:
            self.runs.append(run_id)
        return run_id

    def check(self, name: str, passed: bool, detail: str = "") -> None:
        self.record(name, PASS if passed else FAIL, detail)

    def blocked(self, name: str, reason: str) -> None:
        """A claim this host cannot answer: a missing install, sign-in,
        credential or configured screen. It is never a pass and never a
        failure of the code, and one of them makes the whole run
        inconclusive."""
        self.record(name, BLOCKED, reason)

    def record(self, name: str, verdict: str, detail: str = "") -> None:
        """One check's verdict. Stdout carries the verdict and the name and
        nothing else: a detail is a readback of this host and can hold a path,
        an address or a host name, so it is kept with the command output under
        --out, where the whole run's evidence is."""
        self.results.append((name, verdict, detail))
        self.host.keep(f"{verdict}  {name}{f': {detail}' if detail else ''}")
        print(f"{verdict}  {name}")

    def failed(self) -> list[str]:
        return [name for name, verdict, _ in self.results if verdict == FAIL]

    def unproven(self) -> list[str]:
        return [name for name, verdict, _ in self.results if verdict == BLOCKED]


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
    tree = owners(host, "owners-complete", run_tree_paths(run_id))
    kept, detail = run_tree_verdict(tree, run_id, accounts)
    proof.check(
        "1c the run tree keeps D8's owners and modes",
        kept,
        f"{detail} {json.dumps(tree)}",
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
        f"{SURVIVORS}"
        f"systemctl show -p LoadState {unit} | cat\n"
        f"test -d /sys/fs/cgroup/system.slice/{unit} && echo cgroup-there "
        "|| echo cgroup-gone\n"
        "exit 0\n",
    )
    proof.check(
        "2c stop drains the worker, its scope and every process it left",
        settled.get("state") == "stopped"
        and settled.get("snapshot_status") == "verified"
        and no_survivor(survivors)
        and "cgroup-gone" in survivors.splitlines(),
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
    survivors = host.sh("survivors-egress", f"{SURVIVORS}exit 0\n")
    proof.check(
        "E3 no process of the run account is left after the settle",
        no_survivor(survivors),
        f"survivors={0 if no_survivor(survivors) else len(survivors.splitlines())}",
    )


# What steps 4 and 5 of the 3B gate prove of one interrupt, named here so a
# host this proof may not interrupt reports each of them BLOCKED.
INTERRUPT_CLAIMS = (
    "the held run settles interrupted and resumable",
    "its scope is gone or empty and no worker is left",
    "the scope romper never recorded is untouched",
    "no job timed out in the service journal",
)


def restart_refusal(
    proof: Proof, label: str, mine: list[str], allowed: bool
) -> str | None:
    """Why the runs service may not be restarted or killed here, or None when
    it may. One guard for every step of this proof that interrupts it.

    A restart settles every run the store holds in an active state, whoever
    created it: `daemon.recover` settles each row of `store.active_runs`. A
    read of the store cannot close that window, because another client can
    create a run between the read and the restart. The operator closes it
    instead, by making sure no other client creates runs while this proof
    runs; the flag is that word. Excluding a client would need a maintenance
    state in the run service that refuses a create for the length of a proof,
    which it does not have: issue #105 holds that work.

    The read still happens, as late as it can: it catches the run the operator
    did not know about, which is the common case, and the flag covers the one
    it cannot."""
    if not allowed:
        return f"{RESTART_FLAG} was not passed. {RESTART_CONSENT}"
    rows = run_rows(proof.host, label)
    owned, detail = foreign_runs_verdict(rows, mine)
    return None if owned else f"no interrupt was ordered: {detail}"


def check_restart_and_crash(
    proof: Proof, unrelated: str, *, restart_allowed: bool
) -> None:
    """4, 5 and 6. A held run through a service restart and through a SIGKILL
    of the daemon, with a scope romper never recorded left alone.

    Both interrupts are the whole host's: they settle every active run on it,
    whoever created it. So both are behind the operator's flag, and the
    claims report BLOCKED without it."""
    host = proof.host
    for label, interrupt in (
        ("4 restart", f"systemctl restart {SERVICE}"),
        ("5 sigkill", f"systemctl kill -s SIGKILL --kill-whom=main {SERVICE}"),
    ):
        blocked = restart_refusal(
            proof, f"guard-{label.split()[1]}", [], restart_allowed
        )
        if blocked is not None:
            for claim in INTERRUPT_CLAIMS:
                proof.blocked(f"{label}: {claim}", blocked)
            continue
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
        # The guard again, with this run created: the window between the read
        # and the interrupt is as small as it can be made, and the flag is
        # what says nobody else is using this host's run service.
        blocked = restart_refusal(
            proof, f"guard-{label.split()[1]}-again", [run_id], restart_allowed
        )
        if blocked is not None:
            for claim in INTERRUPT_CLAIMS:
                proof.blocked(f"{label}: {claim}", blocked)
            stop_runs(
                proof,
                f"stop-{label.split()[1]}",
                [run_id],
                "the step the service was not interrupted for",
                step=label.split()[0],
            )
            continue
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
        drain = unit_drain(host, f"drain-{label.split()[1]}", unit)
        state = host.sh(
            f"state-{label.split()[1]}",
            f"set +e\n{SURVIVORS}systemctl is-active {unrelated}\nexit 0\n",
        )
        proof.check(
            f"{label}: {INTERRUPT_CLAIMS[0]}",
            settled.get("state") == "interrupted"
            and settled.get("resumable") is True
            and settled.get("snapshot_status") == "verified"
            and PARTIAL in refs["files"],
            f"state={settled.get('state')} files={refs['files']} {RESTART_CONSENT}",
        )
        survivors = state.replace("\n", " | ")
        proof.check(
            f"{label}: {INTERRUPT_CLAIMS[1]}",
            drain_state(drain) == DRAINED and no_survivor(state),
            f"scope={drain_state(drain)} {drain} {survivors}",
        )
        proof.check(
            f"{label}: {INTERRUPT_CLAIMS[2]}",
            is_active(state.splitlines()[-1]),
            state.splitlines()[-1],
        )
        journal = host.sh(
            f"journal-{label.split()[1]}",
            f"journalctl -u {SERVICE} --no-pager -n 200 | grep -ci 'timed out\\|Timeout' "
            "|| true",
        )
        proof.check(
            f"{label}: {INTERRUPT_CLAIMS[3]}",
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
        f"{CURL} -s -o /dev/null -w '%{{http_code}}' --unix-socket "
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
        f"answer=$(runuser -u romper -- {CURL} -s -o /dev/null -w '%{{http_code}}' "
        f"--unix-socket {RUN_SERVICE_SOCKET} http://localhost/v1/runs "
        "2>/dev/null) || rc=$?\n"
        'echo "code=${answer:-none} rc=$rc"',
    ).strip()
    proof.check(
        "3: the romper account cannot open the socket at all",
        f"code={RUN_UNAUTHORIZED}" not in as_romper and "rc=0" not in as_romper,
        f"answer={as_romper!r}",
    )


# The 3E verdicts. Each one is a judgment on an answer the host gave, kept
# apart from the call that fetched it so Tier 1 can prove it can fail.

# What every discovery row carries, and nothing else reaches a client.
AGENT_ROW_FIELDS = frozenset(
    {
        "agent",
        "worker",
        "version",
        "credential",
        "capabilities",
        "concurrency",
        "status",
        "verified",
        "reasons",
    }
)
# A path as a JSON string holds one. The answer carries none of them.
JSON_PATH = re.compile(r'"(/[A-Za-z0-9._/-]*)"')


def _mode_bits(info: object) -> int | None:
    """The mode of one `owners` entry, or None when it named no file."""
    if not isinstance(info, dict) or not isinstance(info.get("mode"), str):
        return None
    try:
        return int(str(info["mode"]), 8)
    except ValueError:
        return None


def _owned_by(info: object, owner: tuple[int, int]) -> bool:
    return isinstance(info, dict) and (info.get("uid"), info.get("gid")) == owner


def _no_other_write(info: object) -> bool:
    bits = _mode_bits(info)
    return bits is not None and bits & 0o022 == 0


def _is_dir(info: object) -> bool:
    return (
        isinstance(info, dict) and info.get("dir") is True and info.get("link") is False
    )


def _is_file(info: object) -> bool:
    """A regular file, by the file bit of the mode the readback read. "Not a
    directory and not a symlink" is not the same claim: a FIFO or a socket at
    the name a file was expected at answers it, and neither holds the bytes a
    digest or a unit is read from."""
    return (
        isinstance(info, dict)
        and info.get("file") is True
        and info.get("link") is False
    )


def runtime_tree_verdict(
    tree: object,
    checkout: object,
    head: str,
    pinned: str,
    root: tuple[int, int],
) -> tuple[bool, str]:
    """2. The Hermes runtime a run executes is a tree only root may change,
    and the checkout inside it is at the commit the app catalog pins. A tree
    another account may write is a tree it can put another program in, and the
    commit would then cover a file no run runs."""
    parts = (tree, checkout)
    shaped = all(_is_dir(info) for info in parts)
    held = shaped and all(_owned_by(info, root) for info in parts)
    tight = shaped and all(_no_other_write(info) for info in parts)
    at_pin = bool(pinned) and head == pinned
    return (held and tight and at_pin), (
        f"tree={_is_dir(tree)} checkout={_is_dir(checkout)} root={held} "
        f"no-other-write={tight} at_pin={at_pin}"
    )


def unit_recorded_verdict(
    info: object, ledger: list[str], unit: str, root: tuple[int, int]
) -> tuple[bool, str]:
    """2. The run display unit is installed as a regular file only root may
    write, and romper's ownership ledger names it, which is what lets uninstall
    remove that unit and no other of the same name."""
    installed = _is_file(info) and _owned_by(info, root) and _no_other_write(info)
    recorded = f"{UNIT_DIR}/{unit}" in ledger
    return (installed and recorded), f"installed={installed} recorded={recorded}"


def packages_verdict(
    recorded: list[str], installed: list[str], declared: tuple[str, ...] = RUNS_PACKAGES
) -> tuple[bool, str]:
    """2. Every package the run work declares is installed on this host, and
    every package romper recorded as its own is installed. The run display
    declares none: its X server is the one the desktop step already installs,
    so a screen adds no package.

    A declared package the ledger does not name was on the host before setup
    ran: `apt_install` installs what is missing and records that alone
    (`remote/lib.sh`), which is what lets uninstall keep a package it did not
    add. So requiring the ledger to name every declared package would fail a
    healthy host; the count is in the detail instead."""
    absent = sorted(set(declared) - set(installed))
    recorded_absent = sorted(set(recorded) - set(installed))
    preinstalled = sorted(set(declared) - set(recorded))
    passed = not absent and not recorded_absent
    return passed, (
        f"not-installed={absent} recorded-but-absent={recorded_absent} "
        f"preinstalled={preinstalled}"
    )


def artifacts_dir_verdict(
    entries: dict[str, dict[str, object]], root: tuple[int, int]
) -> tuple[bool, str]:
    """2 and 8. Every `artifacts` directory this host holds is root's own with
    mode 0700, and a run that recorded nothing has none at all. The directory
    appears with the first recording, so an empty answer is a pass."""
    wrong = sorted(
        path
        for path, info in entries.items()
        if not (_is_dir(info) and _owned_by(info, root) and _mode_bits(info) == 0o700)
    )
    return not wrong, f"directories={len(entries)} wrong={len(wrong)}"


def agent_rows_verdict(
    listed: object, keys: tuple[str, ...] = ADAPTER_KEYS
) -> tuple[bool, str]:
    """5. One surface's answer: one row per adapter, every row carrying the
    same fields and a status this proof knows, the nine rows of this release
    among them, and no row twice."""
    if not isinstance(listed, dict) or not isinstance(listed.get("agents"), list):
        return False, f"answer is {type(listed).__name__}"
    rows = [row for row in listed["agents"] if isinstance(row, dict)]
    names = [row.get("agent") for row in rows]
    shaped = [
        row
        for row in rows
        if set(row) == AGENT_ROW_FIELDS and row.get("status") in ("ready", "not_ready")
    ]
    missing = sorted(set(keys) - {name for name in names if isinstance(name, str)})
    passed = (
        len(rows) == len(listed["agents"])
        and len(shaped) == len(rows)
        and not missing
        and len(names) == len(set(names))
    )
    return passed, (
        f"rows={len(listed['agents'])} shaped={len(shaped)} missing={missing} "
        f"repeated={len(names) - len(set(names))}"
    )


# The reason of a handshake that was refused, which `create` never asks for.
HANDSHAKE_FAILED = "handshake_failed"
# The reasons a way out that read badly gives, and may not give a second later.
EGRESS_REASONS = frozenset({"egress_unavailable", "egress_stale"})


def _refused_by_create(row: dict[str, object]) -> list[str]:
    """The reasons of one readiness row that `create` refuses a run for. It runs
    every check but the handshake, so an agent that is not ready for that alone
    would get a run, and a real turn with it."""
    reasons = row.get("reasons")
    if not isinstance(reasons, list):
        return []
    return [str(reason) for reason in reasons if reason and reason != HANDSHAKE_FAILED]


def _rows_a_client_gets(answer: object) -> object:
    """The CLI's own answer as a remote client would get it. Only the CLI on
    the host may spend an account login on a handshake, so a row signed in that
    way says there, and nowhere else, that the handshake passed or was
    refused."""
    if not isinstance(answer, dict) or not isinstance(answer.get("agents"), list):
        return answer
    rows = []
    for row in answer["agents"]:
        if isinstance(row, dict) and row.get("credential") == "account":
            verified = row.get("verified")
            if isinstance(verified, list):
                kept = [check for check in verified if check != "handshake"]
                reasons = _refused_by_create(row)
                row = {
                    **row,
                    "verified": kept,
                    "status": "not_ready" if reasons else "ready",
                    "reasons": reasons,
                }
        rows.append(row)
    return {**answer, "agents": rows}


def same_rows_verdict(answers: dict[str, object]) -> tuple[bool, str]:
    """5. The three surfaces answer with the same rows. Each row is compared
    whole, so a surface that drops a field or a reason fails here. The one
    difference allowed is the CLI's handshake with an account login."""
    if "cli" in answers:
        answers = {**answers, "cli": _rows_a_client_gets(answers["cli"])}
    shaped = {
        surface: answer["agents"]
        for surface, answer in answers.items()
        if isinstance(answer, dict) and isinstance(answer.get("agents"), list)
    }
    if len(shaped) != len(answers):
        return False, f"surfaces={sorted(answers)} shaped={sorted(shaped)}"
    ordered = {
        surface: sorted(json.dumps(row, sort_keys=True) for row in rows)
        for surface, rows in shaped.items()
    }
    first = next(iter(ordered.values()))
    differ = sorted(surface for surface, rows in ordered.items() if rows != first)
    # The rows hold no secret, but they are long: the detail says which
    # surfaces differ and how many rows each gave, never the rows.
    return (len(ordered) > 1 and not differ), (
        "counts="
        + " ".join(
            f"{surface}={len(rows)}" for surface, rows in sorted(ordered.items())
        )
        + f" differ={differ}"
    )


def agents_privacy_verdict(text: str, forbidden: tuple[str, ...]) -> tuple[bool, str]:
    """5. The answer a client gets names no path of this host, and no name of
    it either. The serialized answer is what is read, because that is what
    leaves the host, so a path nested inside a row is found as well. The detail
    counts what it found and prints none of it."""
    named = [word for word in forbidden if word and word in text]
    paths = sorted(set(JSON_PATH.findall(text)))
    return (not named and not paths), f"names={len(named)} paths={len(paths)}"


def refusal_verdict(
    code: int, answer: object, expected: str, reasons: tuple[str, ...] = ()
) -> tuple[bool, str]:
    """5, 7 and 8. A refusal this proof requires: a nonzero exit, the reason
    code the plan names, and every reason code the refusal has to carry."""
    body = answer if isinstance(answer, dict) else {}
    held = body.get("error") == expected
    carried = [reason for reason in reasons if reason in (body.get("reasons") or [])]
    return (code != 0 and held and len(carried) == len(reasons)), (
        f"rc={code} error={body.get('error')!r} reasons={len(carried)}/{len(reasons)}"
    )


def burst_verdict(
    states: dict[str, str], limit: int, blocked_by: dict[str, object]
) -> tuple[bool, str]:
    """6. A burst of runs fills the global limit and no more: exactly `limit`
    of them hold a slot, every other one is still queued, and each queued run
    says the global limit is what it waits on."""
    active = sorted(run for run, state in states.items() if state in SLOT_STATES)
    queued = sorted(run for run, state in states.items() if state == "queued")
    reasons = sorted(str(blocked_by.get(run)) for run in queued)
    passed = (
        len(active) == limit
        and len(active) + len(queued) == len(states)
        and bool(queued)
        and set(reasons) == {GLOBAL_LIMIT}
    )
    return passed, (
        f"active={len(active)} queued={len(queued)} of {len(states)} "
        f"limit={limit} waiting_on={sorted(set(reasons))}"
    )


def agent_limit_verdict(
    states: dict[str, str], agents: dict[str, str], blocked_by: dict[str, object]
) -> tuple[bool, str]:
    """6. With a per-agent limit of 1, a second run of one agent waits while a
    run of another agent starts, and the waiting run says which limit holds
    it.

    Every agent in the pair must have a run that reached a slot or finished
    from one. A run that failed is not a run the limit let start, and a limit
    that holds because the other agent's run never ran is no limit: that is
    the shape this verdict is written to refuse."""
    by_agent: dict[str, list[str]] = {}
    for run, agent in agents.items():
        by_agent.setdefault(agent, []).append(run)
    active = {run for run, state in states.items() if state in SLOT_STATES}
    ran = active | {run for run, state in states.items() if state == "completed"}
    known = all(
        state in SLOT_STATES or state in ("queued", "completed")
        for state in states.values()
    )
    one_each = all(len(active.intersection(runs)) <= 1 for runs in by_agent.values())
    every_agent = all(bool(ran.intersection(runs)) for runs in by_agent.values())
    waiting = sorted(
        run
        for run in states
        if run not in active and blocked_by.get(run) == AGENT_LIMIT
    )
    passed = (
        bool(states)
        and len(by_agent) > 1
        and known
        and one_each
        and every_agent
        and bool(waiting)
    )
    return passed, (
        f"active={len(active)} ran={len(ran)} agents={len(by_agent)} "
        f"one-per-agent={one_each} every_agent_ran={every_agent} "
        f"waiting_on_agent_limit={len(waiting)} "
        f"states={sorted(set(states.values()))}"
    )


def peak_verdict(peak: int, limit: int) -> tuple[bool, str]:
    """6. The highest number of runs that held a slot at once, computed from
    the store: it reached the limit, which is what proves two ran together, and
    it never passed it."""
    return (peak == limit), f"peak={peak} limit={limit}"


def _moment(value: object) -> datetime | None:
    """One of the store's timestamps as a moment, or None when it holds none
    this can read. The store writes ISO-8601 with an offset."""
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _set(value: object) -> bool:
    """Whether one of the store's integer flags is set, as JSON carries it."""
    return str(value) not in ("0", "None", "")


@dataclass(frozen=True)
class SlotHold:
    """One claim's hold of a slot. A `start` of None is a claim an older
    version made and wrote no time for."""

    start: datetime | None
    end: datetime | Literal["holding", "unbounded"]

    @property
    def bounded(self) -> bool:
        return self.start is not None and self.end != UNBOUNDED

    def reaches(self, close: datetime | None) -> bool:
        """Whether this hold could have begun by the time a window closed."""
        return self.start is None or close is None or self.start <= close


def _holds_slot(row: dict[str, object]) -> bool:
    """Whether a run held one of the scheduler's slots when its row was read:
    it was active past its claim, or its worker was not proved gone."""
    return _set(row.get("worker_held", 0)) or str(row.get("state")) in SLOT_STATES


def _claims(row: dict[str, object]) -> list[list[dict[str, object]]]:
    """The turns of a run, one list for each time the run took a slot.

    One claim runs the turn it names and every turn queued behind it, so only
    the first turn of each list carries `claimed_at`. A resume of a settled run
    begins the next list. A list whose first turn was neither claimed nor
    launched took no slot, and is left out."""
    turns = row.get("turns")
    claims: list[list[dict[str, object]]] = []
    for turn in turns if isinstance(turns, list) else []:
        begins = turn.get("claimed_at") is not None or turn.get("delivery") == "resume"
        if begins or not claims:
            claims.append([])
        claims[-1].append(turn)
    return [
        claim
        for claim in claims
        if claim[0].get("claimed_at") is not None
        or any(_set(turn.get("launched")) for turn in claim)
    ]


def slot_holds(
    row: dict[str, object], before: dict[str, object] | None = None
) -> list[SlotHold]:
    """Every time one run held a slot, from its claim to the settle or the
    release that gave the slot back. `before` is the same run's row in an
    earlier read: a claim that had given its slot back by then is left out.

    The store writes no end for two kinds of hold, which are `UNBOUNDED`:
    - a claim whose turn failed after a launch. Every settle that could not
      prove its worker gone writes `failed` and keeps the slot
      (`worker_held`), and the release that gives the slot back once the drain
      is proved writes no time, so `finished_at` is not when it ended;
    - a claim whose worker `before` saw held and this row does not, whatever
      state it had settled in, for the same reason.
    Any other settle is written after the drain was proved, so the last
    `finished_at` of the claim's turns is when the slot was free.

    A slot a daemon start takes back (`hold_live_workers`) is not read here:
    this step restarts nothing, and a restart by another client while the
    proof runs is what `--allow-service-restart` rules out (#105)."""
    claims = _claims(row)
    seen = [claim[0].get("turn_id") for claim in _claims(before or {})]
    kept = seen.pop() if seen and before and _holds_slot(before) else None
    was_held = before is not None and _set(before.get("worker_held", 0))
    holds: list[SlotHold] = []
    for claim in claims:
        first = claim[0].get("turn_id")
        if first in seen:
            continue
        start = _moment(claim[0].get("claimed_at"))
        launched = any(_set(turn.get("launched")) for turn in claim)
        failed = any(str(turn.get("state")) == "failed" for turn in claim)
        ends = [_moment(turn.get("finished_at")) for turn in claim]
        settled = [end for end in ends if end is not None]
        if claim is claims[-1] and _holds_slot(row):
            holds.append(SlotHold(start, HOLDING))
        elif (
            (failed and launched)
            or (first == kept and was_held)
            or len(settled) < len(ends)
        ):
            holds.append(SlotHold(start, UNBOUNDED))
        else:
            holds.append(SlotHold(start, max(settled)))
    if not claims and _holds_slot(row):
        holds.append(SlotHold(None, HOLDING))
    return holds


def slot_overlap(
    rows: dict[str, dict[str, object]],
    mine: list[str],
    before: dict[str, dict[str, object]],
) -> tuple[int | None, str]:
    """6. The most slots the store says were held at once while this step's own
    runs held theirs, computed from the times the rows carry. A count sampled
    between two reads cannot say a limit was never passed, because the moment
    it was passed can fall between two samples.

    The window is this step's own holds, from the first claim to the last end:
    a run that ended before them is no part of this claim, and a run of
    somebody else's inside the window is, because the limit is the whole
    host's. A window with a hold that has not ended has no end either, and
    every later claim counts. A run of this step's own that took no slot adds
    nothing to the window.

    The answer is None, and the claim unproven rather than passed, when the
    store does not bound a hold this count needs: one of this step's own, or
    any that could fall inside the window. `before` is every row read before
    this step created a run, which is what rules out the holds that had ended
    by then, whatever their rows say."""
    holds = {run: slot_holds(row, before.get(run)) for run, row in rows.items()}
    ours = [hold for run in mine for hold in holds.get(run, [])]
    spans = [hold for hold in ours if hold.bounded]
    if not spans or len(spans) < len(ours):
        return None, f"runs={len(mine)} slot holds={len(ours)} bounded={len(spans)}"
    begin = min(hold.start for hold in spans if hold.start is not None)
    ends = [hold.end for hold in spans if isinstance(hold.end, datetime)]
    close = max(ends) if len(ends) == len(spans) else None
    unbounded = sorted(
        run
        for run, held in holds.items()
        if any(not hold.bounded and hold.reaches(close) for hold in held)
    )
    if unbounded:
        return None, f"the store bounds no slot hold for {unbounded}"
    # Every hold left has a start, and one with no time for an end is held now.
    counted = [
        (hold.start, hold.end if isinstance(hold.end, datetime) else None)
        for held in holds.values()
        for hold in held
        if hold.start is not None
        and hold.reaches(close)
        and not (isinstance(hold.end, datetime) and hold.end <= begin)
    ]
    # The count can only rise at a claim, so the moments to read are the claims
    # inside the window and its first moment, which holds from before it cross.
    peak = max(
        sum(
            1
            for start, end in counted
            if start <= moment and (end is None or moment < end)
        )
        for moment in {begin, *(start for start, _ in counted if start > begin)}
    )
    return peak, f"holds={len(counted)} window_open={close is None}"


def distinct_workspaces_verdict(
    workspaces: dict[str, dict[str, object]],
) -> tuple[bool, str]:
    """6. Each run that held a slot had a scope and a worktree of its own and
    a snapshot store of its own on disk. The scope name comes from the turns
    table and the store from `stat`, so neither of those follows from the run
    id, and one run alone proves no isolation between runs."""
    scopes = [str(run.get("scope") or "") for run in workspaces.values()]
    trees = [str(run.get("worktree") or "") for run in workspaces.values()]
    named = all(scopes) and all(trees)
    apart = len(set(scopes)) == len(scopes) and len(set(trees)) == len(trees)
    stored = all(run.get("snapshots") is True for run in workspaces.values())
    return (len(workspaces) > 1 and named and apart and stored), (
        f"runs={len(workspaces)} named={named} distinct={apart} stores={stored}"
    )


def display_record_verdict(
    record: object,
    row: dict[str, object],
    number: int,
    unit_user: str,
    socket: object,
    run_uid: int,
) -> tuple[bool, str]:
    """7. One GUI run's display: the record the allocator wrote names this
    run's own number, kind and generation, the unit runs as the run account,
    and the socket on the host belongs to that account. A record that names
    another generation means the row and the host disagree about which display
    this run holds, which is the state entry 43 refuses to clear."""
    held = record if isinstance(record, dict) else {}
    named = (
        held.get("display") == f":{number}"
        and held.get("kind") == "run"
        and held.get("unit") == f"romper-run-display@{number}.service"
    )
    generation = bool(held.get("generation")) and held.get("generation") == row.get(
        "display_generation"
    )
    numbered = row.get("display") == number
    ran_as = unit_user == "romper-run"
    owned = (
        isinstance(socket, dict)
        and socket.get("link") is False
        and socket.get("uid") == run_uid
    )
    return (named and generation and numbered and ran_as and owned), (
        f"record={named} generation={generation} row={numbered} "
        f"user={unit_user!r} socket_owner={owned}"
    )


def display_released_verdict(
    before: list[str], after: list[str], number: int
) -> tuple[bool, str]:
    """7. Stopping the run released exactly its own display: that number's
    record is gone, and every other record the host had is still there. The
    desktop's own display has no record, and is read by `desktop_state`."""
    gone = f"{number}.json" not in after
    lost = sorted(set(before) - set(after) - {f"{number}.json", f"{number}.env"})
    return (gone and not lost), f"released={gone} others_lost={len(lost)}"


def artifact_file_verdict(
    info: object,
    root: tuple[int, int],
    as_run: str,
    as_root: str,
    digest: str,
    fetched: str,
) -> tuple[bool, str]:
    """8. The file one GUI turn left is root's alone: mode 0600, root's own, a
    plain file, unopenable by the run account and readable by root. The bytes a
    repo-scoped read token fetched hash to the digest the row holds."""
    private = _is_file(info) and _owned_by(info, root) and _mode_bits(info) == 0o600
    refused = as_run.strip() == "refused"
    opened = as_root.strip() == "opened"
    matched = bool(digest) and digest == fetched
    return (private and refused and opened and matched), (
        f"mode={info.get('mode') if isinstance(info, dict) else None} "
        f"root_owned={_owned_by(info, root)} run_refused={refused} "
        f"root_opened={opened} digest_matched={matched}"
    )


def artifact_bytes_verdict(status: str, digest: str, expected: str) -> tuple[bool, str]:
    """8. What the REST byte route gives a repo-scoped read token: 200, and
    bytes whose sha256 is the one the artifact's row holds. The file on disk is
    read by its own check; this is what a tailnet client is handed, and the
    plan requires the digest of that to match."""
    matched = bool(expected) and digest == expected
    return (status == "200" and matched), (
        f"status={status!r} digest_matched={matched}"
    )


def web_answer(text: str) -> dict[str, str]:
    """One page of the desktop's web service: the body it answered with and
    the status curl wrote after it. A curl that could not ask at all leaves
    `curl-failed` as the status and no body, which is not a denial."""
    status = ""
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith(WEB_STATUS):
            status = line.removeprefix(WEB_STATUS).strip()
            continue
        body.append(line)
    return {"status": status, "body": "\n".join(body).strip()}


def _answered(page: dict[str, str]) -> bool:
    """A page this check may read a claim out of: the service answered 200 and
    sent a body. A failed curl, a 502 and an empty body each deny everything
    on the host, so none of them can prove a denial of one run's file."""
    return page.get("status") == "200" and bool(page.get("body"))


def web_denial_verdict(
    listings: dict[str, dict[str, str]],
    served: dict[str, str],
    artifact: str,
    control: str,
) -> tuple[bool, str]:
    """8. The desktop's recording pages show and serve nothing of a run, while
    they are serving the desktop's own: every list page answers 200 with a
    body that names the control recording and not the run's artifact, and the
    byte route for the run's artifact answers 404. An outage denies everything
    and proves nothing, so a curl that failed, any other status and an empty
    body are failures here."""
    alive = sorted(page for page, answer in listings.items() if _answered(answer))
    leaked = sorted(
        page for page, answer in listings.items() if artifact in answer.get("body", "")
    )
    paired = sorted(
        page
        for page, answer in listings.items()
        if control and control in answer.get("body", "")
    )
    # A 404 that still delivered bytes is the leak this claim is about, so the
    # count has to be nothing as well as the status a refusal.
    refused = served.get("status") == "404" and served.get("bytes") == "0"
    passed = (
        bool(artifact)
        and bool(control)
        and len(alive) == len(listings)
        and bool(listings)
        and not leaked
        and len(paired) == len(listings)
        and refused
    )
    return passed, (
        f"pages={len(listings)} answered={len(alive)} leaked={len(leaked)} "
        f"paired={len(paired)} bytes={served.get('status')!r} "
        f"served={served.get('bytes')!r}"
    )


def web_control_verdict(
    listings: dict[str, dict[str, str]],
    served: dict[str, str],
    control: str,
    digest: str,
) -> tuple[bool, str]:
    """8. The control the plan pairs the denial with: a recording of the
    desktop's own is listed by both pages and its bytes are served, and they
    are that recording's bytes. Without it, a page that names no run artifact
    is as true of a broken service as of a working denial.

    The digest is the one read off the recording's own file, and it is
    compared to the digest of what the route served, taken on the host: an
    MP4 is bytes and this proof never carries them."""
    listed = sorted(
        page
        for page, answer in listings.items()
        if _answered(answer) and control and control in answer.get("body", "")
    )
    matched = bool(digest) and served.get("sha256") == digest
    playable = (
        served.get("status") == "200"
        and served.get("bytes", "0").isdigit()
        and int(served.get("bytes") or 0) > 0
        and matched
    )
    passed = (
        bool(control) and bool(listings) and len(listed) == len(listings) and playable
    )
    return passed, (
        f"listed={len(listed)}/{len(listings)} served={served.get('status')!r} "
        f"bytes={served.get('bytes')!r} digest_matched={matched}"
    )


def foreign_runs_verdict(
    rows: dict[str, dict[str, object]], mine: list[str]
) -> tuple[bool, str]:
    """9. Whether every active run on this host is one this proof created. A
    restart of the runs service settles every active run, whoever created it,
    so a restart is this proof's to order only when it owns them all. A run
    that has already settled is no one's to interrupt."""
    foreign = sorted(
        run
        for run, row in rows.items()
        if str(row.get("state")) in ACTIVE_STATES and run not in mine
    )
    return not foreign, f"active={len(foreign) + len(mine)} not_ours={foreign}"


def recovery_verdict(
    states: dict[str, str],
    scopes: dict[str, dict[str, str]],
    snapshots: dict[str, dict[str, object]],
) -> tuple[bool, str]:
    """9. A restart with two runs live: both settle `interrupted`, both scopes
    have drained, and each run's snapshot store holds a revision that git
    itself verifies. The store is read with git rather than through the run's
    own `snapshot_status`, because that field is written by the code the
    restart is being read for.

    The scopes have to be read back completely: one drainage answer for each
    run that was live. A run whose scope was never named and a readback that
    answered nothing each prove no drain, and a unit that is still
    `deactivating` is a worker still being signalled, so without this the
    claim passes on a drainage nothing was read of."""
    settled = sorted(run for run, state in states.items() if state == "interrupted")
    verified = sorted(
        run
        for run, refs in snapshots.items()
        if refs.get("fsck") == "fsck-clean"
        and len(str(refs.get("revision_sha") or "")) == 40
    )
    drained, drainage = drainage_verdict({run: scopes.get(run, {}) for run in states})
    passed = (
        bool(states)
        and len(settled) == len(states)
        and len(verified) == len(states)
        and drained
    )
    return passed, (
        f"interrupted={len(settled)}/{len(states)} verified={len(verified)} "
        f"scopes: {drainage}"
    )


def resume_verdict(resumed: dict[str, dict[str, object]]) -> tuple[bool, str]:
    """9. A resume that ran a turn, not a request a service accepted. Each
    interrupted run has a turn after the one the restart ended, that turn
    names a scope of its own, which is a worker systemd started, and it
    reached an end.

    The end is an interrupt rather than a completion: every run the step
    leaves live is a run of the hold repository, whose worker holds each turn
    it is given until it is asked to stop, so a turn of one never completes on
    its own."""
    ended = ("completed", "interrupted")
    ran = sorted(
        run
        for run, seen in resumed.items()
        if seen.get("accepted") is True
        and int(str(seen.get("turns_after") or 0))
        > int(str(seen.get("turns_before") or 0))
        and str(seen.get("scope") or "")
        and str(seen.get("turn_state")) in ended
    )
    return (bool(resumed) and len(ran) == len(resumed)), (
        f"runs={len(resumed)} ran={len(ran)}"
    )


def _unread(value: object) -> bool:
    """Whether a readback answered at all. An empty list, an empty mapping, a
    marker a readback writes when it could not read, and a status curl never
    got are each a field nothing was read from, and two of those compare
    equal to each other: that is how a missing ledger or a stopped service
    passes a comparison of before and after."""
    if isinstance(value, dict):
        return (
            not value
            or any(key in value for key in ("missing", "unreadable"))
            or any(_unread(item) for item in value.values())
        )
    if isinstance(value, str):
        return value in ("", "curl-failed", "no-tailnet-door")
    if isinstance(value, list):
        return not value
    return value is None


def preserved_verdict(
    before: dict[str, object], after: dict[str, object]
) -> tuple[bool, str]:
    """10. The host outside romper's runs is as the mode found it, and every
    field of the comparison was read. Each pair is compared whole, so a unit
    rewritten under its own name, a package installed, a Serve entry edited, a
    firewall rule added and an endpoint that stopped answering are all
    changes. A field neither readback could answer is a failure of its own,
    because it compares equal to itself."""
    keys = sorted(set(before) | set(after))
    unread = sorted(
        key for key in keys if _unread(before.get(key)) or _unread(after.get(key))
    )
    changed = sorted(key for key in keys if before.get(key) != after.get(key))
    return (bool(keys) and not unread and not changed), (
        f"compared={len(keys)} unread={unread} changed={changed}"
    )


def untouched_verdict(
    before: dict[str, object], after: dict[str, object]
) -> tuple[bool, str]:
    """7, 9 and 10. What a run must not change: the desktop's own display and
    its socket, the listeners of this host, and the units and tables beside
    romper's runs. Each pair is compared whole."""
    changed = sorted(key for key in before if before[key] != after.get(key))
    return not changed, f"compared={len(before)} changed={changed}"


def adapter_blocked_reason(row: object, key: str) -> str | None:
    """3 and 4. Why a real adapter cannot be measured on this host, or None
    when it can. A missing install, a missing sign-in and a missing credential
    each answer here, so the verdict for that adapter is BLOCKED and never
    PASS."""
    if not isinstance(row, dict):
        return "adapter_absent"
    if row.get("worker") != key:
        return "adapter_not_configured"
    if row.get("status") != "ready":
        reasons = row.get("reasons")
        codes = (
            ",".join(str(code) for code in reasons) if isinstance(reasons, list) else ""
        )
        return f"not_ready:{codes}" if codes else "not_ready"
    return None


def steer_verdict(
    code: int, rows: list[dict[str, object]], state: str
) -> tuple[bool, str]:
    """4. A steer the worker answered, not one the service accepted. The store
    holds a steer of this run whose state is `delivered`, which is written when
    the worker replies to the steer it was sent (`romper/runs/transitions.py`
    `_settle_steer`), and the run then settled.

    An accepted steer and a turn that ended prove neither on their own: a
    steer still `pending`, one the worker `rejected`, and a worker that never
    read it each leave a turn that ends by itself."""
    delivered = [row for row in rows if str(row.get("state")) == "delivered"]
    return (code == 0 and bool(delivered) and state in ("completed", "interrupted")), (
        f"steer_rc={code} steers={len(rows)} delivered={len(delivered)} state={state!r}"
    )


ENDED_FIRST = "the turn ended before the steer or the interrupt reached it"


def ended_first(
    code: int, answer: dict[str, object], steers: list[dict[str, object]], state: str
) -> bool:
    """4. Whether the turn completed before what was sent to it arrived. The
    step only sends to a turn it has read running, so a service that knows no
    running turn, and a steer rejected with the turn's end, each say the turn
    was faster than the proof. That says nothing about the adapter, unless the
    turn failed: then its adapter did."""
    return (
        code != 0
        and state == "completed"
        and (
            answer.get("error") in ("run_not_active", "no_active_turn")
            or any(row.get("reason") == "turn_ended" for row in steers)
        )
    )


def version_verdict(shown: str, pinned: str) -> tuple[bool, str]:
    """3. The CLI on this host is the build the app catalog pins. The version
    is read out of the program's own `--version`, so a host running another
    build fails here rather than measuring flags of a release romper never
    installed."""
    found = bool(pinned) and pinned in shown
    return found, f"pinned={pinned!r} named={found}"


def usage_rows_verdict(
    rows: list[dict[str, object]], agent: str, declared: str, turns: list[str]
) -> tuple[bool, str]:
    """4. A real adapter's usage: one ledger row for each turn that ran when
    the adapter declares a usage frame, and no row at all when it declares
    none. A guessed number is worse than an honest gap, so `usage=none` is a
    pass only when the row says so.

    The step drives more than one turn on the run it reads, a create and a
    resume, so the claim is a row for each of them and not a row in total: one
    row for two turns is a turn whose spend nothing recorded."""
    counted = [row for row in rows if row.get("agent") == agent]
    found = {str(row.get("event_id")) for row in counted}
    if declared == "none":
        return (not counted), f"declared=none turns={len(turns)} rows={len(counted)}"
    matched = bool(turns) and found == set(turns) and len(counted) == len(turns)
    return matched, (
        f"declared={declared!r} turns={len(turns)} rows={len(counted)} "
        f"matched={matched}"
    )


# The 3E readbacks. Each asks the host one question through a path romper's own
# code did not write: the store opened read only, `stat`, `systemctl show`,
# `dpkg-query`, `git` on the runtime tree, and `curl` on the service's socket.

# Every field of a run row the 3E checks read, in one statement, so the
# readback and the checks cannot disagree about what the store returned.
# `tests/test_runs_host_proof_checks.py` runs this against a store romper
# itself built, which is what says the column names are real.
RUN_ROW_SQL = (
    "SELECT run_id, repo, agent, state, snapshot_status, worker, gui,"
    " display, display_generation, worktree, worker_held FROM runs"
)
# The turns of every run, oldest first, with the times that say when each claim
# held a slot and whether the turn launched a worker.
RUN_TURNS_SQL = (
    "SELECT run_id, turn_id, state, delivery, claimed_at, finished_at,"
    " scope_unit IS NOT NULL AS launched FROM turns ORDER BY run_id, seq"
)

RUN_ROWS = """
import json, sqlite3
uri = "file:{db}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
conn.row_factory = sqlite3.Row
conn.execute("BEGIN")
rows = {{row["run_id"]: dict(row) | {{"turns": []}} for row in conn.execute({runs!r})}}
for row in conn.execute({turns!r}):
    turn = dict(row)
    rows[turn.pop("run_id")]["turns"].append(turn)
print(json.dumps(rows))
"""

ARTIFACT_ROWS = """
import json, sqlite3
uri = "file:{db}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT artifact_id, run_id, kind, name, media_type, state, bytes, sha256,"
    " display, unit, reason FROM artifacts WHERE run_id = ? ORDER BY created_at",
    ({run_id!r},),
).fetchall()
print(json.dumps([dict(row) for row in rows]))
"""

HELD_RECORDERS = """
import json, sqlite3
uri = "file:{db}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
rows = conn.execute(
    "SELECT DISTINCT run_id FROM artifacts WHERE recorder = 'running'"
).fetchall()
print(json.dumps(sorted(row[0] for row in rows)))
"""

STEER_ROWS = """
import json, sqlite3
uri = "file:{db}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT seq, turn_id, state, reason, settled_at FROM steers WHERE run_id = ?"
    " ORDER BY seq",
    ({run_id!r},),
).fetchall()
print(json.dumps([dict(row) for row in rows]))
"""

USAGE_ROWS = """
import json, sqlite3
uri = "file:{db}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
conn.row_factory = sqlite3.Row
wanted = json.loads({ids!r})
rows = [
    dict(row)
    for row in conn.execute(
        "SELECT machine, agent, event_id, model FROM events WHERE machine = ?",
        ({machine!r},),
    ).fetchall()
    if row["event_id"] in wanted
]
print(json.dumps(rows))
"""

CLOCK_OFFSET = """
import json, time
print(json.dumps(time.time() - time.monotonic()))
"""

DIR_NAMES = """
import json, os
try:
    names = sorted(os.listdir({path!r}))
except OSError as error:
    names = {{"missing": error.errno}}
print(json.dumps(names))
"""

LEDGER_LINES = """
import json
try:
    with open({path!r}, encoding="utf-8") as handle:
        lines = [line.strip() for line in handle if line.strip()]
except OSError as error:
    lines = {{"missing": error.errno}}
print(json.dumps(lines))
"""

# Every desktop recording this host holds, with the digest and size of each
# one's video. Each file is opened read only and nothing is written, created
# or removed: the recordings belong to the person whose desktop this is, and
# romper's own recorder prunes and rewrites them, so this proof reads the
# files instead of asking it anything.
RECORDINGS = """
import hashlib, json, os, stat
root = {path!r}
try:
    names = sorted(os.listdir(root))
except OSError as error:
    print(json.dumps({{"missing": error.errno}}))
    raise SystemExit(0)
rows = []
for name in names:
    if not name.endswith(".json"):
        continue
    try:
        fd = os.open(os.path.join(root, name), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            record = json.load(handle)
    except (OSError, ValueError):
        continue
    if not isinstance(record, dict):
        continue
    video = os.path.join(root, name[:-5] + ".mp4")
    size = 0
    digest = ""
    try:
        info = os.lstat(video)
    except OSError:
        info = None
    if info is not None and stat.S_ISREG(info.st_mode):
        size = info.st_size
        sha = hashlib.sha256()
        fd = os.open(video, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                sha.update(block)
        digest = sha.hexdigest()
    rows.append(
        {{
            "id": str(record.get("id") or ""),
            "state": str(record.get("state") or ""),
            "started": record.get("started"),
            "display": str(record.get("display") or ""),
            "bytes": size,
            "sha256": digest,
        }}
    )
print(json.dumps(rows))
"""

# Every name in the unit directory, each read the way it exists: a unit file
# by the digest of its contents, an alias or an enablement symlink by what it
# points at, and a `.wants` or `.requires` directory by its own entries, one
# level down, so an edited enablement is a change this sees. A template file
# is a file like any other here, and nothing in this readback asks systemd
# what is loaded: a template, an alias and a `.wants` directory are not units
# systemd loads under those names.
UNIT_DIGESTS = """
import hashlib, json, os, stat
root = {path!r}


def read(path):
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        return "link:" + os.readlink(path)
    if stat.S_ISREG(info.st_mode):
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    return "other"


out = {{}}
for name in sorted(os.listdir(root)):
    path = os.path.join(root, name)
    out[name] = read(path)
    if out[name] != "dir":
        continue
    for child in sorted(os.listdir(path)):
        out[name + "/" + child] = read(os.path.join(path, child))
print(json.dumps(out))
"""

GLOB = """
import glob, json
print(json.dumps(sorted(glob.glob({pattern!r}))))
"""

UNIT_STATES = """
import json, subprocess
shown = subprocess.run(
    [
        "/usr/bin/systemctl",
        "list-units",
        "--all",
        "--plain",
        "--no-legend",
        "--no-pager",
    ],
    capture_output=True,
    text=True,
    check=False,
)
out = {}
# A listing that ended badly may be cut short, and names nothing here.
for line in shown.stdout.splitlines() if shown.returncode == 0 else []:
    fields = line.split()
    if len(fields) >= 3:
        out[fields[0]] = fields[2]
print(json.dumps(out))
"""

SERVE_STATUS = """
import json, subprocess
shown = subprocess.run(
    ["/usr/bin/tailscale", "serve", "status", "--json"],
    capture_output=True,
    text=True,
    check=False,
)
try:
    value = json.loads(shown.stdout)
except ValueError:
    value = {"unreadable": shown.returncode}
print(json.dumps(value))
"""

# The tables this host enforces, without the counters a packet moves, so two
# reads of one unchanged ruleset are one answer.
FIREWALL_TABLES = """
import json, subprocess
shown = subprocess.run(
    ["/usr/sbin/nft", "-j", "-s", "list", "ruleset"],
    capture_output=True,
    text=True,
    check=False,
)
try:
    value = json.loads(shown.stdout)
except ValueError:
    value = {"unreadable": shown.returncode}
print(json.dumps(value))
"""

INSTALLED_PACKAGES = """
import json, subprocess
shown = subprocess.run(
    ["/usr/bin/dpkg-query", "-W", "-f", "${Package} ${Status}\\n"],
    capture_output=True,
    text=True,
    check=False,
)
installed = []
for line in shown.stdout.splitlines():
    fields = line.split()
    if len(fields) == 4 and fields[3] == "installed":
        installed.append(fields[0])
print(json.dumps(sorted(installed)))
"""


def run_rows(host: Host, label: str) -> dict[str, dict[str, object]]:
    """Every run row this host holds with that run's turns, out of the store
    opened read only and read in one transaction."""
    answer = host.py(
        label,
        RUN_ROWS.format(
            db=f"{RUNS_DIR}/runs.sqlite3", runs=RUN_ROW_SQL, turns=RUN_TURNS_SQL
        ),
    )
    assert isinstance(answer, dict)
    return {str(run): dict(row) for run, row in answer.items()}


def artifact_rows(host: Host, label: str, run_id: str) -> list[dict[str, object]]:
    answer = host.py(
        label, ARTIFACT_ROWS.format(db=f"{RUNS_DIR}/runs.sqlite3", run_id=run_id)
    )
    assert isinstance(answer, list)
    return [dict(row) for row in answer]


def held_recorders(host: Host, label: str, mine: list[str]) -> list[str]:
    """Which of this proof's own runs have a recorder the host has not seen
    stop. The claim is on the artifact's row and outlives the run's settle, and
    that recorder writes into the run's directory."""
    answer = host.py(label, HELD_RECORDERS.format(db=f"{RUNS_DIR}/runs.sqlite3"))
    assert isinstance(answer, list)
    return [run for run in answer if run in mine]


def steer_rows(host: Host, label: str, run_id: str) -> list[dict[str, object]]:
    """Every steer the store holds for one run, out of the store opened read
    only. The worker's own reply to a steer is what writes the state here, so
    this is read through a path the steer's acceptance did not write."""
    answer = host.py(
        label, STEER_ROWS.format(db=f"{RUNS_DIR}/runs.sqlite3", run_id=run_id)
    )
    assert isinstance(answer, list)
    return [dict(row) for row in answer]


def usage_event_id(run_id: str, turn_seq: int) -> str:
    """One turn's identity in the usage ledger, built the way romper builds it.
    The rule is written out rather than imported, so a changed rule fails this
    check instead of moving it."""
    parts = [*USAGE_IDENTITY_PARTS, run_id, turn_seq]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def usage_rows(host: Host, label: str, ids: list[str]) -> list[dict[str, object]]:
    answer = host.py(
        label,
        USAGE_ROWS.format(
            db=USAGE_DATABASE, ids=json.dumps(ids), machine=USAGE_MACHINE
        ),
    )
    assert isinstance(answer, list)
    return [dict(row) for row in answer]


def delivered_usage(
    host: Host, label: str, ids: list[str], expected: int
) -> list[dict[str, object]]:
    """The ledger's rows for these turns once this many are in it. The daemon
    delivers a turn's usage after the turn has settled, and tries again later
    when another writer holds the ledger. The rows are the last ones read."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while True:
        rows = usage_rows(host, label, ids)
        if len(rows) >= expected or time.monotonic() >= deadline:
            return rows
        time.sleep(2)


def dir_names(host: Host, label: str, path: str) -> list[str]:
    """What a directory holds. A directory this host does not have is a
    failed readback and never an empty directory: an empty list would make
    "nothing was there before and nothing is there now" a pass."""
    answer = host.py(label, DIR_NAMES.format(path=path))
    if not isinstance(answer, list):
        raise HostError(f"{path} could not be listed: {answer}")
    return [str(name) for name in answer]


def clock_offset(host: Host, label: str) -> float:
    """How far this host's wall clock is ahead of its monotonic clock, which
    changes only when somebody sets or slews the wall clock."""
    return float(str(host.py(label, CLOCK_OFFSET)))


def displays_after_release(host: Host, label: str, number: int) -> list[str]:
    """The display records of this host once this number's is gone. A run
    settles before its display is released, so the first read after a stop or a
    restart can still find it. The names are the last ones read, so a display
    nothing releases is read back as one that is still there."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while True:
        names = dir_names(host, label, DISPLAY_RECORDS)
        if f"{number}.json" not in names or time.monotonic() >= deadline:
            return names
        time.sleep(1)


def ledger_lines(host: Host, label: str, path: str) -> list[str]:
    """The lines of one of romper's own ledgers. A ledger this host does not
    have is a failed readback, for the same reason a missing directory is."""
    answer = host.py(label, LEDGER_LINES.format(path=path))
    if not isinstance(answer, list):
        raise HostError(f"{path} could not be read: {answer}")
    return [str(line) for line in answer]


def unit_digests(host: Host, label: str) -> dict[str, str]:
    """Every name in romper's unit directory with the digest of its contents,
    so a unit rewritten under its own name is a change this proof sees."""
    answer = host.py(label, UNIT_DIGESTS.format(path=UNIT_DIR))
    if not isinstance(answer, dict):
        raise HostError(f"{UNIT_DIR} could not be read: {answer}")
    return {str(name): str(digest) for name, digest in answer.items()}


def unit_snapshot(host: Host, label: str) -> dict[str, object]:
    """Romper's unit directory, for the comparison of before and after: every
    name in it read the way it exists, and the loaded state of each unit
    systemd has loaded under one of those names.

    The two are read apart because they answer different questions. A template
    file, an alias symlink, a `.wants` directory and a unit file nobody
    started are all names systemd lists no loaded unit for, and a state read
    for each name made a field nothing was read from out of every one of them:
    measured on this serving host, 35 of the 49 names in `/etc/systemd/system`
    are absent from `systemctl list-units --all`, and the comparison answered
    `unread=['unit_states']` on a host nothing had changed. A unit that stops
    is still a change, by its state or by losing its entry.

    A unit its own timer starts is read again until it settles. The timer of
    `romper-usage.service` runs it for a second every five minutes, and a
    reading inside that second compared `activating` with `inactive` on a host
    nothing had changed. One still on its way when the wait ends is reported as
    it is. Every other unit keeps its first reading: a service that keeps
    ending and starting is `active` now and then, and a second reading of it
    would hide that."""
    units = unit_digests(host, f"{label}-units")
    loaded = unit_states(host, f"{label}-unit-states")
    states = {name: state for name, state in loaded.items() if name in units}
    timed = {
        name
        for name in states
        if name.endswith(".service")
        and f"{name.removesuffix('.service')}.timer" in units
    }
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while (
        moving := {name for name in timed if states.get(name) in UNSETTLED_STATES}
    ) and time.monotonic() < deadline:
        time.sleep(1)
        loaded = unit_states(host, f"{label}-unit-states")
        if not loaded:
            # systemctl could not ask, which says nothing of the unit.
            continue
        for name in moving:
            del states[name]
            if name in loaded:
                states[name] = loaded[name]
    return {"units": units, "unit_states": states}


def unit_states(host: Host, label: str) -> dict[str, str]:
    """The active state of every unit this host has loaded, in one call. A
    unit is asked for by name through this rather than one `is-active` each,
    because a template name ends the whole batch."""
    answer = host.py(label, UNIT_STATES)
    return (
        {str(unit): str(state) for unit, state in answer.items()}
        if isinstance(answer, dict)
        else {}
    )


def serve_configuration(host: Host, label: str) -> object:
    """What Tailscale serves for this host, as Tailscale reports it. The
    record romper keeps of its own entry is read by its own check; this is
    every entry, so an entry romper never owned is read here too."""
    return host.py(label, SERVE_STATUS)


def firewall_tables(host: Host, label: str) -> object:
    """Every nftables table this host enforces."""
    return host.py(label, FIREWALL_TABLES)


def endpoint_codes(
    host: Host, label: str, hostname: str, addresses: list[str]
) -> dict[str, str]:
    """What the two tailnet doors answer a request that carries no bearer.
    Both are HTTPS entries Tailscale serves under this host's own tailnet
    name, and it picks the entry by the name the request carries, so a
    request to a tailnet address alone is refused in the handshake and
    reaches no door at all (measured on a serving host: `tlsv1 alert
    internal error`). The request therefore carries the name and pins it to
    one of this host's tailnet addresses. The certificate is not the claim
    here, so a host that has not provisioned one still answers a status."""
    address = next((one for one in addresses if ":" not in one), "")
    if not address or not hostname:
        return {"mcp": "no-tailnet-door", "runs": "no-tailnet-door"}
    codes: dict[str, str] = {}
    for name, port, path in (
        ("mcp", MCP_PUBLISHED_PORT, "/"),
        ("runs", RUN_PUBLISHED_PORT, "/v1/agents"),
    ):
        codes[name] = host.sh(
            f"{label}-{name}",
            "set +e\n"
            f"code=$({CURL} -sS -k --max-time 10 -o /dev/null "
            f"-w '%{{http_code}}' --resolve {shlex.quote(f'{hostname}:{port}:{address}')} "
            f"https://{hostname}:{port}{path}) "
            "|| code=curl-failed\n"
            'printf "%s\\n" "$code"\n'
            "exit 0\n",
        ).strip()
    return codes


def installed_packages(host: Host, label: str) -> list[str]:
    answer = host.py(label, INSTALLED_PACKAGES)
    assert isinstance(answer, list)
    return [str(name) for name in answer]


def unit_property(host: Host, label: str, unit: str, name: str) -> str:
    """One property of one unit, as systemd reports it."""
    return host.sh(
        label, f"systemctl show -P {shlex.quote(name)} {shlex.quote(unit)} || true"
    ).strip()


def unit_state(host: Host, label: str, unit: str) -> str:
    return host.sh(label, f"systemctl is-active {shlex.quote(unit)} || true").strip()


# What is left of one transient unit: what systemd holds under the name, and
# whether the cgroup of that name still has a process in it. Both are needed.
# `systemctl is-active` alone says `deactivating` and `reloading` for units
# whose processes are still running, and says `inactive` both for a unit that
# has drained and for a name systemd never heard of, which a cgroup with a
# process in it would contradict.
UNIT_DRAIN = (
    "set +e\n"
    "systemctl show -p LoadState,ActiveState {unit} | tr '\\n' ' '\n"
    "echo\n"
    "if [ -d {cgroup} ]; then\n"
    "  cat {cgroup}/cgroup.events | tr '\\n' ' '\n"
    "  echo\n"
    "elif [ -e {slice}/cgroup.events ]; then\n"
    "  echo cgroup-gone\n"
    "else\n"
    "  echo slice-unread\n"
    "fi\n"
    "exit 0\n"
)


# The two unit types this proof asks a drain of: a run's scope, and a
# recorder's service. systemd reads a name with no type as a service, which
# is how a recorder's stored name reaches it.
UNIT_TYPES = (".scope", ".service")


def unit_drain(host: Host, label: str, unit: str) -> dict[str, str]:
    """Whether one transient unit still holds a process, read as two facts:
    the state systemd holds for the name, and what the cgroup of that name
    says. A unit with no name to ask about is not asked after and answers
    nothing, which `drain_state` reads as unread rather than as a drain.

    Both facts are read of the unit's full name. A recorder's artifact row
    stores the bare name `systemd-run --unit=` was given, and systemd runs it
    as a `.service`, the way `systemctl` reads a name with no type: its cgroup
    is the directory of that full name, and the bare path is never there."""
    if not unit:
        return {}
    if not unit.endswith(UNIT_TYPES):
        unit = f"{unit}.service"
    text = host.sh(
        label,
        UNIT_DRAIN.format(
            unit=shlex.quote(unit),
            cgroup=shlex.quote(f"{SYSTEM_CGROUP}/{unit}"),
            slice=shlex.quote(SYSTEM_CGROUP),
        ),
    )
    lines = text.splitlines()
    shown = dict(
        field.split("=", 1)
        for field in (lines[0].split() if lines else [])
        if "=" in field
    )
    return {
        "load": shown.get("LoadState", ""),
        "active": shown.get("ActiveState", ""),
        "cgroup": lines[1].strip() if len(lines) > 1 else "",
    }


def drain_state(answer: dict[str, str]) -> str:
    """Whether one unit has drained, out of `unit_drain`'s answer.

    A drain is two facts together: systemd holds no running unit under the
    name, which is a name it does not load at all or a unit that is
    `inactive`, and the cgroup of that name is gone or says `populated 0`.
    Every other state is a unit whose processes are still there or are still
    being signalled: `deactivating` and `reloading` each still hold one, and
    `activating` and `failed` are not a drain either. A field systemd does not
    print, and a cgroup answer that is neither `populated 0`, `populated 1`
    nor a cgroup that is gone, are answers nothing was read from, and they
    prove neither. A cgroup is gone only where the slice that held it can be
    read."""
    load = answer.get("load", "")
    active = answer.get("active", "")
    cgroup = answer.get("cgroup", "")
    if load not in LOAD_STATES or active not in SYSTEMCTL_STATES:
        return UNREAD
    if "cgroup-gone" in cgroup or "populated 0" in cgroup:
        empty = True
    elif "populated 1" in cgroup:
        empty = False
    else:
        return UNREAD
    stopped = load == "not-found" or active == "inactive"
    return DRAINED if stopped and empty else LIVE


def drainage_verdict(answers: dict[str, dict[str, str]]) -> tuple[bool, str]:
    """Every unit of a set has drained, with one answer for each name the
    caller asked about. A unit nothing was read of, and a run whose turns
    named no unit at all, each answer unread and fail the claim: without that
    a drain nothing was read of counts as a drain, which is how a claim about
    every run's scope passes on the scopes it happened to have read."""
    states = {name: drain_state(answer) for name, answer in answers.items()}
    unread = sorted(name for name, state in states.items() if state == UNREAD)
    live = sorted(name for name, state in states.items() if state == LIVE)
    return (bool(states) and not unread and not live), (
        f"units={len(states)} unread={unread} live={live}"
    )


def catalog_pin(key: str) -> dict[str, str]:
    """The version, command, checkout and pinned commit of one catalog row, read
    from this checkout. The pin is the claim a measured host is held to, so it comes
    from the tree being proved and never from the host."""
    name = CATALOG_IDS.get(key)
    if name is None:
        return {}
    path = Path(__file__).resolve().parent.parent / CATALOG_DIR / f"{name}.toml"
    try:
        with path.open("rb") as handle:
            pinned = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    source = pinned.get("source") or {}
    return {
        "version": str(pinned.get("version") or ""),
        "command": str(pinned.get("command") or ""),
        "commit": str(source.get("commit") or ""),
        "checkout": str(source.get("checkout") or "").removeprefix("~/"),
    }


def measured_command(host: Host, key: str, pin: dict[str, str]) -> list[str]:
    """The command step 3 runs, as root, for one CLI. Setup's own launcher on
    the PATH answers for every CLI but Hermes, whose launcher there starts the
    desktop's install, a file the desktop account may write. A run launches the
    program inside the package environment of the root-owned tree setup built
    beside it, and so does this. That program knows its version only when it is
    told where its checkout is. A tree with no such program, or with two, names
    a path nothing is at, so the CLI prints no version."""
    if key != "hermes":
        return [pin.get("command") or key]
    tree = Path(HERMES_RUNTIME_PARENT, pin.get("version", ""))
    checkout = tree / pin.get("checkout", "")
    programs = host.py(
        "3e-hermes-environment",
        GLOB.format(pattern=str(checkout.parent / HERMES_PROGRAMS)),
    )
    found = programs if isinstance(programs, list) and len(programs) == 1 else []
    program = str(found[0]) if found else f"{checkout}/no-program"
    return ["/usr/bin/env", f"HERMES_INSTALL_ROOT={checkout}", program]


def signed_curl(token_file: str, path: str, options: str = "") -> str:
    """The shell command that sends the run service one request signed with the
    bearer in a root-only file on the host. curl reads the header from its
    standard input, and `printf` is the shell's own, so the bearer is in no
    process's arguments, which every account on the host can read. `CURL` reads
    no settings file, so none can make curl print the header it sends."""
    return (
        f"printf 'Authorization: Bearer %s\\n' \"$(cat {shlex.quote(token_file)})\" | "
        f"{CURL} -sS -H @- {options} --unix-socket {RUN_SERVICE_SOCKET} "
        f"http://localhost/v1{path}"
    )


def status_with_bearer(host: Host, label: str, token_file: str, path: str) -> str:
    """The status code the run service answers one signed request with. The
    bearer is read on the host and never printed, so neither this proof's
    output nor its evidence holds one: the script carries the path and the
    answer carries the code."""
    request = signed_curl(token_file, path, "-o /dev/null -w '%{http_code}'")
    return host.sh(
        label,
        f'code=$({request}) || code=curl-failed\nprintf "%s\\n" "$code"\n',
    ).strip()


def status_without_bearer(host: Host, label: str, path: str) -> str:
    return host.sh(
        label,
        f"code=$({CURL} -sS -o /dev/null -w '%{{http_code}}' "
        f"--unix-socket {RUN_SERVICE_SOCKET} "
        f"http://localhost/v1{path}) || code=curl-failed\n"
        'printf "%s\\n" "$code"\n',
    ).strip()


def digest_with_bearer(
    host: Host, label: str, token_file: str, path: str
) -> tuple[str, str]:
    """The status of one signed request and the sha256 of the bytes it
    returned. The bytes land in a root-only directory on the host, are hashed
    there and removed with it, so neither they nor the bearer reach this
    output or --out: what comes back is a status and a digest."""
    request = signed_curl(token_file, path, "-o \"$work/bytes\" -w '%{http_code}'")
    text = host.sh(
        label,
        "work=$(mktemp -d)\n"
        "trap 'rm -rf \"$work\"' EXIT\n"
        f"code=$({request}) || code=curl-failed\n"
        'printf "%s\\n" "$code"\n'
        'if [ -s "$work/bytes" ]; then\n'
        '  sha256sum "$work/bytes" | cut -d" " -f1\n'
        "else\n"
        "  echo no-bytes\n"
        "fi\n",
    )
    status, _, digest = text.strip().partition("\n")
    return status.strip(), digest.strip()


def exported_digest(host: Host, run_id: str, name: str) -> str:
    """The digest of one recording as `run artifacts --out` copies it. The copy
    is private to the run, so it goes when the shell ends, however it ends."""
    return host.sh(
        "3e-artifact-copy",
        "work=$(mktemp -d)\n"
        "trap 'rm -rf \"$work\"' EXIT\n"
        f'{ROMPER} run artifacts {shlex.quote(run_id)} --out "$work" >/dev/null\n'
        f'sha256sum "$work"/{shlex.quote(name)} | cut -d" " -f1\n',
    ).strip()


def answer_with_bearer(host: Host, label: str, token_file: str, path: str) -> object:
    """What the run service answers one signed request with. The body is kept
    under --out like every other answer; only the verdict reaches stdout."""
    text = host.sh(label, f"{signed_curl(token_file, path)}\n")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def create_run(
    proof: Proof, label: str, *arguments: str
) -> tuple[int, dict[str, object]]:
    """One `romper run create`, with the run it stored remembered as this
    proof's own. Every create of this mode goes through here, so the list of
    the proof's runs is one list and no step has to keep its own."""
    code, created = run_cli(proof.host, label, "create", *arguments)
    run_id = created.get("run_id")
    if isinstance(run_id, str):
        proof.created(run_id)
    return code, created


def web_page(
    host: Host, label: str, accounts: dict[str, int], page: str
) -> dict[str, str]:
    """One page of the desktop's own web service, read as the desktop account
    reads it, with the status curl saw. The firewall lets that account reach
    the loopback port and no other, so this is the reach a client past
    Cloudflare Access has."""
    text = host.sh(
        label,
        "set +e\n"
        f"setpriv --reuid={accounts['desktop_uid']} "
        f"--regid={accounts['desktop_gid']} --clear-groups /usr/bin/{CURL} -sS "
        f"-w '\\n{WEB_STATUS}%{{http_code}}\\n' "
        f"http://127.0.0.1:{WEB_PORT}{page} 2>/dev/null\n"
        f"[ $? -eq 0 ] || printf '{WEB_STATUS}curl-failed\\n'\n"
        "exit 0\n",
    )
    return web_answer(text)


def web_bytes(
    host: Host, label: str, accounts: dict[str, int], page: str
) -> dict[str, str]:
    """One file the desktop's web service serves, as the desktop account gets
    it: the status, the digest of the bytes and how many there were. A video
    is bytes, not text, so it is hashed and counted on the host and never
    crosses this pipe: `Host._run` decodes what it reads as UTF-8, and an MP4
    would end the whole proof on the first byte that is not.

    The file the bytes land in is made before the privileges are dropped and
    given to the account that fetches them: `mktemp -d` makes a directory only
    root may write in, and curl as the desktop account could not open a file
    inside it. Root reads the file back, and the directory goes with it. A
    `mktemp` that fails ends the readback before it names any path."""
    text = host.sh(
        label,
        # The directory is made with `set -e` still in force, so a `mktemp`
        # that failed ends the script here. Under `set +e` it would leave
        # `work` empty, and every path below would be the absolute path
        # `/bytes`, which root would truncate, chown and chmod, following any
        # symlink somebody had left at that name.
        "work=$(mktemp -d)\n"
        "set +e\n"
        'printf "" > "$work/bytes"\n'
        f"chown {accounts['desktop_uid']}:{accounts['desktop_gid']} "
        '"$work/bytes"\n'
        'chmod 0600 "$work/bytes"\n'
        'chmod 0711 "$work"\n'
        f"setpriv --reuid={accounts['desktop_uid']} "
        f"--regid={accounts['desktop_gid']} --clear-groups /usr/bin/{CURL} -sS "
        f"-o \"$work/bytes\" -w '{WEB_STATUS}%{{http_code}}\\n' "
        f"http://127.0.0.1:{WEB_PORT}{page} 2>/dev/null\n"
        f"[ $? -eq 0 ] || printf '{WEB_STATUS}curl-failed\\n'\n"
        'if [ -s "$work/bytes" ]; then\n'
        '  printf "%s %s\\n" "$(stat -c %s "$work/bytes")" '
        '"$(sha256sum "$work/bytes" | cut -d" " -f1)"\n'
        "else\n"
        '  printf "0 no-bytes\\n"\n'
        "fi\n"
        'rm -rf "$work"\n'
        "exit 0\n",
    )
    answer = web_answer(text)
    size, _, digest = answer["body"].strip().partition(" ")
    return {
        "status": answer["status"],
        "bytes": size.strip(),
        "sha256": digest.strip(),
    }


def recordings(host: Host, label: str) -> object:
    """Every desktop recording this host holds, read out of its own files and
    nothing else. The recordings are the desktop's data: this reads them and
    writes nothing, so the proof can never prune, interrupt or rewrite one."""
    return host.py(label, RECORDINGS.format(path=RECORDINGS_DIR))


def control_choice(listing: object) -> tuple[dict[str, object] | None, str, str]:
    """8. Which recording the run denial is read against, and why there is
    none when there is none. The control is a recording this host already
    made, read whole: making one prunes the oldest recordings to free its own
    budget (`romper/record.py` `start` calls `_prune`), which this proof may
    not do to a person's data.

    A host that records nothing has no control to offer, and the claim is
    BLOCKED. A host whose recorder left failed recordings and no playable one
    is a recorder that failed, which is a FAIL: that is the regression this
    control exists to catch."""
    if not isinstance(listing, list):
        return None, BLOCKED, f"{RECORDINGS_DIR} could not be read: {listing}"
    rows = [row for row in listing if isinstance(row, dict)]
    if not rows:
        return None, BLOCKED, "this host holds no desktop recording to read"
    complete = sorted(
        (row for row in rows if row.get("state") == "complete"),
        key=lambda row: (float(row.get("started") or 0), str(row.get("id"))),
    )
    playable = [row for row in complete if row.get("sha256") and row.get("bytes")]
    if playable:
        return playable[-1], PASS, ""
    if complete:
        return (
            None,
            FAIL,
            f"complete={len(complete)} of {len(rows)} recordings name no bytes",
        )
    failed = [row for row in rows if row.get("state") == "failed"]
    if failed:
        return (
            None,
            FAIL,
            (
                f"the desktop recorder left failed={len(failed)} of "
                f"{len(rows)} recordings and no complete one"
            ),
        )
    return (
        None,
        BLOCKED,
        f"none of this host's {len(rows)} recordings is complete yet",
    )


def hold_run(proof: Proof, label: str, agent: str, *arguments: str) -> str:
    """One run of the hold repository: its worker holds until it is stopped, so
    the proof can read the host while a worker is live."""
    code, created = create_run(
        proof,
        label,
        "--repo",
        "hold",
        "--agent",
        agent,
        "--prompt",
        "hold",
        *arguments,
    )
    run_id = created.get("run_id")
    if code != 0 or not isinstance(run_id, str):
        raise HostError(f"{label} created no run: rc={code} {created.get('error')!r}")
    return run_id


def scratch_run(proof: Proof, label: str, agent: str) -> str:
    """One run of the scratch repository: its worker makes one small change
    and ends, so the run completes with nothing stopping it. That is what the
    queued run of the burst has to be, because a run the proof stops proves
    only that it was stopped."""
    code, created = create_run(
        proof,
        label,
        "--repo",
        "scratch",
        "--agent",
        agent,
        "--prompt",
        "complete one host run",
    )
    run_id = created.get("run_id")
    if code != 0 or not isinstance(run_id, str):
        raise HostError(f"{label} created no run: rc={code} {created.get('error')!r}")
    return run_id


def live_runs(rows: dict[str, dict[str, object]], mine: list[str]) -> list[str]:
    """12. Which of this proof's own runs are still active, out of the store's
    rows. A run of somebody else's is not this proof's to stop, and a run that
    has settled is nothing to stop."""
    return [run for run in mine if str(rows.get(run, {}).get("state")) in ACTIVE_STATES]


def held_workers(rows: dict[str, dict[str, object]], mine: list[str]) -> list[str]:
    """12. Which of this proof's own runs the store says still hold a worker.

    A row's `worker_held` is set when nothing proved the run's worker gone, and
    the run keeps the scheduler's slot for as long as it stays set
    (`romper/runs/store.py` `SLOT_HELD_SQL`). Settling does not clear it: a run
    that settled with an undrained scope is in a terminal state with a process
    that may still write to its worktree, its snapshot store and its
    artifacts. So this is nothing to stop and nothing to remove either."""
    return [
        run
        for run in mine
        if str(rows.get(run, {}).get("worker_held", 0)) not in ("0", "None", "")
    ]


def stop_verdict(
    runs: list[str], refused: list[str], unsettled: list[str]
) -> tuple[bool, str]:
    """12. Whether the stops took. A run that has already settled answers its
    settled row with exit 0, so a nonzero exit is a stop that did not happen,
    and a run that never reaches a settled state is a worker still running on
    this host. Either leaves the host holding work the proof started, so
    either is a failure and not a tidy-up detail."""
    return (not refused and not unsettled), (
        f"runs={len(runs)} refused={refused} unsettled={unsettled}"
    )


def stop_runs(
    proof: Proof, label: str, runs: list[str], what: str, *, step: str = "12"
) -> list[str]:
    """Stop every run named here, wait for each to settle, and report the
    outcome as a check of its own. The answer is every run that is still
    live: a stop the service refused, and a run whose worker never settled.
    Nothing may remove the files of one of those, because its worker can
    still be writing to them."""
    if not runs:
        return []
    host = proof.host
    refused: list[str] = []
    unsettled: list[str] = []
    for index, run_id in enumerate(runs):
        code, answer = run_cli(host, f"{label}-{index}", "stop", run_id)
        if code != 0:
            refused.append(f"{run_id}:{answer.get('error')!r}")
    for index, run_id in enumerate(runs):
        try:
            wait_settled(host, f"{label}-settled-{index}", run_id)
        except HostError:
            unsettled.append(run_id)
    proof.check(
        f"{step}: every run of {what} is stopped and settled",
        *stop_verdict(runs, refused, unsettled),
    )
    return sorted({*unsettled, *(entry.partition(":")[0] for entry in refused)})


def finish_proof_runs(proof: Proof) -> None:
    """12. What this mode leaves behind: nothing of its own. Every run it
    created and did not settle is stopped first, because a worker of a run
    whose directory is gone has nowhere to write; then each run directory
    goes, with its worktree, its snapshot store and its artifacts, and the
    removal is read back. The store keeps the row that named the directory:
    there is no command that removes a run, and a settled row names no work.

    A run that would not stop keeps its directory, and so does a run whose row
    still holds its worker, one a client has resumed since, and one whose
    recorder nothing proved gone. Each can still be writing to that directory,
    and a worker whose files are pulled out from under it is a second failure
    on top of the stop that did not take. The claim fails and names each
    directory it kept, so the person reading --out knows what is still on the
    host and which run it belongs to. A directory counts as removed only when
    the host says the path is not there.

    This runs however the mode ends, so a step that raised leaves no worker
    on the host and no recording on its disk.
    """
    host = proof.host
    mine = [run for run in proof.runs if RUN_ID_RE.fullmatch(run)]
    try:
        rows = run_rows(host, "3e-cleanup-rows")
    except HostError as error:
        proof.check("12: every run this proof created is stopped", False, str(error))
        return
    live = stop_runs(
        proof,
        "3e-cleanup-stop",
        live_runs(rows, proof.runs),
        "the mode's own, at the end",
    )
    if not mine:
        return
    name = "12: every run directory this proof made is removed"
    # The rows again, after the stops: a stop that could not prove the worker
    # gone leaves `worker_held` set on a row that has already settled, which
    # the read before the stops cannot show.
    try:
        settled = run_rows(host, "3e-cleanup-held")
        recorders = held_recorders(host, "3e-cleanup-recorders", mine)
    except HostError as error:
        proof.check(name, False, f"the rows could not be read back: {error}")
        return
    held = held_workers(settled, mine)
    keep = {*live, *live_runs(settled, mine), *held, *recorders}
    kept = sorted(f"{RUNS_DIR}/{run}" for run in mine if run in keep)
    paths = [f"{RUNS_DIR}/{run}" for run in mine if run not in keep]
    if paths:
        host.sh(
            "3e-cleanup-remove",
            "\n".join(f"rm -rf -- {shlex.quote(path)}" for path in paths),
        )
    left = sorted(
        path
        for path, info in owners(host, "3e-cleanup-left", paths).items()
        if info.get("missing") != errno.ENOENT
    )
    proof.check(
        name,
        not left and not kept,
        f"directories={len(paths)} left={left} kept_live={kept} "
        f"worker_held={sorted(f'{RUNS_DIR}/{run}' for run in held)} "
        f"recorder_held={recorders}",
    )


def fixture_agents(listed: object) -> list[str]:
    """Which adapter rows this host would run on the bundled fixture, which is
    every row with no configured worker of its own. Every check below that
    needs a live worker runs on these, so none of them needs a vendor install,
    a sign-in or a credential."""
    rows = listed.get("agents") if isinstance(listed, dict) else None
    if not isinstance(rows, list):
        return []
    return [
        str(row["agent"])
        for row in rows
        if isinstance(row, dict)
        and row.get("worker") == FIXTURE_WORKER
        and row.get("status") == "ready"
        and isinstance(row.get("agent"), str)
    ]


def check_3e_setup(proof: Proof, accounts: dict[str, int]) -> None:
    """2. What setup made for this sub-slice: the store at its own version, the
    Hermes runtime a run executes, the run display unit, the packages the run
    work declares, and the mode of every artifacts directory this host holds."""
    host = proof.host
    root = (accounts["root_uid"], accounts["root_gid"])
    version = store_version(host, "3e-store-version")
    proof.check(
        f"2: the runs store is at schema v{RUN_STORE_VERSION}",
        version == RUN_STORE_VERSION,
        f"user_version={version!r}",
    )

    pin = catalog_pin("hermes")
    tree = f"{HERMES_RUNTIME_PARENT}/{pin.get('version', '')}"
    checkout = f"{tree}/{pin.get('checkout', '')}"
    trees = owners(host, "3e-hermes-owners", [tree, checkout])
    if "missing" in trees.get(tree, {}):
        proof.blocked(
            "2: the Hermes runtime is root's own and at the pinned commit",
            "runtime_absent: setup built no runtime tree on this host",
        )
    else:
        head = host.sh(
            "3e-hermes-head",
            f"env -i /usr/bin/git -C {shlex.quote(checkout)} --git-dir=.git "
            "rev-parse --verify --quiet 'HEAD^{commit}' || true",
        ).strip()
        proof.check(
            "2: the Hermes runtime is root's own and at the pinned commit",
            *runtime_tree_verdict(
                trees.get(tree), trees.get(checkout), head, pin.get("commit", ""), root
            ),
        )

    unit_path = f"{UNIT_DIR}/{RUN_DISPLAY_TEMPLATE}"
    proof.check(
        "2: the run display unit is installed and recorded as romper's",
        *unit_recorded_verdict(
            owners(host, "3e-display-unit", [unit_path]).get(unit_path),
            ledger_lines(host, "3e-owned", OWNED_LEDGER),
            RUN_DISPLAY_TEMPLATE,
            root,
        ),
    )
    proof.check(
        "2: every package the run work declares is recorded and installed",
        *packages_verdict(
            ledger_lines(host, "3e-packages", PACKAGE_LEDGER),
            installed_packages(host, "3e-dpkg"),
        ),
    )

    rows = run_rows(host, "3e-rows")
    directories = [f"{RUNS_DIR}/{run}/{ARTIFACTS_DIR}" for run in rows]
    found = {
        path: info
        for path, info in owners(host, "3e-artifact-dirs", directories).items()
        if info.get("missing") != errno.ENOENT
    }
    proof.check(
        "2: every artifacts directory is root's own at mode 0700",
        *artifacts_dir_verdict(found, root),
    )


def check_3e_discovery(proof: Proof, tokens: dict[str, str]) -> object:
    """5. Readiness over the surfaces a client has. The answer's rows, what the
    answer may not carry, the refusals its door gives, and the refusal a run of
    a not-ready agent gets. The surfaces that need a bearer run only when the
    caller passed one, because a bearer is printed to a terminal alone."""
    host = proof.host
    code, listed = run_cli(host, "3e-agents-cli", "agents")
    passed, detail = agent_rows_verdict(listed)
    proof.check(
        "5: the local CLI names the nine adapter rows",
        code == 0 and passed,
        f"rc={code} {detail}",
    )
    names = (
        tailnet_name(host, "3e-tailnet-name"),
        host.sh("3e-hostname", "hostname -f || hostname").strip(),
    )
    proof.check(
        "5: the answer carries no path and no name of this host",
        *agents_privacy_verdict(json.dumps(listed, sort_keys=True), names),
    )
    proof.check(
        "5: GET /v1/agents with no bearer is 401",
        status_without_bearer(host, "3e-agents-401", "/agents") == RUN_UNAUTHORIZED,
    )
    if "read" in tokens:
        answer = answer_with_bearer(host, "3e-agents-rest", tokens["read"], "/agents")
        passed, detail = agent_rows_verdict(answer)
        proof.check("5: GET /v1/agents names the nine adapter rows", passed, detail)
        proof.check(
            "5: the CLI and the route answer the same rows",
            *same_rows_verdict({"cli": listed, "rest": answer}),
        )
    else:
        for name in (
            "5: GET /v1/agents names the nine adapter rows",
            "5: the CLI and the route answer the same rows",
        ):
            proof.blocked(name, "no --token-file: a bearer is printed to a terminal")
    if "scope-poor" in tokens:
        answered = status_with_bearer(
            host, "3e-agents-403", tokens["scope-poor"], "/agents"
        )
        proof.check(
            "5: a token without runs:read is refused 403",
            answered == "403",
            f"code={answered!r}",
        )
    else:
        proof.blocked(
            "5: a token without runs:read is refused 403",
            "no --scope-poor-token-file",
        )
    proof.blocked(
        "5: the MCP agents_list tool answers the same rows",
        "an MCP session is not driven from a readback",
    )

    rows = listed.get("agents") if isinstance(listed, dict) else []
    waiting = [
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("status") == "not_ready"
        and set(_refused_by_create(row)) - EGRESS_REASONS
    ]
    if not waiting:
        proof.blocked(
            "5: create refuses a not-ready agent and names its reasons",
            "create would refuse no agent on this host",
        )
    else:
        row = waiting[0]
        refused_code, refused = create_run(
            proof,
            "3e-create-not-ready",
            "--repo",
            "scratch",
            "--agent",
            str(row["agent"]),
            "--prompt",
            "this run is never created",
        )
        proof.check(
            "5: create refuses a not-ready agent and names its reasons",
            *refusal_verdict(
                refused_code,
                refused,
                "agent_not_ready",
                tuple(
                    reason
                    for reason in _refused_by_create(row)
                    if reason not in EGRESS_REASONS
                ),
            ),
        )
    return listed


def check_3e_concurrency(
    proof: Proof, fixtures: list[str], unrelated: str | None
) -> None:
    """6. The scheduler, against three runs started at once. The global limit
    holds, the per-agent limit holds while another agent starts, no more runs
    ever held a slot than the limit allows, and each run that held one had its
    own scope, worktree and snapshot store."""
    host = proof.host
    if len(fixtures) < 3:
        proof.blocked(
            "6: three runs at once leave the global limit full and one queued",
            f"needs three agents on the fixture, found {len(fixtures)}",
        )
        return
    chosen = fixtures[:BURST_RUNS]
    started: list[str] = []
    held: list[str] = []
    # Every row before the burst creates anything: a run that had given back
    # its slot by then is no part of the window the limit claim is about.
    before = run_rows(host, "3e-burst-before")
    clock = clock_offset(host, "3e-burst-clock-before")
    try:
        # The runs that fill the limit hold until they are stopped. The one
        # that has to wait for a slot is a run of the scratch repository, so
        # once a slot frees it is claimed and completes with nothing of this
        # proof touching it, which is the claim the plan makes of it.
        for agent in chosen[:GLOBAL_CONCURRENCY]:
            held.append(hold_run(proof, f"3e-burst-{agent}", agent))
        started = [
            *held,
            scratch_run(
                proof,
                f"3e-burst-{chosen[GLOBAL_CONCURRENCY]}",
                chosen[GLOBAL_CONCURRENCY],
            ),
        ]
        states, rows = _settle_burst(host, "3e-burst", started)
        waiting = {run: _blocked_by(host, "3e-burst-show", run) for run in started}
        proof.check(
            "6: three runs at once leave the global limit full and one queued",
            *burst_verdict(states, GLOBAL_CONCURRENCY, waiting),
        )
        # A run fills its slot from the claim, while its worker has no store
        # and no scope yet, and a run stopped that early never gets a scope.
        for index, run in enumerate(held):
            if states.get(run) in SLOT_STATES:
                wait_held(host, f"3e-burst-held-{index}", run)
        workspaces = {}
        for run in [run for run, state in states.items() if state in SLOT_STATES]:
            store = owners(
                host, f"3e-burst-store-{run}", [f"{RUNS_DIR}/{run}/snapshots.git"]
            )
            workspaces[run] = {
                "scope": last_scope(host, f"3e-burst-turns-{run}", run),
                "worktree": rows.get(run, {}).get("worktree"),
                "snapshots": "missing"
                not in store.get(f"{RUNS_DIR}/{run}/snapshots.git", {}),
            }
        proof.check(
            "6: each run that held a slot had its own scope, worktree and store",
            *distinct_workspaces_verdict(workspaces),
        )
    finally:
        stop_runs(proof, "3e-burst-stop", held, "the burst's two live runs")
    queued = [run for run in started if run not in held]
    for index, run_id in enumerate(queued):
        # Nothing stops this one: the stops above freed a slot, so the
        # scheduler claims it and its worker ends on its own.
        name = "6: the run that waited on the global limit then runs and completes"
        try:
            settled = wait_settled(host, f"3e-burst-queued-{index}", run_id)
        except HostError as error:
            proof.check(name, False, str(error))
            continue
        proof.check(
            name,
            str(settled.get("state")) == "completed"
            and str(settled.get("snapshot_status")) == "verified",
            f"state={settled.get('state')!r} "
            f"snapshot={settled.get('snapshot_status')!r}",
        )
    # The highest number of slots held at once, computed over the window these
    # runs span rather than sampled while they ran, once every one of them has
    # settled: the run that waited took a slot in this window too, and until
    # it ends its row bounds nothing.
    peak, overlap = slot_overlap(run_rows(host, "3e-burst-spans"), started, before)
    limit_name = "6: no more runs held a slot than the limit allows"
    # The rows of different runs are in order only on a clock nobody set.
    stepped = clock_offset(host, "3e-burst-clock-after") - clock
    if abs(stepped) > CLOCK_STEP_SECONDS:
        proof.blocked(
            limit_name, f"the host's clock was set by {stepped:.1f} s in the burst"
        )
    elif peak is None:
        proof.blocked(limit_name, overlap)
    elif peak < GLOBAL_CONCURRENCY:
        proof.blocked(
            limit_name,
            f"peak={peak} {overlap}: this host's [runs] max_concurrent is "
            f"not {GLOBAL_CONCURRENCY}, or no worker started",
        )
    else:
        passed, detail = peak_verdict(peak, GLOBAL_CONCURRENCY)
        proof.check(limit_name, passed, f"{detail} {overlap}")
    # Every run of the burst, not only the ones a readback happened to name a
    # scope for: a run left out of this map is a worker nothing was read of,
    # and the claim is about every run the step started.
    drained = {
        run: unit_drain(
            host,
            f"3e-burst-drain-{run}",
            last_scope(host, f"3e-burst-scope-{run}", run),
        )
        for run in started
    }
    proof.check(
        "6: every scope of a stopped run is gone",
        *drainage_verdict(drained),
    )
    if unrelated is None:
        proof.blocked(
            "6: a scope romper never recorded survives the stops",
            "no --unrelated-scope",
        )
    else:
        proof.check(
            "6: a scope romper never recorded survives the stops",
            is_active(unit_state(host, "3e-unrelated", unrelated)),
        )

    second: list[str] = []
    try:
        for agent in (chosen[0], chosen[0], chosen[1]):
            second.append(hold_run(proof, f"3e-agent-limit-{len(second)}", agent))
        states, _ = _settle_burst(host, "3e-agent-limit", second)
        waiting = {run: _blocked_by(host, "3e-agent-limit-show", run) for run in second}
        agents = dict(zip(second, (chosen[0], chosen[0], chosen[1]), strict=True))
        proof.check(
            "6: a second run of one agent waits while another agent starts",
            *agent_limit_verdict(states, agents, waiting),
        )
    finally:
        stop_runs(proof, "3e-agent-limit-stop", second, "the per-agent pair")


def _settle_burst(
    host: Host, label: str, started: list[str]
) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    """Wait until a burst has filled the limit and left a run queued. The
    states and the rows are the last ones read. How many workers were alive at
    once is not counted here: a count taken between two reads cannot say a
    limit was never passed, so `slot_overlap` computes it from the rows'
    timestamps afterwards."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    states: dict[str, str] = {}
    rows: dict[str, dict[str, object]] = {}
    while True:
        rows = run_rows(host, f"{label}-rows")
        states = {run: str(rows.get(run, {}).get("state")) for run in started}
        active = [state for state in states.values() if state in SLOT_STATES]
        if len(active) >= GLOBAL_CONCURRENCY and any(
            state == "queued" for state in states.values()
        ):
            return states, rows
        if time.monotonic() >= deadline:
            return states, rows
        time.sleep(2)


def _blocked_by(host: Host, label: str, run_id: str) -> object:
    """What one run's own view says it waits on, which is computed and stored
    nowhere."""
    shown = run_json(host, label, "show", run_id)
    queue = shown.get("queue")
    return queue.get("blocked_by") if isinstance(queue, dict) else None


READ_JSON = """
import json
try:
    with open({path!r}, encoding="utf-8") as handle:
        value = json.load(handle)
except (OSError, ValueError) as error:
    value = {{"unreadable": type(error).__name__}}
print(json.dumps(value))
"""

# What the file a GUI turn leaves is read for, in the order step 8 reads it.
# The first is the recording itself: a host that configured a screen and gave
# the run one has to leave a completed artifact, and everything after it needs
# that file to read anything at all.
ARTIFACT_CLAIMS = (
    "8: the GUI turn left one completed artifact",
    "8: the file one GUI turn left is root's alone",
    "8: the bytes the CLI copies out match the digest the row holds",
    "8: the artifact routes with no bearer are 401",
    "8: a repo-scoped read token lists the run's artifact",
    "8: the bytes the byte route serves match the digest the row holds",
    "8: a token for another repository is refused 403 on both routes",
    "8: the desktop's recording pages show nothing of the run",
    "8: a recording of the desktop's own is listed and its bytes are served",
)
# What the GUI step proves, named here so a host with no screen configured
# reports every one of them BLOCKED rather than silently proving none.
GUI_CLAIMS = (
    "7: the run's display is its own and runs as the run account",
    "7: the worker reaches its own display and no display beside it",
    "7: stopping the run releases exactly its own display",
    *ARTIFACT_CLAIMS,
)


def read_json(host: Host, label: str, path: str) -> object:
    return host.py(label, READ_JSON.format(path=path))


def desktop_state(host: Host, label: str) -> dict[str, object]:
    """What the desktop's own display looks like now: its socket, its unit's
    state and which start of that unit it is, so a desktop that was restarted
    is a change as well. A run may change none of the three. There is no record
    to read: `romper start` owns display 77, and the allocator that writes the
    records never hands it out."""
    socket = f"{X11_SOCKETS}/X{DESKTOP_DISPLAY}"
    unit = "romper-desktop.service"
    return {
        "socket": owners(host, f"{label}-socket", [socket]).get(socket),
        "unit": unit_state(host, f"{label}-unit", unit),
        "invocation": unit_property(host, f"{label}-invocation", unit, "InvocationID"),
    }


def check_3e_gui(
    proof: Proof, accounts: dict[str, int], fixtures: list[str]
) -> tuple[str, int] | None:
    """7. One run with a screen of its own: the display the allocator gave it,
    the account its server runs as, the socket on the host, and the desktop's
    own display left exactly as it was. The run is left running, because step 8
    reads what its turn recorded."""
    host = proof.host
    if not fixtures:
        for name in GUI_CLAIMS:
            proof.blocked(name, "no agent on this host runs the bundled fixture")
        return None
    desktop_before = desktop_state(host, "3e-desktop-before")
    code, created = create_run(
        proof,
        "3e-gui-create",
        "--repo",
        "hold",
        "--agent",
        fixtures[0],
        "--prompt",
        "hold",
        "--gui",
    )
    run_id = created.get("run_id")
    if code != 0 or not isinstance(run_id, str):
        refused, detail = refusal_verdict(code, created, GUI_DISABLED)
        proof.check(
            "7: a host with no screen configured refuses --gui with its own reason",
            refused,
            detail,
        )
        for name in GUI_CLAIMS:
            proof.blocked(name, f"create --gui answered {created.get('error')!r}")
        return None
    wait_held(host, "3e-gui-held", run_id)
    row = run_rows(host, "3e-gui-rows").get(run_id, {})
    number = row.get("display")
    if not isinstance(number, int):
        proof.check(
            "7: the run's display is its own and runs as the run account",
            False,
            f"the row names no display: display={number!r}",
        )
        for name in GUI_CLAIMS[1:]:
            proof.blocked(name, "the run's row names no display to read")
        stop_runs(
            proof,
            "3e-gui-stop-unnumbered",
            [run_id],
            "the screen that was not numbered",
        )
        return None
    unit = f"romper-run-display@{number}.service"
    proof.check(
        "7: the run's display is its own and runs as the run account",
        *display_record_verdict(
            read_json(host, "3e-gui-record", f"{DISPLAY_RECORDS}/{number}.json"),
            row,
            number,
            unit_property(host, "3e-gui-user", unit, "User"),
            owners(host, "3e-gui-socket", [f"{X11_SOCKETS}/X{number}"]).get(
                f"{X11_SOCKETS}/X{number}"
            ),
            accounts["run_uid"],
        ),
    )
    proof.check(
        "7: the display's own unit is running",
        is_active(unit_state(host, "3e-gui-unit", unit)),
    )
    proof.blocked(
        "7: the worker reaches its own display and no display beside it",
        "the fixture's probe marker has no display target: a sandbox's reach "
        "to the desktop display is read by the exit gate's x11-display target",
    )
    proof.check(
        "7: the desktop's own display is untouched while a run holds one",
        *untouched_verdict(desktop_before, desktop_state(host, "3e-desktop-during")),
    )
    return run_id, number


def check_3e_artifacts(
    proof: Proof,
    accounts: dict[str, int],
    gui: tuple[str, int] | None,
    tokens: dict[str, str],
) -> None:
    """8. What a GUI turn left behind, and who may read it. The run is stopped
    first, because the artifact's row and its digest are written at the turn's
    settle, and the display it held is released by the same settle (step 7's
    last claim)."""
    host = proof.host
    if gui is None:
        return
    run_id, number = gui
    before = dir_names(host, "3e-displays-before-stop", DISPLAY_RECORDS)
    desktop_before = desktop_state(host, "3e-desktop-before-stop")
    stop_runs(proof, "3e-gui-stop", [run_id], "the GUI run")
    after = displays_after_release(host, "3e-displays-after-stop", number)
    proof.check(
        "7: stopping the run releases exactly its own display",
        *display_released_verdict(before, after, number),
    )
    proof.check(
        "7: the desktop's own display is untouched by the run's stop",
        *untouched_verdict(
            desktop_before, desktop_state(host, "3e-desktop-after-stop")
        ),
    )

    rows = artifact_rows(host, "3e-artifact-rows", run_id)
    finished = [row for row in rows if row.get("state") == "complete"]
    reasons = sorted({str(row.get("state")) for row in rows})
    # This host configured a screen, the run was given one and its turn ran,
    # so a recording that never completed is the recorder failing. That is the
    # regression this step exists to catch, and a blocked verdict would hide
    # it; the claims after it have no file to read and say so.
    proof.check(
        ARTIFACT_CLAIMS[0],
        bool(finished),
        f"rows={len(rows)} states={reasons}",
    )
    if not finished:
        for name in ARTIFACT_CLAIMS[1:]:
            proof.blocked(name, "the run left no completed artifact to read")
        return
    artifact = finished[-1]
    artifact_name = str(artifact.get("name"))
    path = f"{RUNS_DIR}/{run_id}/{ARTIFACTS_DIR}/{artifact_name}"
    root = (accounts["root_uid"], accounts["root_gid"])
    as_run = host.sh(
        "3e-artifact-as-run",
        f"if setpriv --reuid={accounts['run_uid']} --regid={accounts['run_gid']} "
        f"--clear-groups /usr/bin/cat {shlex.quote(path)} >/dev/null 2>&1; "
        "then echo opened; else echo refused; fi\n",
    )
    as_root = host.sh(
        "3e-artifact-as-root",
        f"if /usr/bin/cat {shlex.quote(path)} >/dev/null 2>&1; "
        "then echo opened; else echo refused; fi\n",
    )
    copied = exported_digest(host, run_id, artifact_name)
    proof.check(
        ARTIFACT_CLAIMS[1],
        *artifact_file_verdict(
            owners(host, "3e-artifact-owner", [path]).get(path),
            root,
            as_run,
            as_root,
            str(artifact.get("sha256") or ""),
            copied,
        ),
    )
    proof.check(
        ARTIFACT_CLAIMS[2],
        bool(copied) and copied == str(artifact.get("sha256") or ""),
        f"digests_match={bool(copied) and copied == artifact.get('sha256')}",
    )
    artifact_id = str(artifact.get("artifact_id"))
    # The two routes a client reads an artifact through: the listing, and the
    # bytes. Both are the same action and the same grant, so both are read
    # here with each kind of bearer the plan names.
    routes = (
        f"/runs/{run_id}/artifacts",
        f"/runs/{run_id}/artifacts/{artifact_id}",
    )
    unsigned = [
        status_without_bearer(host, f"3e-artifact-401-{index}", path)
        for index, path in enumerate(routes)
    ]
    proof.check(
        ARTIFACT_CLAIMS[3],
        all(code == RUN_UNAUTHORIZED for code in unsigned),
        f"codes={unsigned}",
    )
    if "read" in tokens:
        listed = answer_with_bearer(host, "3e-artifact-rest", tokens["read"], routes[0])
        named = json.dumps(listed) if listed is not None else ""
        proof.check(
            ARTIFACT_CLAIMS[4],
            artifact_id in named,
            f"listed={isinstance(listed, dict)}",
        )
        status, digest = digest_with_bearer(
            host, "3e-artifact-bytes", tokens["read"], routes[1]
        )
        proof.check(
            ARTIFACT_CLAIMS[5],
            *artifact_bytes_verdict(status, digest, str(artifact.get("sha256") or "")),
        )
    else:
        for name in (
            ARTIFACT_CLAIMS[4],
            ARTIFACT_CLAIMS[5],
        ):
            proof.blocked(name, "no --token-file: a bearer is printed to a terminal")
    if "other-repo" in tokens:
        answered = [
            status_with_bearer(
                host, f"3e-artifact-403-{index}", tokens["other-repo"], path
            )
            for index, path in enumerate(routes)
        ]
        proof.check(
            ARTIFACT_CLAIMS[6],
            all(code == "403" for code in answered),
            f"codes={answered}",
        )
    else:
        proof.blocked(
            ARTIFACT_CLAIMS[6],
            "no --other-repo-token-file",
        )
    chosen, verdict, reason = control_choice(recordings(host, "3e-recordings"))
    if chosen is None:
        for name in (
            ARTIFACT_CLAIMS[7],
            ARTIFACT_CLAIMS[8],
        ):
            # A host that records nothing is a prerequisite this proof may not
            # install; a recorder that left failures is a regression.
            if verdict == BLOCKED:
                proof.blocked(name, reason)
            else:
                proof.check(name, False, reason)
        return
    control = str(chosen.get("id") or "")
    listings = {
        page: web_page(host, f"3e-web-{index}", accounts, page)
        for index, page in enumerate(WEB_LISTINGS)
    }
    run_bytes = web_bytes(
        host, "3e-web-run-bytes", accounts, WEB_VIDEO.format(ident=artifact_id)
    )
    control_bytes = web_bytes(
        host, "3e-web-control-bytes", accounts, WEB_VIDEO.format(ident=control)
    )
    proof.check(
        ARTIFACT_CLAIMS[7],
        *web_denial_verdict(listings, run_bytes, artifact_id, control),
    )
    proof.check(
        ARTIFACT_CLAIMS[8],
        *web_control_verdict(
            listings, control_bytes, control, str(chosen.get("sha256") or "")
        ),
    )


# What step 9 proves. They are named here so a host this proof may not restart
# reports every one of them BLOCKED rather than a restart it did not order.
RECOVERY_CLAIMS = (
    "9: a restart settles every live run interrupted",
    "9: the recorder unit is gone and its artifact row has settled",
    "9: the restart released the GUI run's display and no other",
    "9: the desktop's own display is untouched by the restart",
    "9: every interrupted run resumes and its new turn runs and ends",
)


def wait_new_turn(
    host: Host, label: str, run_id: str, before: int
) -> list[dict[str, object]]:
    """Wait until a run has a turn after the ones it had, and that turn names a
    scope of its own and has left `queued`: the worker systemd started for it
    has taken it. The driver names the scope before it launches, and until the
    worker has the turn the service refuses to steer it or interrupt it. The
    rows are the last ones read, whether or not it happened."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while True:
        turns = turn_rows(host, label, run_id)
        if (
            len(turns) > before
            and str(turns[-1].get("scope_unit") or "")
            and str(turns[-1].get("state")) != "queued"
        ):
            return turns
        if time.monotonic() >= deadline:
            return turns
        time.sleep(2)


def wait_turn_end(host: Host, label: str, run_id: str) -> list[dict[str, object]]:
    """Wait until a run's newest turn has ended, whichever way it ended. The
    rows are the last ones read, so a turn that never ends is read back as the
    live state it is still in."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while True:
        turns = turn_rows(host, label, run_id)
        if turns and str(turns[-1].get("state")) not in LIVE_TURN_STATES:
            return turns
        if time.monotonic() >= deadline:
            return turns
        time.sleep(2)


def settled_recording_verdict(rows: list[dict[str, object]]) -> tuple[bool, str]:
    """9. What a restart leaves of the recording it cut. A daemon that is asked
    to stop ends each turn itself, and that turn's teardown stops the recorder
    and reads the file, so the row is `complete` with the bytes it counted. A
    daemon that died first leaves the row to the next start, which fails it. A
    row still `recording` is one nothing settled."""
    last = rows[-1] if rows else {}
    state = last.get("state")
    counted = isinstance(last.get("bytes"), int) and int(str(last["bytes"])) > 0
    passed = state == "failed" or (
        state == "complete" and counted and bool(last.get("sha256"))
    )
    return passed, f"rows={len(rows)} artifact={state!r} counted={counted}"


def check_3e_recovery(
    proof: Proof, fixtures: list[str], *, restart_allowed: bool
) -> None:
    """9. A daemon restart with two runs live, one of them with a screen. Both
    settle interrupted with a snapshot git itself verifies, both scopes are
    gone, the recorder unit is gone with its artifact row settled, the display
    the GUI run held is released, the desktop's display is untouched, and each
    run's resume runs a turn.

    The restart is the whole host's, so it is behind the operator's flag and
    nothing here is created without it."""
    host = proof.host
    if len(fixtures) < 2:
        for name in RECOVERY_CLAIMS:
            proof.blocked(
                name, f"needs two agents on the fixture, found {len(fixtures)}"
            )
        return
    if not restart_allowed:
        for name in RECOVERY_CLAIMS:
            proof.blocked(name, f"{RESTART_FLAG} was not passed. {RESTART_CONSENT}")
        return
    desktop_before = desktop_state(host, "3e-recovery-desktop-before")
    started: list[str] = []
    scopes: dict[str, str] = {}
    try:
        # The plan's step 9 wants two live runs with a screen on one of them,
        # so the first run asks for one. A host with no screen configured
        # refuses that request, and the claims that need a recorder and a
        # display are blocked rather than answered by a run that has neither.
        code, created = create_run(
            proof,
            "3e-recovery-gui",
            "--repo",
            "hold",
            "--agent",
            fixtures[0],
            "--prompt",
            "hold",
            "--gui",
        )
        gui_run = created.get("run_id") if code == 0 else None
        screenless = (
            None
            if isinstance(gui_run, str)
            else (f"create --gui answered {created.get('error')!r}")
        )
        if isinstance(gui_run, str):
            started.append(gui_run)
        else:
            started.append(hold_run(proof, "3e-recovery-headless", fixtures[0]))
        started.append(hold_run(proof, "3e-recovery-second", fixtures[1]))
        for index, run_id in enumerate(started):
            wait_held(host, f"3e-recovery-held-{index}", run_id)
            # Every run that was live gets an entry, so the drainage readback
            # names each of them. A held worker whose turn named no scope is
            # a scope this proof cannot read, not a scope that has drained.
            scopes[run_id] = last_scope(host, f"3e-recovery-turns-{index}", run_id)
        rows = run_rows(host, "3e-recovery-rows")
        display = rows.get(str(gui_run), {}).get("display")
        before_displays = dir_names(
            host, "3e-recovery-displays-before", DISPLAY_RECORDS
        )
        turns_before = {
            run_id: len(turn_rows(host, f"3e-recovery-count-{index}", run_id))
            for index, run_id in enumerate(started)
        }

        # The last thing read before the restart: the daemon settles every
        # active run at its next start, so a restart here would interrupt work
        # this proof knows nothing about. Nothing is proved and nothing is
        # ordered.
        blocked = restart_refusal(
            proof, "3e-recovery-active", proof.runs, restart_allowed
        )
        if blocked is not None:
            for name in RECOVERY_CLAIMS:
                proof.blocked(name, blocked)
            return
        host.sh("3e-recovery-restart", f"systemctl restart {SERVICE}")
        settled = {
            run_id: wait_settled(host, f"3e-recovery-settled-{index}", run_id)
            for index, run_id in enumerate(started)
        }
        states = {run: str(row.get("state")) for run, row in settled.items()}
        snapshots: dict[str, dict[str, object]] = {}
        for index, run_id in enumerate(started):
            try:
                snapshots[run_id] = snapshot_refs(
                    host, f"3e-recovery-snapshot-{index}", run_id
                )
            except HostError as error:
                snapshots[run_id] = {"fsck": str(error), "revision_sha": ""}
        # A scope with no name is not asked after, and the verdict calls a run
        # with no answer unread rather than drained.
        live = {
            run: unit_drain(host, f"3e-recovery-scope-{run}", unit)
            for run, unit in scopes.items()
        }
        recorders = (
            artifact_rows(host, "3e-recovery-artifacts", gui_run)
            if isinstance(gui_run, str)
            else []
        )
        recorder: dict[str, str] = {}
        if recorders:
            recorder = unit_drain(
                host, "3e-recovery-recorder", str(recorders[-1].get("unit") or "")
            )
        settled_ok, recovered = recovery_verdict(states, live, snapshots)
        proof.check(RECOVERY_CLAIMS[0], settled_ok, f"{recovered} {RESTART_CONSENT}")
        if screenless is not None:
            proof.blocked(RECOVERY_CLAIMS[1], screenless)
            proof.blocked(RECOVERY_CLAIMS[2], screenless)
        else:
            # A GUI run that recorded nothing is a recorder regression, which
            # is the thing this claim exists to catch, so a missing row fails.
            # The recorder is read for a drain like a run's scope: an artifact
            # row that named no unit, and a unit that is still being
            # signalled, are each a recorder nothing proved gone.
            row_settled, shown = settled_recording_verdict(recorders)
            proof.check(
                RECOVERY_CLAIMS[1],
                row_settled and drain_state(recorder) == DRAINED,
                f"{shown} recorder={drain_state(recorder)} {recorder}",
            )
            if isinstance(display, int):
                proof.check(
                    RECOVERY_CLAIMS[2],
                    *display_released_verdict(
                        before_displays,
                        displays_after_release(
                            host, "3e-recovery-displays-after", display
                        ),
                        display,
                    ),
                )
            else:
                proof.check(
                    RECOVERY_CLAIMS[2],
                    False,
                    f"the GUI run's row named no display: display={display!r}",
                )
        proof.check(
            RECOVERY_CLAIMS[3],
            *untouched_verdict(
                desktop_before, desktop_state(host, "3e-recovery-desktop-after")
            ),
        )
        resumed: dict[str, dict[str, object]] = {}
        for index, run_id in enumerate(started):
            code, answer = run_cli(
                host,
                f"3e-recovery-resume-{index}",
                "resume",
                run_id,
                "--prompt",
                "one more turn",
            )
            turns = wait_new_turn(
                host, f"3e-recovery-resumed-{index}", run_id, turns_before[run_id]
            )
            # The hold repository's worker holds every turn it is given, so
            # the end this step reads is the one it asks for.
            run_cli(host, f"3e-recovery-resume-interrupt-{index}", "interrupt", run_id)
            ended = wait_turn_end(host, f"3e-recovery-resume-end-{index}", run_id)
            resumed[run_id] = {
                "accepted": code == 0 and answer.get("error") is None,
                "turns_before": turns_before[run_id],
                "turns_after": len(turns),
                "scope": str(turns[-1].get("scope_unit") or "") if turns else "",
                "turn_state": str(ended[-1].get("state")) if ended else "",
            }
        proof.check(RECOVERY_CLAIMS[4], *resume_verdict(resumed))
    finally:
        # The restart settles both runs and each resumed turn is interrupted,
        # so on a healthy host nothing is left to stop, and the service refuses
        # a stop of a run that has settled. What this finds live is a run a
        # refused restart or a step that raised left behind.
        stop_runs(
            proof,
            "3e-recovery-stop",
            live_runs(run_rows(host, "3e-recovery-live"), started),
            "the restart step",
        )


def check_3e_preserved(proof: Proof, before: dict[str, object]) -> None:
    """10. What the whole mode must leave exactly as it found it, read after
    step 12 has stopped the mode's runs and removed their directories: the
    cleanup is part of what this mode does to the host, so a unit, a package
    or a listener it leaves behind is a change this has to see."""
    proof.check(
        "10: every unit, package, Serve entry, table and endpoint is unchanged",
        *preserved_verdict(before, _preserved(proof.host, "3e-after")),
    )


def _preserved(host: Host, label: str) -> dict[str, object]:
    """The host outside romper's runs, read twice and compared whole: every
    listening socket, the contents and the active state of every unit in
    romper's unit directory, the packages installed and the packages romper
    recorded as its own, the Serve configuration, the firewall's own tables,
    what the two tailnet doors answer, and the desktop's display. The unit
    directory is `unit_snapshot`'s two fields."""
    return {
        "listeners": listeners(host, f"{label}-listeners"),
        **unit_snapshot(host, label),
        "packages": sorted(installed_packages(host, f"{label}-dpkg")),
        "recorded_packages": sorted(
            ledger_lines(host, f"{label}-packages", PACKAGE_LEDGER)
        ),
        "serve": serve_configuration(host, f"{label}-serve"),
        "firewall": firewall_tables(host, f"{label}-firewall"),
        "endpoints": endpoint_codes(
            host,
            f"{label}-endpoints",
            tailnet_name(host, f"{label}-tailnet-name"),
            tailnet_addresses(host, f"{label}-tailnet"),
        ),
        "desktop": desktop_state(host, f"{label}-desktop"),
    }


# What step 3 asks each CLI, with `/opt/romper/apps/bin` on PATH, where setup
# puts the launchers. Every answer is kept under --out: this is a measurement,
# and the row it confirms or corrects is read by a person from that file.
MEASURE = """
export PATH=/opt/romper/apps/bin:$PATH
HOME=$(mktemp -d) || exit 1
export HOME
trap 'rm -rf "$HOME"' EXIT
type -a {command} 2>&1 || true
{command} --version 2>&1 | head -5 || true
{command} --help 2>&1 | head -120 || true
for sub in {subcommands}; do
  printf '\\n--- %s --help\\n' "$sub"
  {command} "$sub" --help 2>&1 | head -60 || true
done
shown=$({command} --version 2>&1) || shown=
printf '\\n{marker}%s\\n' "${{shown%%$'\\n'*}}"
"""
# The line the measurement ends with, which is the one claim this proof reads
# out of it rather than keeping for a person. It is empty when the program
# failed: the shell's own words about a file it cannot run hold that file's
# path, and a path may hold the version.
VERSION_MARKER = "romper-measured-version="
# The prompt a real turn gets. It asks for one small file, so the diff the
# snapshot store answers with is one a reader can check at a glance.
REAL_PROMPT = (
    "Create a file named ROMPER_PROOF.txt whose only line is READY. "
    "Change nothing else."
)
REAL_FILE = "ROMPER_PROOF.txt"


def measured_version(text: str) -> str:
    """The version line the measurement ended with."""
    for line in reversed(text.splitlines()):
        if line.startswith(VERSION_MARKER):
            return line[len(VERSION_MARKER) :].strip()
    return ""


def check_3e_real_adapter(proof: Proof, key: str, listed: object) -> None:
    """3 and 4. One real CLI: measured against its pin, then driven for the
    three turns O9 budgets for it, a create, a resume and either a steer or an
    interrupt. A missing install, a missing sign-in or a missing credential is
    BLOCKED here and never PASS, and the sub-slice's verdict is then
    inconclusive rather than passing."""
    host = proof.host
    claims = (
        f"3: {key} on this host is the build the catalog pins",
        f"4: {key} completes a real turn whose change is in the snapshot store",
        f"4: {key} resumes in a new process",
        f"4: {key} answers a steer or an interrupt",
        f"4: {key} records the usage its row declares",
    )
    rows = listed.get("agents") if isinstance(listed, dict) else []
    row = next(
        (one for one in rows if isinstance(one, dict) and one.get("agent") == key),
        None,
    )
    reason = adapter_blocked_reason(row, key)
    if reason is not None or not isinstance(row, dict):
        for name in claims:
            proof.blocked(name, reason or "adapter_absent")
        return
    if row.get("version") is None:
        # The row names no version when `[runs.agents]` pins a binary by its
        # digest. A run executes that one, and readiness checked no other, so
        # nothing here runs the one setup installed.
        proof.blocked(claims[0], "the host's config names a binary of its own")
    else:
        pin = catalog_pin(key)
        measured = host.sh(
            f"3e-measure-{key}",
            MEASURE.format(
                command=shlex.join(measured_command(host, key, pin)),
                subcommands=" ".join(shlex.quote(name) for name in CLI_SUBCOMMANDS),
                marker=VERSION_MARKER,
            ),
        )
        shown = measured_version(measured)
        if not shown:
            for name in claims:
                proof.blocked(name, "the CLI printed no version: it did not run")
            return
        proof.check(claims[0], *version_verdict(shown, pin.get("version", "")))

    code, created = create_run(
        proof,
        f"3e-real-create-{key}",
        "--repo",
        "scratch",
        "--agent",
        key,
        "--prompt",
        REAL_PROMPT,
        "--wait",
    )
    run_id = created.get("run_id")
    if not isinstance(run_id, str):
        for name in claims[1:]:
            proof.blocked(name, f"no run was stored: {created.get('error')!r}")
        return
    refs = snapshot_refs(host, f"3e-real-snapshot-{key}", run_id)
    changed = changed_files(host, f"3e-real-changed-{key}", run_id)
    proof.check(
        claims[1],
        code == 0
        and created.get("state") == "completed"
        and created.get("snapshot_status") == "verified"
        and REAL_FILE in refs["files"]
        and REAL_FILE in changed,
        f"rc={code} state={created.get('state')!r} "
        f"snapshot={created.get('snapshot_status')!r} "
        f"file={REAL_FILE in refs['files']} changed={REAL_FILE in changed}",
    )
    resume_code, resumed = run_cli(
        host,
        f"3e-real-resume-{key}",
        "resume",
        run_id,
        "--prompt",
        "Reply with the single word READY and change nothing.",
        "--wait",
    )
    after = snapshot_refs(host, f"3e-real-resumed-{key}", run_id)
    proof.check(
        claims[2],
        resume_code == 0
        and resumed.get("state") == "completed"
        and after["revision_sha"] != refs["revision_sha"],
        f"rc={resume_code} state={resumed.get('state')!r} "
        f"new_revision={after['revision_sha'] != refs['revision_sha']}",
    )

    capabilities = row.get("capabilities")
    steers = isinstance(capabilities, dict) and capabilities.get("steer") not in (
        None,
        "none",
    )
    code, started = create_run(
        proof,
        f"3e-real-turn-{key}",
        "--repo",
        "scratch",
        "--agent",
        key,
        "--prompt",
        "Count slowly from 1 to 50, one line each, and change no file.",
    )
    third = started.get("run_id")
    if isinstance(third, str):
        wait_new_turn(host, f"3e-real-taken-{key}", third, 0)
    if not isinstance(third, str):
        proof.blocked(claims[3], f"no run was stored: {started.get('error')!r}")
    elif steers:
        steer_code, answer = run_cli(
            host,
            f"3e-real-steer-{key}",
            "steer",
            third,
            "--prompt",
            "Stop counting and reply with the single word STEERED.",
        )
        settled = wait_settled(host, f"3e-real-steered-{key}", third)
        sent = steer_rows(host, f"3e-real-steers-{key}", third)
        state = str(settled.get("state"))
        if ended_first(steer_code, answer, sent, state):
            proof.blocked(claims[3], ENDED_FIRST)
        else:
            proof.check(claims[3], *steer_verdict(steer_code, sent, state))
    else:
        interrupt_code, answer = run_cli(
            host, f"3e-real-interrupt-{key}", "interrupt", third
        )
        settled = wait_settled(host, f"3e-real-interrupted-{key}", third)
        state = str(settled.get("state"))
        if ended_first(interrupt_code, answer, [], state):
            proof.blocked(claims[3], ENDED_FIRST)
        else:
            proof.check(
                claims[3],
                interrupt_code == 0 and state == "interrupted",
                f"interrupt_rc={interrupt_code} state={state!r}",
            )

    declared = (
        str(capabilities.get("usage")) if isinstance(capabilities, dict) else "none"
    )
    turns = turn_rows(host, f"3e-real-turns-{key}", run_id)
    ids = [usage_event_id(run_id, int(str(turn.get("seq")))) for turn in turns]
    expected = 0 if declared == "none" else len(ids)
    proof.check(
        claims[4],
        *usage_rows_verdict(
            delivered_usage(host, f"3e-real-usage-{key}", ids, expected),
            key,
            declared,
            ids,
        ),
    )


def check_slice3e(
    proof: Proof,
    accounts: dict[str, int],
    *,
    tokens: dict[str, str],
    unrelated: str | None,
    real_adapter: str | None,
    restart_allowed: bool,
) -> None:
    """Steps 2 and 5 to 10 of the Level 3 plan, with steps 3 and 4 for the one
    adapter the environment names. Every check that needs a live worker runs on
    the bundled fixture, so the whole mode needs no vendor key."""
    before = _preserved(proof.host, "3e-before")
    try:
        _slice3e_steps(
            proof,
            accounts,
            tokens=tokens,
            unrelated=unrelated,
            real_adapter=real_adapter,
            restart_allowed=restart_allowed,
        )
    finally:
        # Every create of this mode is under this one guard: a step that
        # raised still leaves no worker of the proof's running and no run
        # directory of its own on the host.
        try:
            _step(
                proof,
                "12: the mode's own runs are stopped and removed",
                lambda: finish_proof_runs(proof),
            )
        finally:
            # Step 10 reads the host after that cleanup, because the cleanup
            # is part of what the mode does to the host: run before it, the
            # comparison cannot see a unit, a package or a listener the
            # cleanup left behind. It runs however the cleanup ended, since a
            # cleanup that failed is when what it left matters most.
            _step(
                proof,
                "10: the host outside romper's runs",
                lambda: check_3e_preserved(proof, before),
            )


def _slice3e_steps(
    proof: Proof,
    accounts: dict[str, int],
    *,
    tokens: dict[str, str],
    unrelated: str | None,
    real_adapter: str | None,
    restart_allowed: bool,
) -> None:
    _step(proof, "2: the setup readback", lambda: check_3e_setup(proof, accounts))
    listed = _step(
        proof, "5: readiness discovery", lambda: check_3e_discovery(proof, tokens)
    )
    fixtures = fixture_agents(listed)
    _step(
        proof,
        "6: the scheduler under a burst",
        lambda: check_3e_concurrency(proof, fixtures, unrelated),
    )
    gui = _step(
        proof, "7: the private screen", lambda: check_3e_gui(proof, accounts, fixtures)
    )
    _step(
        proof,
        "8: the file a GUI turn leaves",
        lambda: check_3e_artifacts(proof, accounts, gui, tokens),
    )
    _step(
        proof,
        "9: a restart with live runs",
        lambda: check_3e_recovery(proof, fixtures, restart_allowed=restart_allowed),
    )
    if real_adapter:
        _step(
            proof,
            f"3 and 4: the real {real_adapter} adapter",
            lambda: check_3e_real_adapter(proof, real_adapter, listed),
        )
    else:
        proof.blocked(
            "3 and 4: one real adapter is measured and driven",
            f"{REAL_ADAPTER_ENV} names no adapter",
        )


def real_adapter_choice(value: str | None) -> tuple[str | None, str | None]:
    """Which adapter steps 3 and 4 drive, out of what `ROMPER_RUNS_REAL_ADAPTER`
    holds, and why a value cannot be used.

    Only a key the catalog pins is accepted, because step 3 holds the CLI it
    names to that pin. Anything else is a usage error, and its message carries
    no part of the value: the value becomes a check name, every check name is
    printed, and this variable comes from the caller's environment rather than
    from this proof. A variable that is unset or empty names no adapter, which
    blocks those two steps instead of refusing the run."""
    if value is None or not value.strip():
        return None, None
    if value not in CATALOG_IDS:
        return None, (
            f"{REAL_ADAPTER_ENV} holds a value that is not an adapter this "
            f"proof can measure: set it to one of "
            f"{', '.join(sorted(CATALOG_IDS))}, or unset it"
        )
    return value, None


def _step[T](proof: Proof, name: str, work: Callable[[], T]) -> T | None:
    """Run one step of this mode. A step the host could not answer at all
    fails, and the steps after it still run: a Level 3 verdict needs every
    step, so losing the rest to the first refusal would hide them."""
    try:
        return work()
    except HostError as error:
        proof.check(f"{name} ran to its end", False, str(error))
        return None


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
    parser.add_argument(
        "--slice3e",
        action="store_true",
        help="run 3E's scheduler, discovery, display and artifact checks",
    )
    parser.add_argument(
        RESTART_FLAG,
        action="store_true",
        dest="restart_allowed",
        help="let this proof restart and kill the run service, which settles "
        "every active run on the host, whoever created it. Pass it only after "
        "making sure that no other client creates runs on this host while "
        "this proof runs: the flag is your word for that, and this proof "
        "cannot exclude a client (#105). Without it every step that would "
        "interrupt the service reports BLOCKED",
    )
    parser.add_argument(
        "--token-file",
        help="root-only file on the host holding a run token with runs:read "
        "and the proof repositories, for the checks a bearer is needed for",
    )
    parser.add_argument(
        "--scope-poor-token-file",
        help="root-only file on the host holding a run token without runs:read",
    )
    parser.add_argument(
        "--other-repo-token-file",
        help="root-only file on the host holding a run token for another "
        "repository than the proof's",
    )
    parsed = parser.parse_args(argv)
    if parsed.local == bool(parsed.host):
        parser.error("name a host or pass --local, not both")
    chosen = [parsed.egress, parsed.service, parsed.slice3e]
    if sum(1 for one in chosen if one) > 1:
        parser.error("run one check at a time")
    if not any(chosen) and not parsed.unrelated_scope:
        parser.error("the exit gate needs --unrelated-scope")
    real_adapter, unusable = real_adapter_choice(os.environ.get(REAL_ADAPTER_ENV))
    if unusable is not None:
        parser.error(unusable)

    try:
        host = Host(None if parsed.local else parsed.host, parsed.out)
    except OSError as error:
        parser.error(str(error))
    proof = Proof(host)
    accounts = host.py("accounts", ACCOUNTS)
    assert isinstance(accounts, dict)
    try:
        if parsed.egress:
            check_worker_egress(proof)
        elif parsed.service:
            check_run_service(proof, accounts)
        elif parsed.slice3e:
            check_slice3e(
                proof,
                accounts,
                tokens={
                    name: path
                    for name, path in (
                        ("read", parsed.token_file),
                        ("scope-poor", parsed.scope_poor_token_file),
                        ("other-repo", parsed.other_repo_token_file),
                    )
                    if path
                },
                unrelated=parsed.unrelated_scope,
                real_adapter=real_adapter,
                restart_allowed=parsed.restart_allowed,
            )
        else:
            check_completed_run(proof, accounts)
            check_live_worker(proof, accounts)
            check_sandbox_probe(proof)
            check_restart_and_crash(
                proof,
                parsed.unrelated_scope,
                restart_allowed=parsed.restart_allowed,
            )
    except HostError as error:
        proof.check("the proof ran to its end", False, str(error))
    # Stdout carries one line per check, its verdict and its name, and this
    # one word at the end. Every count and every list of names a summary
    # could print is already in those lines, and the whole run's evidence,
    # details included, is under --out.
    failed = proof.failed()
    unproven = proof.unproven()
    if failed:
        print("verdict: FAIL")
        return 1
    if unproven:
        print("verdict: INCONCLUSIVE")
        return 2
    print("verdict: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

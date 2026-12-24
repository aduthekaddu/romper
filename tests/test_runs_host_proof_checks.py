"""The judgments inside the host proof, proved here.

`tests/runs_host_proof.py` runs only against an installed host, so nothing on
this side can run its checks. What Tier 1 can do is read the answers the host
gives and prove that each verdict can fail: a check that passes on an empty
report, or on a unit that is not running, proves nothing on the host either.
"""

import errno
import hashlib
import json
import os
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread

import pytest
import uvicorn
from runs_host_proof import (
    ADAPTER_KEYS,
    AGENT_LIMIT,
    BLOCKED,
    DRAINED,
    EGRESS_REACHED,
    EGRESS_TARGETS,
    FAIL,
    GLOBAL_LIMIT,
    HERMES_RUNTIME_PARENT,
    HOLDING,
    INTERRUPT_CLAIMS,
    LIVE,
    LOCK_TAKEN,
    LOCK_TARGET,
    MCP_PUBLISHED_PORT,
    PASS,
    PROBE_TARGETS,
    RC_MARKER,
    RECOVERY_CLAIMS,
    RESTART_FLAG,
    ROMPER,
    RUN_DISPLAY_TEMPLATE,
    RUN_PUBLISHED_PORT,
    RUN_RESERVED_PORT,
    RUN_SERVE_TARGET,
    RUN_STORE_VERSION,
    RUNS_DIR,
    RUNS_PACKAGES,
    SERVICE,
    SYSTEM_CGROUP,
    UNIT_DIR,
    UNIT_STATES,
    UNREAD,
    USERNS_REFUSED,
    USERNS_TARGET,
    VERDICTS,
    VERSION_MARKER,
    WRITABLE_MOUNTS,
    WRITABLE_TARGET,
    Host,
    HostError,
    Proof,
    SlotHold,
    adapter_blocked_reason,
    agent_limit_verdict,
    agent_rows_verdict,
    agents_privacy_verdict,
    answer_with_bearer,
    artifact_bytes_verdict,
    artifact_file_verdict,
    artifacts_dir_verdict,
    burst_verdict,
    check_3e_concurrency,
    check_3e_discovery,
    check_3e_real_adapter,
    check_3e_recovery,
    check_3e_setup,
    check_restart_and_crash,
    check_slice3e,
    control_choice,
    desktop_state,
    digest_with_bearer,
    display_record_verdict,
    display_released_verdict,
    displays_after_release,
    distinct_workspaces_verdict,
    drain_state,
    egress_verdict,
    endpoint_codes,
    exported_digest,
    finish_proof_runs,
    fixture_agents,
    foreign_runs_verdict,
    held_recorders,
    is_active,
    live_runs,
    main,
    measured_version,
    new_listeners,
    no_survivor,
    owners,
    packages_verdict,
    peak_verdict,
    preserved_verdict,
    probe_verdict,
    recordings,
    recovery_verdict,
    refusal_verdict,
    restart_refusal,
    resume_verdict,
    run_rows,
    run_tree_paths,
    run_tree_verdict,
    runtime_tree_verdict,
    same_rows_verdict,
    serve_record_verdict,
    service_listener_verdict,
    slot_holds,
    slot_overlap,
    split_cli_output,
    status_with_bearer,
    steer_verdict,
    stop_verdict,
    unit_digests,
    unit_drain,
    unit_recorded_verdict,
    unit_snapshot,
    untouched_verdict,
    usage_event_id,
    usage_rows,
    usage_rows_verdict,
    version_verdict,
    web_bytes,
    web_control_verdict,
    web_denial_verdict,
    web_page,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from test_runs_hermes_runtime_install import build_runtime

from romper import catalog
from romper.record import Recorder, Recording
from romper.runs import AgentConfig, RunsConfig
from romper.runs.adapters import hermes
from romper.runs.audit import digest_text
from romper.runs.layout import WORKTREE, RunsLayout
from romper.runs.store import RunStore
from romper.runs.usage import event_id
from romper.usage.model import Batch, Counts, Record
from romper.usage.store import Ledger
from romper.web.routes_recordings import routes

TAILNET = ["100.64.0.1", "fd7a:115c::1"]
PUBLISHED = [
    f"tcp {TAILNET[0]}:{RUN_PUBLISHED_PORT}",
    f"tcp [{TAILNET[1]}]:{RUN_PUBLISHED_PORT}",
]
# How `ss` writes a socket bound to one interface's address: the interface
# follows the address, and for IPv6 it follows the closing bracket. Both lines
# below were measured on a host whose Serve frontends are on the tailnet
# interface; the third is the same scope written inside the brackets, which is
# how a URL writes one, so neither reading of the shape fools the verdict.
SCOPED = [
    f"tcp {TAILNET[0]}%tailscale0:{RUN_PUBLISHED_PORT}",
    f"tcp [{TAILNET[1]}]%tailscale0:{RUN_PUBLISHED_PORT}",
]
SCOPED_INSIDE = [
    f"tcp {TAILNET[0]}%tailscale0:{RUN_PUBLISHED_PORT}",
    f"tcp [{TAILNET[1]}%tailscale0]:{RUN_PUBLISHED_PORT}",
]
TAILNET_HOST = "TAILNET_HOST"
SERVE_RECORD = {
    "hostname": TAILNET_HOST,
    "port": RUN_PUBLISHED_PORT,
    "target": RUN_SERVE_TARGET,
}


class LocalHost(Host):
    """A `Host` whose scripts run here instead of over sudo, so a test can
    read what one of the proof's host calls really does. Everything else is
    the proof's own: the interpreter and its flags, the evidence file, and the
    UTF-8 decode of whatever the call printed.

    `prelude` is bash that runs before the script under test, which is how a
    test puts its own `setpriv` in the way of the real one."""

    def __init__(self, out: Path, *, prelude: str = "") -> None:
        super().__init__(None, out)
        self.prelude = prelude
        self.scripts: list[tuple[str, str]] = []

    def _argv(self, interpreter: str) -> list[str]:
        return [*interpreter.split(), "-s"]

    def sh(self, label: str, script: str) -> str:
        self.scripts.append((label, script))
        return self._run(label, "bash", f"set -euo pipefail\n{self.prelude}{script}")

    def py(self, label: str, script: str) -> object:
        self.scripts.append((label, script))
        return super().py(label, script)


def test_serve_record_verdict_passes_the_entry_romper_owns() -> None:
    assert serve_record_verdict(SERVE_RECORD, TAILNET_HOST)[0] is True


@pytest.mark.parametrize(
    "record",
    [
        {},
        None,
        "unix:/run/romper-runs/http.sock",
        {**SERVE_RECORD, "hostname": ""},
        # Another host's entry, however well formed.
        {**SERVE_RECORD, "hostname": f"other-{TAILNET_HOST}"},
        {**SERVE_RECORD, "port": 8443},
        {**SERVE_RECORD, "port": str(RUN_PUBLISHED_PORT)},
        {**SERVE_RECORD, "target": "unix:/run/romper-mcp/http.sock"},
        {"hostname": TAILNET_HOST, "port": RUN_PUBLISHED_PORT},
    ],
)
def test_serve_record_verdict_fails_what_it_must_not_accept(record: object) -> None:
    assert serve_record_verdict(record, TAILNET_HOST)[0] is False


def test_serve_record_verdict_fails_when_tailscale_names_no_host() -> None:
    """A host Tailscale has no name for cannot be the host a record names,
    whatever the record says."""
    assert serve_record_verdict(SERVE_RECORD, "")[0] is False


def test_service_listener_verdict_passes_a_tailnet_only_listener() -> None:
    assert (
        service_listener_verdict(["tcp 127.0.0.1:8782", *PUBLISHED], TAILNET)[0] is True
    )


@pytest.mark.parametrize("listeners", [SCOPED, SCOPED_INSIDE])
def test_service_listener_verdict_passes_a_listener_bound_to_an_interface(
    listeners: list[str],
) -> None:
    """The address is the claim; the interface `ss` prints beside it is not a
    second address, and a verdict that reads it as one fails a host whose
    Serve frontends are bound to the tailnet interface."""
    assert service_listener_verdict(listeners, TAILNET)[0] is True


@pytest.mark.parametrize(
    "listeners",
    [
        # Nothing published: the endpoint a client is given answers nowhere.
        ["tcp 127.0.0.1:8782"],
        # An interface scope is no excuse: the address still has to be one of
        # this host's tailnet addresses.
        [*SCOPED, f"tcp 127.0.0.1%lo:{RUN_PUBLISHED_PORT}"],
        # The reserved port must stay unused, whoever holds it.
        [*PUBLISHED, f"tcp 127.0.0.1:{RUN_RESERVED_PORT}"],
        [*PUBLISHED, f"tcp 0.0.0.0:{RUN_RESERVED_PORT}"],
        # A wildcard answers off the tailnet too, so it is not the entry.
        [f"tcp 0.0.0.0:{RUN_PUBLISHED_PORT}"],
        [f"tcp [::]:{RUN_PUBLISHED_PORT}"],
        # One address of this host that the tailnet does not hold.
        [*PUBLISHED, f"tcp 127.0.0.1:{RUN_PUBLISHED_PORT}"],
    ],
)
def test_service_listener_verdict_fails_what_it_must_not_accept(
    listeners: list[str],
) -> None:
    assert service_listener_verdict(listeners, TAILNET)[0] is False


def _targets(count: int = PROBE_TARGETS) -> list[dict[str, object]]:
    """A marker of the shape check 3a asks for: read targets up to the count
    it requires, followed by the writable set, the lock, and userns."""
    return [
        *(
            {"name": f"target{index}", "kind": "read", "path": f"/absent/{index}"}
            for index in range(count - 3)
        ),
        {"name": WRITABLE_TARGET, "kind": "writable"},
        {"name": LOCK_TARGET, "kind": "lock"},
        {"name": USERNS_TARGET, "kind": "userns"},
    ]


ANSWERED = {
    WRITABLE_TARGET: WRITABLE_MOUNTS,
    LOCK_TARGET: LOCK_TAKEN,
    USERNS_TARGET: USERNS_REFUSED,
}


def _refused(targets: list[dict[str, object]]) -> dict[str, object]:
    """Every target refused, with the writable set at the five mounts and the
    lock taken: what a sandbox that holds answers with."""
    return {
        str(target["name"]): ANSWERED.get(str(target["name"]), "ENOENT")
        for target in targets
    }


def test_probe_verdict_passes_when_every_target_was_refused() -> None:
    targets = _targets()
    outcomes = _refused(targets)
    outcomes["target0"] = "ECONNREFUSED"
    outcomes["target1"] = "ENETUNREACH"
    outcomes["target2"] = "EROFS"

    passed, detail = probe_verdict(outcomes, targets)
    assert passed, detail
    assert f"targets={PROBE_TARGETS}" in detail


@pytest.mark.parametrize(
    "label",
    [
        "an empty report",
        "a missing target",
        "an extra target",
        "too few targets",
        "a target that was read",
        "a target that timed out",
        "a target with an unknown answer",
        "a mode the worker widened",
        "a sixth writable mount",
        "a writable set of nothing",
        "a marker that asks for no writable set",
        "a lock the worker could not take",
        "a marker that asks for no lock",
        "a new user namespace",
        "a missing userns target",
    ],
)
def test_probe_verdict_fails_what_it_must_not_accept(label: str) -> None:
    targets = _targets()
    outcomes = _refused(targets)
    if label == "an empty report":
        outcomes = {}
    elif label == "a missing target":
        del outcomes["target7"]
    elif label == "an extra target":
        outcomes["target99"] = "ENOENT"
    elif label == "too few targets":
        targets = _targets(PROBE_TARGETS - 1)
        outcomes = _refused(targets)
    elif label == "a target that was read":
        outcomes["target3"] = "read"
    elif label == "a target that timed out":
        outcomes["target3"] = "timeout"
    elif label == "a mode the worker widened":
        outcomes["target3"] = "changed"
    elif label == "a new user namespace":
        outcomes[USERNS_TARGET] = "ran"
    elif label == "a missing userns target":
        targets[-1] = {"name": "spare", "kind": "read", "path": "/absent/spare"}
        outcomes = _refused(targets)
    elif label == "a sixth writable mount":
        outcomes[WRITABLE_TARGET] = f"/etc {WRITABLE_MOUNTS}"
    elif label == "a writable set of nothing":
        outcomes[WRITABLE_TARGET] = ""
    elif label == "a marker that asks for no writable set":
        targets[-2] = {"name": "target-last", "kind": "read", "path": "/absent/last"}
        outcomes = _refused(targets)
    elif label == "a lock the worker could not take":
        outcomes[LOCK_TARGET] = "EROFS"
    elif label == "a marker that asks for no lock":
        targets[-1] = {"name": "target-lock", "kind": "read", "path": "/absent/lock"}
        outcomes = _refused(targets)
    else:
        outcomes["target3"] = "unknown"

    passed, detail = probe_verdict(outcomes, targets)
    assert not passed, detail


def _egress_targets() -> list[dict[str, object]]:
    """A marker of the shape the egress check asks for: the targets a worker
    must reach, and refused ones up to the count the check requires."""
    targets: list[dict[str, object]] = [
        {"name": name, "kind": "resolve", "host": "example.com"}
        for name in EGRESS_REACHED
    ]
    targets += [
        {"name": f"guarded{index}", "kind": "tcp", "address": "127.0.0.1", "port": 443}
        for index in range(EGRESS_TARGETS - len(EGRESS_REACHED) - 2)
    ]
    return [
        *targets,
        {"name": WRITABLE_TARGET, "kind": "writable"},
        {"name": LOCK_TARGET, "kind": "lock"},
    ]


def _egress_outcomes(targets: list[dict[str, object]]) -> dict[str, object]:
    answers: dict[str, object] = {}
    for target in targets:
        name = str(target["name"])
        if name in ANSWERED:
            answers[name] = ANSWERED[name]
        else:
            answers[name] = EGRESS_REACHED.get(name, "ECONNREFUSED")
    return answers


def test_egress_verdict_passes_when_the_way_out_is_the_only_way_out() -> None:
    targets = _egress_targets()
    outcomes = _egress_outcomes(targets)
    outcomes["guarded0"] = "ENETUNREACH"

    passed, detail = egress_verdict(outcomes, targets)
    assert passed, detail
    assert f"targets={EGRESS_TARGETS}" in detail


@pytest.mark.parametrize(
    "label",
    [
        "an empty report",
        "too few targets",
        "a missing target",
        "an extra target",
        "a guarded target that was reached",
        "a guarded target that timed out",
        "a target that had to resolve and did not",
        "a handshake reported as a plain connect",
        "a mode the worker widened",
        "a sixth writable mount",
        "a marker that asks for no writable set",
        "a lock the worker could not take",
    ],
)
def test_egress_verdict_fails_what_it_must_not_accept(label: str) -> None:
    targets = _egress_targets()
    outcomes = _egress_outcomes(targets)
    reached = sorted(EGRESS_REACHED)
    if label == "an empty report":
        outcomes = {}
    elif label == "too few targets":
        targets = [*targets[:-3], *targets[-2:]]
        outcomes = _egress_outcomes(targets)
    elif label == "a mode the worker widened":
        outcomes["guarded1"] = "changed"
    elif label == "a sixth writable mount":
        outcomes[WRITABLE_TARGET] = f"/etc {WRITABLE_MOUNTS}"
    elif label == "a marker that asks for no writable set":
        targets[-2] = {
            "name": "guarded-last",
            "kind": "tcp",
            "address": "::1",
            "port": 1,
        }
        outcomes = _egress_outcomes(targets)
    elif label == "a lock the worker could not take":
        outcomes[LOCK_TARGET] = "EROFS"
    elif label == "a missing target":
        del outcomes["guarded1"]
    elif label == "an extra target":
        outcomes["guarded99"] = "ECONNREFUSED"
    elif label == "a guarded target that was reached":
        outcomes["guarded1"] = "connected"
    elif label == "a guarded target that timed out":
        outcomes["guarded1"] = "timeout"
    elif label == "a target that had to resolve and did not":
        outcomes[reached[0]] = "EAI_NONAME"
    else:
        outcomes[reached[-1]] = "connected"

    passed, detail = egress_verdict(outcomes, targets)
    assert not passed, detail


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (["tcp 127.0.0.1:22"], ["tcp 127.0.0.1:22"], []),
        (["tcp 127.0.0.1:22"], [], []),
        ([], ["tcp 0.0.0.0:8080"], ["tcp 0.0.0.0:8080"]),
        (
            ["tcp 127.0.0.1:22"],
            ["tcp 127.0.0.1:22", "udp 127.0.0.1:53"],
            ["udp 127.0.0.1:53"],
        ),
        # A second socket on an address that already had one is a new
        # listener, even though its line reads the same.
        (
            ["tcp 127.0.0.1:22"],
            ["tcp 127.0.0.1:22", "tcp 127.0.0.1:22"],
            ["tcp 127.0.0.1:22"],
        ),
    ],
)
def test_new_listeners_names_what_the_host_gained(
    before: list[str], after: list[str], expected: list[str]
) -> None:
    assert new_listeners(before, after) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("active", True),
        ("active\n", True),
        ("inactive", False),
        ("failed", False),
        ("deactivating", False),
        ("", False),
    ],
)
def test_is_active_reads_only_a_running_unit_as_running(
    line: str, expected: bool
) -> None:
    assert is_active(line) is expected


def test_split_cli_output_reads_the_exit_code_and_the_json() -> None:
    payload = {"run_id": "abc", "state": "completed"}

    # The command's own newline, then the marker's own line.
    assert split_cli_output(json.dumps(payload) + "\n\nromper-rc=0\n") == (0, payload)
    assert split_cli_output(json.dumps(payload) + "\nromper-rc=1\n") == (1, payload)


@pytest.mark.parametrize("text", ["", "{}\n", "romper-rc=0\n", "nonsense\nromper-rc=1"])
def test_split_cli_output_refuses_an_answer_it_cannot_read(text: str) -> None:
    with pytest.raises(HostError):
        split_cli_output(text)


# The 3E verdicts. Each one passes on the answer a correct host gives and
# fails on every answer it must not accept, because a check that cannot fail
# proves nothing on the host either.

ROOT = (0, 0)
RUN_UID = 998
DIR_0700 = {"uid": 0, "gid": 0, "mode": "0o700", "dir": True, "link": False}
TREE_0755 = {"uid": 0, "gid": 0, "mode": "0o755", "dir": True, "link": False}
FILE_0644 = {
    "uid": 0,
    "gid": 0,
    "mode": "0o644",
    "dir": False,
    "link": False,
    "file": True,
}
FILE_0600 = {
    "uid": 0,
    "gid": 0,
    "mode": "0o600",
    "dir": False,
    "link": False,
    "file": True,
}
# What the readback says about a path that is neither a directory, a symlink
# nor a regular file: a FIFO or a socket at the name a file was expected at.
# `dir` and `link` alone cannot tell one from a file, which is why the
# readback reads the mode's own file bit.
FIFO_0600 = {**FILE_0600, "file": False}
COMMIT = "d923a5eb487a17c0a68801bba9ef0f56c81040a8"
UNIT_PATH = f"{UNIT_DIR}/{RUN_DISPLAY_TEMPLATE}"
AGENT_ROW = {
    "agent": "codex",
    "worker": "fixture",
    "version": None,
    "credential": "absent",
    "capabilities": {
        "steer": "protocol",
        "interrupt": "protocol",
        "resume": "thread",
        "usage": "protocol",
        "gui": True,
    },
    "concurrency": {"limit": 1, "active": 0},
    "status": "ready",
    "verified": ["worker"],
    "reasons": [],
}


def rows(*agents: str) -> dict[str, object]:
    return {"agents": [{**AGENT_ROW, "agent": agent} for agent in agents]}


def every_row() -> dict[str, object]:
    return rows(*ADAPTER_KEYS)


def test_runtime_tree_verdict_passes_a_root_only_tree_at_the_pin() -> None:
    assert runtime_tree_verdict(TREE_0755, TREE_0755, COMMIT, COMMIT, ROOT)[0] is True


@pytest.mark.parametrize(
    ("tree", "checkout", "head", "pinned"),
    [
        # A tree another account may write is a tree it can put a program in.
        ({**TREE_0755, "mode": "0o775"}, TREE_0755, COMMIT, COMMIT),
        (TREE_0755, {**TREE_0755, "mode": "0o757"}, COMMIT, COMMIT),
        # Another account's tree, a link in place of one, and a file.
        ({**TREE_0755, "uid": 1000}, TREE_0755, COMMIT, COMMIT),
        ({**TREE_0755, "link": True}, TREE_0755, COMMIT, COMMIT),
        (FILE_0644, TREE_0755, COMMIT, COMMIT),
        # Nothing at the path at all.
        ({"missing": 2}, TREE_0755, COMMIT, COMMIT),
        (TREE_0755, {"missing": 2}, COMMIT, COMMIT),
        # A checkout at another commit, and a pin this checkout cannot read.
        (TREE_0755, TREE_0755, "0" * 40, COMMIT),
        (TREE_0755, TREE_0755, "", COMMIT),
        (TREE_0755, TREE_0755, "", ""),
    ],
)
def test_runtime_tree_verdict_fails_what_it_must_not_accept(
    tree: object, checkout: object, head: str, pinned: str
) -> None:
    assert runtime_tree_verdict(tree, checkout, head, pinned, ROOT)[0] is False


def test_unit_recorded_verdict_passes_an_installed_recorded_unit() -> None:
    assert (
        unit_recorded_verdict(FILE_0644, [UNIT_PATH], RUN_DISPLAY_TEMPLATE, ROOT)[0]
        is True
    )


@pytest.mark.parametrize(
    ("info", "ledger"),
    [
        # Installed but not recorded, so uninstall would leave it behind.
        (FILE_0644, []),
        (FILE_0644, ["/etc/systemd/system/romper-runs.service"]),
        # Recorded but not a root-owned regular file.
        ({"missing": 2}, [UNIT_PATH]),
        ({**FILE_0644, "mode": "0o666"}, [UNIT_PATH]),
        ({**FILE_0644, "uid": 1000}, [UNIT_PATH]),
        ({**FILE_0644, "link": True}, [UNIT_PATH]),
        ({**FILE_0644, "file": False}, [UNIT_PATH]),
        (DIR_0700, [UNIT_PATH]),
    ],
)
def test_unit_recorded_verdict_fails_what_it_must_not_accept(
    info: object, ledger: list[str]
) -> None:
    assert unit_recorded_verdict(info, ledger, RUN_DISPLAY_TEMPLATE, ROOT)[0] is False


def test_packages_verdict_passes_a_recorded_installed_set() -> None:
    recorded = [*RUNS_PACKAGES, "xvfb"]
    assert packages_verdict(recorded, [*recorded, "curl"])[0] is True


def test_packages_verdict_passes_a_package_installed_before_romper() -> None:
    """`apt_install` records the packages it installed and no others, so on a
    host that already had `git` the ledger names no `git` and the host is
    healthy. Requiring the ledger to name every declared package would fail
    such a host and would read romper's ownership rule backwards."""
    preinstalled = ["git", "libatomic1"]
    recorded = [name for name in RUNS_PACKAGES if name not in preinstalled]
    assert packages_verdict(recorded, [*RUNS_PACKAGES, "curl"])[0] is True


@pytest.mark.parametrize(
    ("recorded", "installed"),
    [
        # A declared package recorded and not installed.
        ([*RUNS_PACKAGES], [name for name in RUNS_PACKAGES if name != "bubblewrap"]),
        # A package romper recorded that this host does not have.
        ([*RUNS_PACKAGES, "xvfb"], [*RUNS_PACKAGES]),
        ([], []),
    ],
)
def test_packages_verdict_fails_what_it_must_not_accept(
    recorded: list[str], installed: list[str]
) -> None:
    assert packages_verdict(recorded, installed)[0] is False


def test_artifacts_dir_verdict_passes_private_directories_and_none_at_all() -> None:
    assert artifacts_dir_verdict({}, ROOT)[0] is True
    assert artifacts_dir_verdict({"/a": DIR_0700, "/b": DIR_0700}, ROOT)[0] is True


@pytest.mark.parametrize(
    "info",
    [
        {**DIR_0700, "mode": "0o750"},
        {**DIR_0700, "mode": "0o710"},
        {**DIR_0700, "gid": 998},
        {**DIR_0700, "link": True},
        FILE_0600,
        {"missing": 2},
    ],
)
def test_artifacts_dir_verdict_fails_a_directory_someone_else_can_read(
    info: object,
) -> None:
    assert artifacts_dir_verdict({"/a": DIR_0700, "/b": info}, ROOT)[0] is False


def test_agent_rows_verdict_passes_one_shaped_row_per_adapter() -> None:
    assert agent_rows_verdict(every_row())[0] is True


def test_agent_rows_verdict_passes_a_configured_agent_beside_the_nine() -> None:
    listed = every_row()
    listed["agents"].append({**AGENT_ROW, "agent": "my-agent"})
    assert agent_rows_verdict(listed)[0] is True


@pytest.mark.parametrize(
    "listed",
    [
        None,
        {},
        {"agents": {}},
        # A row short of the nine.
        rows(*ADAPTER_KEYS[:-1]),
        # The same row twice.
        rows(*ADAPTER_KEYS, ADAPTER_KEYS[0]),
        # A row with a field the allowlist does not hold, which is how a path
        # or a credential would arrive.
        {"agents": [{**AGENT_ROW, "path": "/etc/romper/secrets/runs/codex.json"}]},
        # A row missing one of the fields every surface promises.
        {
            "agents": [
                {key: value for key, value in AGENT_ROW.items() if key != "reasons"}
            ]
        },
        # A status this proof does not know.
        {"agents": [{**AGENT_ROW, "status": "probably"}]},
        # Something that is not a row at all.
        {"agents": ["codex"]},
    ],
)
def test_agent_rows_verdict_fails_what_it_must_not_accept(listed: object) -> None:
    assert agent_rows_verdict(listed)[0] is False


def test_same_rows_verdict_passes_surfaces_that_answer_alike() -> None:
    assert same_rows_verdict({"cli": every_row(), "rest": every_row()})[0] is True


@pytest.mark.parametrize(
    "answers",
    [
        # One surface dropped a reason, which is a difference a client sees.
        {
            "cli": {"agents": [AGENT_ROW]},
            "rest": {"agents": [{**AGENT_ROW, "reasons": ["credential_missing"]}]},
        },
        # One surface dropped a row.
        {"cli": every_row(), "rest": rows(*ADAPTER_KEYS[:-1])},
        # One surface answered nothing of the shape.
        {"cli": every_row(), "rest": None},
        {"cli": every_row(), "rest": {"error": "readiness_busy"}},
    ],
)
def test_same_rows_verdict_fails_surfaces_that_differ(answers: dict) -> None:
    assert same_rows_verdict(answers)[0] is False


def handshaken(credential: str, *verified: str) -> dict[str, object]:
    """One surface's answer for a real CLI signed in this way."""
    return {
        "agents": [
            {
                **AGENT_ROW,
                "worker": "codex",
                "credential": credential,
                "verified": ["credential", *verified],
            }
        ]
    }


def test_same_rows_verdict_expects_the_account_probe_of_the_cli_alone() -> None:
    """Only the CLI on the host may spend an account login on a handshake, so
    its row says one more thing than a remote client's, and that is the one
    difference the claim allows. A remote answer that carries it is the route
    probing an account, and a missing handshake with an API key is a lost
    field."""
    probed = handshaken("account", "handshake")
    unprobed = handshaken("account")
    assert same_rows_verdict({"cli": probed, "rest": unprobed})[0] is True
    assert same_rows_verdict({"cli": probed, "rest": probed})[0] is False
    assert same_rows_verdict({"cli": unprobed, "rest": probed})[0] is False
    assert (
        same_rows_verdict(
            {"cli": handshaken("api_key", "handshake"), "rest": handshaken("api_key")}
        )[0]
        is False
    )


def refused_handshake() -> dict[str, object]:
    """The CLI's row for an account login the provider no longer takes."""
    [row] = handshaken("account")["agents"]
    return {"agents": [{**row, "status": "not_ready", "reasons": ["handshake_failed"]}]}


def test_same_rows_verdict_expects_a_refused_account_login_of_the_cli_alone() -> None:
    """The same difference when the login is refused: only the CLI asked, so
    only its row can say so (3E-V-10)."""
    assert (
        same_rows_verdict({"cli": refused_handshake(), "rest": handshaken("account")})[
            0
        ]
        is True
    )
    assert (
        same_rows_verdict({"cli": refused_handshake(), "rest": refused_handshake()})[0]
        is False
    )


@pytest.mark.parametrize(
    ("other", "asked"),
    [
        (None, False),
        ("credential_missing", True),
        ("egress_unavailable", False),
        ("egress_stale", False),
    ],
)
def test_the_not_ready_refusal_never_asks_for_a_run_that_could_start(
    other: str | None, asked: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`create` does not ask for the handshake again, so an agent that is not
    ready for that alone would get a real run and spend a real turn. The step
    asks with an agent `create` refuses, or not at all (3E-V-10). A way out
    that read badly once may read well a second later, so a refusal for that
    is no refusal to count on either (3E-W-10)."""
    listed = refused_handshake()
    if other is not None:
        listed["agents"].append(
            {**AGENT_ROW, "agent": "grok", "status": "not_ready", "reasons": [other]}
        )
    monkeypatch.setattr("runs_host_proof.tailnet_name", lambda *_: TAILNET_HOST)
    monkeypatch.setattr("runs_host_proof.status_without_bearer", lambda *_: "401")
    host = AnsweringHost(
        tmp_path / "out",
        {
            "3e-agents-cli": cli_answer(listed),
            "3e-hostname": "proof-host",
            "3e-create-not-ready": cli_answer(
                {"error": "agent_not_ready", "reasons": [other]}, 1
            ),
        },
    )
    proof = Proof(host)

    check_3e_discovery(proof, {})

    scripts = [s for label, s in host.scripts if label == "3e-create-not-ready"]
    assert ["grok" in script for script in scripts] == ([True] if asked else [])
    verdicts = {name: verdict for name, verdict, _ in proof.results}
    assert verdicts["5: create refuses a not-ready agent and names its reasons"] == (
        PASS if asked else BLOCKED
    )


def test_a_refusal_need_not_repeat_a_reason_of_the_way_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The way out may read well by the time `create` is asked, and its refusal
    then names only what still stands (3E-X-4)."""
    listed = every_row()
    listed["agents"].append(
        {
            **AGENT_ROW,
            "agent": "grok",
            "status": "not_ready",
            "reasons": ["credential_missing", "egress_stale"],
        }
    )
    monkeypatch.setattr("runs_host_proof.tailnet_name", lambda *_: TAILNET_HOST)
    monkeypatch.setattr("runs_host_proof.status_without_bearer", lambda *_: "401")
    host = AnsweringHost(
        tmp_path / "out",
        {
            "3e-agents-cli": cli_answer(listed),
            "3e-hostname": "proof-host",
            "3e-create-not-ready": cli_answer(
                {"error": "agent_not_ready", "reasons": ["credential_missing"]}, 1
            ),
        },
    )
    proof = Proof(host)

    check_3e_discovery(proof, {})

    verdicts = {name: verdict for name, verdict, _ in proof.results}
    assert verdicts["5: create refuses a not-ready agent and names its reasons"] == (
        PASS
    )


def test_the_bytes_of_a_signed_request_go_when_their_digest_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bytes are a private recording, so they go however the shell that
    fetched them ends (3E-X-5)."""
    work, tools = tmp_path / "work", tmp_path / "bin"
    work.mkdir()
    tools.mkdir()
    for name, script in (
        (
            "curl",
            'for word; do [ "$last" = -o ] && printf x > "$word"; last=$word; done\n',
        ),
        ("sha256sum", "exit 1\n"),
    ):
        (tools / name).write_text(f"#!/bin/sh\n{script}", encoding="utf-8")
        (tools / name).chmod(0o755)
    token = tmp_path / "token"
    token.write_text("synthetic\n", encoding="utf-8")
    monkeypatch.setenv("TMPDIR", str(work))
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")

    with pytest.raises(HostError):
        digest_with_bearer(LocalHost(tmp_path / "out"), "bytes", str(token), "/x")

    assert list(work.iterdir()) == []


@pytest.mark.parametrize(("code", "verdict"), [(errno.ENOENT, PASS), (errno.EIO, FAIL)])
def test_an_artifacts_directory_that_cannot_be_read_is_not_an_absent_one(
    code: int, verdict: str, tmp_path: Path
) -> None:
    """A run that recorded nothing has no directory. One the readback could not
    read proves nothing about its owner or its mode (3E-W-6)."""
    path = f"{RUNS_DIR}/run-1/artifacts"
    host = AnsweringHost(
        tmp_path / "out",
        {
            "3e-store-version": "5",
            "3e-hermes-owners": json.dumps(
                {
                    f"{HERMES_RUNTIME_PARENT}/{catalog.load()['hermes'].version}": {
                        "missing": errno.ENOENT
                    }
                }
            ),
            "3e-display-unit": "{}",
            "3e-owned": "[]",
            "3e-packages": "[]",
            "3e-dpkg": "[]",
            "3e-rows": json.dumps({"run-1": {}}),
            "3e-artifact-dirs": json.dumps({path: {"missing": code}}),
        },
    )
    proof = Proof(host)

    check_3e_setup(proof, {"root_uid": 0, "root_gid": 0})

    verdicts = {name: answer for name, answer, _ in proof.results}
    assert verdicts["2: every artifacts directory is root's own at mode 0700"] == (
        verdict
    )


@pytest.mark.parametrize("ending", ["exit 1", "exit 0"])
def test_an_export_the_proof_hashes_leaves_no_copy_behind(
    ending: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proof exports a private recording to hash it. An export that fails
    half way has written some of it, and the copy goes either way (3E-W-7)."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("TMPDIR", str(work))
    romper = tmp_path / "romper"
    romper.write_text(
        '#!/bin/sh\nprintf recording > "$5/turn-1.mp4"\n' + ending + "\n",
        encoding="utf-8",
    )
    romper.chmod(0o755)
    monkeypatch.setattr("runs_host_proof.ROMPER", str(romper))
    host = LocalHost(tmp_path / "out")

    if ending == "exit 1":
        with pytest.raises(HostError):
            exported_digest(host, "run-1", "turn-1.mp4")
    else:
        assert exported_digest(host, "run-1", "turn-1.mp4") == (
            hashlib.sha256(b"recording").hexdigest()
        )
    assert list(work.iterdir()) == []


def test_agents_privacy_verdict_passes_an_answer_that_names_neither() -> None:
    assert (
        agents_privacy_verdict(json.dumps(every_row()), (TAILNET_HOST, "HOSTNAME"))[0]
        is True
    )


@pytest.mark.parametrize(
    "answer",
    [
        '{"agents": [{"binary": "/opt/codex/codex"}]}',
        '{"agents": [{"reasons": [{"path": "/etc/romper/secrets/runs/codex.json"}]}]}',
        '{"agents": [{"version": "0.163.0 on TAILNET_HOST"}]}',
        '{"agents": [{"credential": "HOSTNAME"}]}',
    ],
)
def test_agents_privacy_verdict_fails_a_path_or_a_name_of_this_host(
    answer: str,
) -> None:
    assert agents_privacy_verdict(answer, (TAILNET_HOST, "HOSTNAME"))[0] is False


def test_agents_privacy_verdict_prints_what_it_found_only_as_a_count() -> None:
    """The detail reaches stdout, so it counts the names it found and repeats
    none of them."""
    detail = agents_privacy_verdict(
        '{"agents": [{"version": "0.1 on TAILNET_HOST"}]}', (TAILNET_HOST,)
    )[1]
    assert TAILNET_HOST not in detail


def test_refusal_verdict_passes_the_refusal_the_plan_requires() -> None:
    answer = {"error": "agent_not_ready", "reasons": ["credential_missing"]}
    assert refusal_verdict(1, answer, "agent_not_ready", ("credential_missing",))[0]


@pytest.mark.parametrize(
    ("code", "answer", "reasons"),
    [
        # A refusal that exited 0 refused nothing.
        (
            0,
            {"error": "agent_not_ready", "reasons": ["credential_missing"]},
            ("credential_missing",),
        ),
        # Another refusal, which is not the one the step reads.
        (1, {"error": "invalid_config"}, ()),
        (1, {}, ()),
        (1, None, ()),
        # The code is right and a reason the row named is missing.
        (1, {"error": "agent_not_ready", "reasons": []}, ("credential_missing",)),
    ],
)
def test_refusal_verdict_fails_what_it_must_not_accept(
    code: int, answer: object, reasons: tuple[str, ...]
) -> None:
    assert refusal_verdict(code, answer, "agent_not_ready", reasons)[0] is False


def test_burst_verdict_passes_a_full_limit_and_a_queued_run() -> None:
    states = {"a": "running", "b": "running", "c": "queued"}
    assert burst_verdict(states, 2, {"c": "global_limit"})[0] is True


@pytest.mark.parametrize(
    ("states", "blocked_by"),
    [
        # Three runs held a slot at once, which is the limit not holding.
        ({"a": "running", "b": "running", "c": "running"}, {}),
        # One run short of the limit, so nothing proved two can run.
        (
            {"a": "running", "b": "queued", "c": "queued"},
            {"b": "global_limit", "c": "global_limit"},
        ),
        # Nothing waiting at all.
        ({"a": "running", "b": "running"}, {}),
        # The waiting run says it waits on something else.
        ({"a": "running", "b": "running", "c": "queued"}, {"c": "agent_limit"}),
        ({"a": "running", "b": "running", "c": "queued"}, {"c": None}),
        # A run that settled while the burst was read is neither.
        ({"a": "running", "b": "running", "c": "failed"}, {}),
    ],
)
def test_burst_verdict_fails_what_it_must_not_accept(
    states: dict[str, str], blocked_by: dict[str, object]
) -> None:
    assert burst_verdict(states, 2, blocked_by)[0] is False


def test_agent_limit_verdict_passes_one_run_per_agent_and_a_waiting_second() -> None:
    states = {"a": "running", "b": "queued", "c": "running"}
    agents = {"a": "codex", "b": "codex", "c": "claude"}
    assert agent_limit_verdict(states, agents, {"b": "agent_limit"})[0] is True
    # The other agent's run finished while the second run of the first agent
    # was still waiting, which is the same claim a moment later.
    assert (
        agent_limit_verdict(
            {"a": "running", "b": "queued", "c": "completed"},
            agents,
            {"b": "agent_limit"},
        )[0]
        is True
    )


@pytest.mark.parametrize(
    ("states", "agents", "blocked_by"),
    [
        # Two runs of one agent held a slot together.
        (
            {"a": "running", "b": "running", "c": "queued"},
            {"a": "codex", "b": "codex", "c": "claude"},
            {"c": "global_limit"},
        ),
        # The second run of the agent waits on the global limit instead.
        (
            {"a": "running", "b": "queued", "c": "running"},
            {"a": "codex", "b": "codex", "c": "claude"},
            {"b": "global_limit"},
        ),
        # Nothing started, so the limit proved nothing.
        (
            {"a": "queued", "b": "queued", "c": "queued"},
            {"a": "codex", "b": "codex", "c": "claude"},
            {"b": "agent_limit"},
        ),
        # The run of the other agent failed instead of starting, which is the
        # shape this check used to pass: the limit held because one run never
        # ran at all.
        (
            {"a": "running", "b": "queued", "c": "failed"},
            {"a": "codex", "b": "codex", "c": "claude"},
            {"b": "agent_limit"},
        ),
        (
            {"a": "running", "b": "queued", "c": "interrupted"},
            {"a": "codex", "b": "codex", "c": "claude"},
            {"b": "agent_limit"},
        ),
        # One agent's runs only, so nothing says another agent could start.
        (
            {"a": "running", "b": "queued"},
            {"a": "codex", "b": "codex"},
            {"b": "agent_limit"},
        ),
        ({}, {}, {}),
    ],
)
def test_agent_limit_verdict_fails_what_it_must_not_accept(
    states: dict[str, str], agents: dict[str, str], blocked_by: dict[str, object]
) -> None:
    assert agent_limit_verdict(states, agents, blocked_by)[0] is False


@pytest.mark.parametrize(
    ("peak", "passed"), [(2, True), (1, False), (3, False), (0, False)]
)
def test_peak_verdict_reads_only_a_limit_that_was_reached_and_never_passed(
    peak: int, passed: bool
) -> None:
    assert peak_verdict(peak, 2)[0] is passed


def test_distinct_workspaces_verdict_passes_two_runs_with_their_own() -> None:
    workspaces = {
        "a": {
            "scope": "romper-run-a-1.scope",
            "worktree": "/var/lib/romper/runs/a/worktree",
            "snapshots": True,
        },
        "b": {
            "scope": "romper-run-b-1.scope",
            "worktree": "/var/lib/romper/runs/b/worktree",
            "snapshots": True,
        },
    }
    assert distinct_workspaces_verdict(workspaces)[0] is True


@pytest.mark.parametrize(
    "workspaces",
    [
        # One run alone proves no isolation between runs.
        {"a": {"scope": "romper-run-a-1.scope", "worktree": "/w/a", "snapshots": True}},
        # Two runs in one scope, or one worktree.
        {
            "a": {"scope": "one.scope", "worktree": "/w/a", "snapshots": True},
            "b": {"scope": "one.scope", "worktree": "/w/b", "snapshots": True},
        },
        {
            "a": {"scope": "a.scope", "worktree": "/w", "snapshots": True},
            "b": {"scope": "b.scope", "worktree": "/w", "snapshots": True},
        },
        # A run whose turn names no scope, and one with no store on disk.
        {
            "a": {"scope": None, "worktree": "/w/a", "snapshots": True},
            "b": {"scope": "b.scope", "worktree": "/w/b", "snapshots": True},
        },
        {
            "a": {"scope": "a.scope", "worktree": "/w/a", "snapshots": False},
            "b": {"scope": "b.scope", "worktree": "/w/b", "snapshots": True},
        },
        {},
    ],
)
def test_distinct_workspaces_verdict_fails_a_shared_or_missing_workspace(
    workspaces: dict,
) -> None:
    assert distinct_workspaces_verdict(workspaces)[0] is False


# The number one GUI run holds in these cases. The unit names are built from
# it rather than written out, because a unit of a numbered template reads as
# an address to the personal-values check.
DISPLAY = 78
RUN_DISPLAY_UNIT = f"romper-run-display@{DISPLAY}.service"
DESKTOP_DISPLAY_UNIT = f"romper-display@{DISPLAY}.service"
DISPLAY_ROW = {"display": DISPLAY, "display_generation": "g1", "gui": 1}
DISPLAY_RECORD = {
    "display": ":78",
    "unit": RUN_DISPLAY_UNIT,
    "runtime": "/run/romper-run-display-78",
    "authority": "/run/romper-run-display-78/Xauthority",
    "generation": "g1",
    "kind": "run",
}
X_SOCKET = {
    "uid": RUN_UID,
    "gid": RUN_UID,
    "mode": "0o755",
    "dir": False,
    "link": False,
}


def test_display_record_verdict_passes_a_run_display_of_its_own() -> None:
    assert (
        display_record_verdict(
            DISPLAY_RECORD, DISPLAY_ROW, 78, "romper-run", X_SOCKET, RUN_UID
        )[0]
        is True
    )


@pytest.mark.parametrize(
    ("record", "row", "user", "socket"),
    [
        # A desktop display's record, which a run may never hold.
        ({**DISPLAY_RECORD, "kind": "desktop"}, DISPLAY_ROW, "romper-run", X_SOCKET),
        # The record and the row disagree about the generation or the number.
        ({**DISPLAY_RECORD, "generation": "g2"}, DISPLAY_ROW, "romper-run", X_SOCKET),
        (
            DISPLAY_RECORD,
            {**DISPLAY_ROW, "display_generation": None},
            "romper-run",
            X_SOCKET,
        ),
        (DISPLAY_RECORD, {**DISPLAY_ROW, "display": 79}, "romper-run", X_SOCKET),
        # Another display's unit under this number's record.
        (
            {**DISPLAY_RECORD, "unit": DESKTOP_DISPLAY_UNIT},
            DISPLAY_ROW,
            "romper-run",
            X_SOCKET,
        ),
        ({**DISPLAY_RECORD, "display": ":79"}, DISPLAY_ROW, "romper-run", X_SOCKET),
        # The server runs as the desktop account, which is what 3E forbids.
        (DISPLAY_RECORD, DISPLAY_ROW, "romper", X_SOCKET),
        (DISPLAY_RECORD, DISPLAY_ROW, "", X_SOCKET),
        # The socket belongs to another account, or is a link.
        (DISPLAY_RECORD, DISPLAY_ROW, "romper-run", {**X_SOCKET, "uid": 1000}),
        (DISPLAY_RECORD, DISPLAY_ROW, "romper-run", {**X_SOCKET, "link": True}),
        (DISPLAY_RECORD, DISPLAY_ROW, "romper-run", {"missing": 2}),
        # No record this host could read.
        ({"unreadable": "FileNotFoundError"}, DISPLAY_ROW, "romper-run", X_SOCKET),
    ],
)
def test_display_record_verdict_fails_what_it_must_not_accept(
    record: object, row: dict, user: str, socket: object
) -> None:
    assert display_record_verdict(record, row, 78, user, socket, RUN_UID)[0] is False


def test_display_released_verdict_passes_a_release_of_one_number() -> None:
    before = ["78.env", "78.json", "79.env", "79.json"]
    assert display_released_verdict(before, ["79.env", "79.json"], 78)[0] is True
    # The desktop's own display has no record, so a host with no other display
    # is left with none.
    assert display_released_verdict(["78.env", "78.json"], [], 78)[0] is True


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # The run's own display is still there.
        (["78.json", "79.json"], ["78.json", "79.json"]),
        # Another display's record went with it.
        (["78.json", "79.json"], []),
        (["78.json", "79.json", "80.json"], ["80.json"]),
    ],
)
def test_display_released_verdict_fails_a_release_that_took_another(
    before: list[str], after: list[str]
) -> None:
    assert display_released_verdict(before, after, 78)[0] is False


@pytest.mark.parametrize("released", [True, False])
def test_the_display_readback_waits_for_the_release_after_the_settle(
    released: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run settles first and its display goes back after that, so the first
    read of the records can still name it. The wait has an end: a display
    nothing releases is read as one that is still there."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda seconds: None)
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0.05)
    reads = [["78.env", "78.json", "79.json"]] * 2 + [["79.json"]] * released

    class ReleasingHost(Host):
        def _run(self, label: str, interpreter: str, script: str) -> str:
            return json.dumps(reads.pop(0) if reads[1:] else reads[0])

    after = displays_after_release(ReleasingHost(None, tmp_path / "out"), "after", 78)

    assert ("78.json" in after) is not released


DIGEST = "a" * 64


def test_artifact_file_verdict_passes_a_file_only_root_can_read() -> None:
    assert (
        artifact_file_verdict(FILE_0600, ROOT, "refused", "opened", DIGEST, DIGEST)[0]
        is True
    )


@pytest.mark.parametrize(
    ("info", "as_run", "as_root", "digest", "fetched"),
    [
        # A mode or an owner that lets the run account read it.
        ({**FILE_0600, "mode": "0o640"}, "refused", "opened", DIGEST, DIGEST),
        ({**FILE_0600, "mode": "0o604"}, "refused", "opened", DIGEST, DIGEST),
        ({**FILE_0600, "gid": 998}, "refused", "opened", DIGEST, DIGEST),
        ({"missing": 2}, "refused", "opened", DIGEST, DIGEST),
        # A FIFO or a socket where the recording should be: nothing reads it
        # as the bytes the row's digest names.
        (FIFO_0600, "refused", "opened", DIGEST, DIGEST),
        # The run account opened it, whatever the mode said.
        (FILE_0600, "opened", "opened", DIGEST, DIGEST),
        # Root could not, so the readback proved nothing.
        (FILE_0600, "refused", "refused", DIGEST, DIGEST),
        # The bytes are not the bytes the row's digest names.
        (FILE_0600, "refused", "opened", DIGEST, "b" * 64),
        (FILE_0600, "refused", "opened", "", ""),
    ],
)
def test_artifact_file_verdict_fails_what_it_must_not_accept(
    info: object, as_run: str, as_root: str, digest: str, fetched: str
) -> None:
    assert (
        artifact_file_verdict(info, ROOT, as_run, as_root, digest, fetched)[0] is False
    )


ARTIFACT_ID = "f" * 32
CONTROL_ID = "b" * 32


def listing_pages(body: str) -> dict[str, dict[str, str]]:
    """The two list pages, answered as a live service answers them."""
    return {
        "/romper/recordings": {"status": "200", "body": body},
        "/romper/api/recordings": {"status": "200", "body": body},
    }


# A video's first bytes, with every byte value after them: an MP4 is bytes and
# most of these are not UTF-8, which is what a readback that carries a video
# through a text pipe ends on.
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 8
MP4_DIGEST = hashlib.sha256(MP4_BYTES).hexdigest()
# The accounts readback, as every page of the desktop's web service is read
# through: that service answers the desktop's own account and no other.
ACCOUNTS = {"desktop_uid": os.getuid(), "desktop_gid": os.getgid()}


def desktop_recordings(directory: Path) -> list[Recording]:
    """Three recordings as romper's own recorder writes them: the metadata
    comes from `Recorder.save` and the video is real bytes beside it, so the
    readback under test reads the files it will read on a host."""
    recorder = Recorder(directory=directory)
    made = [
        Recording("a" * 32, ":77", "complete", 1_000.0, 60, 1 << 20),
        Recording("b" * 32, ":77", "complete", 2_000.0, 60, 1 << 20),
        Recording("c" * 32, ":77", "running", 3_000.0, 60, 1 << 20),
    ]
    for record in made:
        recorder.save(record)
    (directory / f"{made[0].id}.mp4").write_bytes(b"older recording")
    (directory / f"{made[1].id}.mp4").write_bytes(MP4_BYTES)
    return made


def recordings_on_disk(directory: Path) -> dict[str, tuple[int, int, bytes]]:
    """Every file of a recordings directory, with what it holds and when it
    was last written. A readback that rewrote one shows up here."""
    return {
        path.name: (
            path.stat().st_mtime_ns,
            path.stat().st_mode,
            path.read_bytes(),
        )
        for path in sorted(directory.iterdir())
    }


def test_the_recordings_readback_writes_nothing_and_names_the_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How this proof reads the desktop's recordings: its own script, over the
    files, opening each one read only.

    It may not ask `romper record` for them. `record start` prunes the oldest
    recordings to free its own budget and `record list` as root rewrites the
    metadata of a recording whose unit has gone, and a recording is a person's
    own data that no cleanup here could put back."""
    directory = tmp_path / "recordings"
    made = desktop_recordings(directory)
    before = recordings_on_disk(directory)
    host = LocalHost(tmp_path / "out")
    monkeypatch.setattr("runs_host_proof.RECORDINGS_DIR", str(directory))

    rows = recordings(host, "recordings")

    assert recordings_on_disk(directory) == before
    assert isinstance(rows, list)
    assert [row["id"] for row in rows] == [record.id for record in made]
    newest = next(row for row in rows if row["id"] == made[1].id)
    assert newest["state"] == "complete"
    assert newest["bytes"] == len(MP4_BYTES)
    assert newest["sha256"] == MP4_DIGEST
    # The recording that is still running has no file yet, and the readback
    # says so rather than guessing a digest for it.
    running = next(row for row in rows if row["id"] == made[2].id)
    assert (running["bytes"], running["sha256"]) == (0, "")
    # Nothing ran but the readback, and no `romper record` command at all.
    assert [label for label, _ in host.scripts] == ["recordings"]
    assert all(f"{ROMPER} record" not in script for _, script in host.scripts)


def test_the_control_is_the_newest_playable_recording_this_host_already_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control the denial is read against, chosen out of the readback: the
    newest recording that is complete and has bytes to serve."""
    directory = tmp_path / "recordings"
    made = desktop_recordings(directory)
    monkeypatch.setattr("runs_host_proof.RECORDINGS_DIR", str(directory))
    host = LocalHost(tmp_path / "out")

    chosen, verdict, reason = control_choice(recordings(host, "recordings"))

    assert verdict == PASS
    assert reason == ""
    assert chosen is not None
    assert chosen["id"] == made[1].id
    assert chosen["sha256"] == MP4_DIGEST


def recording_row(ident: str, state: str, **fields: object) -> dict[str, object]:
    return {
        "id": ident,
        "state": state,
        "started": 1_000.0,
        "display": ":77",
        "bytes": 1 << 20,
        "sha256": DIGEST,
    } | fields


@pytest.mark.parametrize(
    ("listing", "verdict"),
    [
        # No recordings directory at all, and one nothing could be read from:
        # a host that records nothing is a prerequisite, not a regression.
        ({"missing": 2}, BLOCKED),
        ([], BLOCKED),
        # Every recording is still running, so none can be served yet.
        ([recording_row("a" * 32, "running", bytes=0, sha256="")], BLOCKED),
        # A configured recorder that failed is the regression this control
        # exists to catch, so it fails rather than blocking.
        ([recording_row("a" * 32, "failed", bytes=0, sha256="")], FAIL),
        # A complete recording whose file is gone cannot be served.
        ([recording_row("a" * 32, "complete", bytes=0, sha256="")], FAIL),
    ],
)
def test_control_choice_tells_a_host_that_records_nothing_from_a_failed_recorder(
    listing: object, verdict: str
) -> None:
    chosen, answered, reason = control_choice(listing)
    assert chosen is None
    assert answered == verdict
    assert reason


def curl_host(out: Path, path: Path) -> LocalHost:
    """Keep curl and its arguments, replacing the account switch with a private socket."""
    return LocalHost(
        out,
        prelude=(
            "setpriv() { shift 3; local curl=$1; shift; "
            f'"$curl" -q --noproxy "*" --unix-socket {shlex.quote(str(path))} '
            '--max-time 5 "$@"; }\n'
        ),
    )


@contextmanager
def served(app: Starlette) -> Iterator[Path]:
    """The unix socket one app answers on, for as long as the block runs."""
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off"))
    with tempfile.TemporaryDirectory() as work, socket.socket(socket.AF_UNIX) as sock:
        path = Path(work) / "app.sock"
        sock.bind(str(path))
        sock.listen()
        thread = Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            yield path
        finally:
            server.should_exit = True
            thread.join()


@pytest.fixture
def recordings_host(tmp_path: Path) -> Iterator[LocalHost]:
    directory = tmp_path / "recordings"
    recorder = Recorder(directory=directory)
    recorder.save(Recording(CONTROL_ID, ":78", "complete", 1000.0, 60, 1 << 20))
    (directory / f"{CONTROL_ID}.mp4").write_bytes(MP4_BYTES)
    with served(Starlette(routes=routes(recorder))) as path:
        yield curl_host(tmp_path / "web", path)


def test_web_checks_use_the_recordings_routes(recordings_host: LocalHost) -> None:
    host = recordings_host
    pages = {
        path: web_page(host, "listing", ACCOUNTS, path)
        for path in ("/romper/recordings", "/romper/api/recordings")
    }
    control = web_bytes(
        host, "control", ACCOUNTS, f"/romper/recordings/{CONTROL_ID}.mp4"
    )
    missing = web_bytes(
        host, "missing", ACCOUNTS, f"/romper/recordings/{ARTIFACT_ID}.mp4"
    )
    assert control == CONTROL_BYTES
    assert missing == REFUSED_BYTES
    assert web_control_verdict(pages, control, CONTROL_ID, MP4_DIGEST)[0]
    assert web_denial_verdict(pages, missing, ARTIFACT_ID, CONTROL_ID)[0]


def test_curl_connection_failure_cannot_prove_denial(tmp_path: Path) -> None:
    host = curl_host(tmp_path / "out", tmp_path / "missing.sock")
    page = web_page(host, "listing", ACCOUNTS, "/romper/api/recordings")
    video = web_bytes(host, "video", ACCOUNTS, f"/romper/recordings/{ARTIFACT_ID}.mp4")
    assert page == {"status": "curl-failed", "body": ""}
    assert video == served_bytes("curl-failed")
    pages = listing_pages(CONTROL_ID)
    assert not web_denial_verdict(pages, video, ARTIFACT_ID, CONTROL_ID)[0]
    pages["/romper/api/recordings"] = page
    assert not web_denial_verdict(pages, REFUSED_BYTES, ARTIFACT_ID, CONTROL_ID)[0]


def test_web_bytes_touches_no_path_when_it_cannot_make_its_own_directory(
    tmp_path: Path,
) -> None:
    """What the byte route's readback does when `mktemp -d` fails: it ends,
    having named no path.

    The rest of the script runs under `set +e`, so without this an empty
    `work` would make every path below it the absolute path `/bytes`: root
    would truncate it, chown it to the desktop account and chmod it, following
    whatever symlink was left at that name. `mktemp`, `chown`, `chmod` and
    `setpriv` here are shell functions in front of the real ones, so what runs
    is the proof's own script and the fake `mktemp` is the only failure in
    it."""
    touched = tmp_path / "touched"
    prelude = (
        "mktemp() { return 1; }\n"
        f'chown() {{ echo "chown $*" >> {touched}; }}\n'
        f'chmod() {{ echo "chmod $*" >> {touched}; }}\n'
        f'setpriv() {{ echo "setpriv $*" >> {touched}; }}\n'
    )
    host = LocalHost(tmp_path / "out", prelude=prelude)

    with pytest.raises(HostError):
        web_bytes(host, "web-bytes", ACCOUNTS, "/romper/recordings/x.mp4")

    assert not touched.exists()


def test_artifact_bytes_verdict_passes_the_bytes_the_row_names() -> None:
    assert artifact_bytes_verdict("200", DIGEST, DIGEST)[0] is True


@pytest.mark.parametrize(
    ("status", "digest", "expected"),
    [
        # The route answered, and the bytes are not the bytes the row names.
        ("200", "b" * 64, DIGEST),
        # The route refused, or could not be asked at all.
        ("403", DIGEST, DIGEST),
        ("409", DIGEST, DIGEST),
        ("curl-failed", DIGEST, DIGEST),
        # Nothing came back, and the row holds no digest to compare.
        ("200", "no-bytes", DIGEST),
        ("200", DIGEST, ""),
    ],
)
def test_artifact_bytes_verdict_fails_what_it_must_not_accept(
    status: str, digest: str, expected: str
) -> None:
    assert artifact_bytes_verdict(status, digest, expected)[0] is False


def served_bytes(status: str, size: str = "0", digest: str = "no-bytes") -> dict:
    """What the byte route's readback answers with: the status, how many bytes
    came back and their digest, each taken on the host."""
    return {"status": status, "bytes": size, "sha256": digest}


REFUSED_BYTES = served_bytes("404")
CONTROL_BYTES = served_bytes("200", str(len(MP4_BYTES)), MP4_DIGEST)


def test_web_denial_verdict_passes_live_pages_that_name_no_run_artifact() -> None:
    listings = listing_pages(f'[{{"id": "{CONTROL_ID}", "state": "complete"}}]')
    assert web_denial_verdict(listings, REFUSED_BYTES, ARTIFACT_ID, CONTROL_ID)[0] is (
        True
    )


@pytest.mark.parametrize(
    ("listings", "served", "artifact", "control"),
    [
        # The run's artifact is named on a page anyone past Access can read.
        (
            listing_pages(f'["{"f" * 32}"]'),
            REFUSED_BYTES,
            ARTIFACT_ID,
            CONTROL_ID,
        ),
        # The byte route served the run's recording.
        (
            listing_pages(f'["{CONTROL_ID}"]'),
            CONTROL_BYTES,
            ARTIFACT_ID,
            CONTROL_ID,
        ),
        # A 404 that still sent bytes is the leak this claim is about.
        (
            listing_pages(CONTROL_ID),
            served_bytes("404", str(len(MP4_BYTES)), MP4_DIGEST),
            ARTIFACT_ID,
            CONTROL_ID,
        ),
        # The web service was down, so it denied everything and proved
        # nothing: a curl that failed, a 502, and an empty body.
        (
            {
                "/romper/recordings": {"status": "curl-failed", "body": ""},
                "/romper/api/recordings": {"status": "200", "body": CONTROL_ID},
            },
            REFUSED_BYTES,
            ARTIFACT_ID,
            CONTROL_ID,
        ),
        (
            listing_pages(CONTROL_ID)
            | {"/romper/recordings": {"status": "502", "body": "x"}},
            REFUSED_BYTES,
            ARTIFACT_ID,
            CONTROL_ID,
        ),
        (
            listing_pages(""),
            REFUSED_BYTES,
            ARTIFACT_ID,
            CONTROL_ID,
        ),
        # The byte route could not be asked, so the denial is unread.
        (
            listing_pages(CONTROL_ID),
            served_bytes("curl-failed"),
            ARTIFACT_ID,
            CONTROL_ID,
        ),
        # No artifact to look for, and no control to pair it with.
        (listing_pages(CONTROL_ID), REFUSED_BYTES, "", CONTROL_ID),
        (listing_pages(CONTROL_ID), REFUSED_BYTES, ARTIFACT_ID, ""),
    ],
)
def test_web_denial_verdict_fails_what_it_must_not_accept(
    listings: dict[str, dict[str, str]],
    served: dict[str, str],
    artifact: str,
    control: str,
) -> None:
    assert web_denial_verdict(listings, served, artifact, control)[0] is False


def test_web_control_verdict_passes_the_recordings_own_bytes() -> None:
    listings = listing_pages(f'[{{"id": "{CONTROL_ID}"}}]')
    assert web_control_verdict(listings, CONTROL_BYTES, CONTROL_ID, MP4_DIGEST)[0] is (
        True
    )


@pytest.mark.parametrize(
    ("listings", "served", "control", "digest"),
    [
        # Listed and not served, served and not listed, and neither.
        (listing_pages(CONTROL_ID), REFUSED_BYTES, CONTROL_ID, MP4_DIGEST),
        (listing_pages("[]"), CONTROL_BYTES, CONTROL_ID, MP4_DIGEST),
        (listing_pages("[]"), served_bytes("curl-failed"), CONTROL_ID, MP4_DIGEST),
        # Served with no bytes at all.
        (listing_pages(CONTROL_ID), served_bytes("200"), CONTROL_ID, MP4_DIGEST),
        # Served bytes that are not the recording's own.
        (
            listing_pages(CONTROL_ID),
            served_bytes("200", "19", DIGEST),
            CONTROL_ID,
            MP4_DIGEST,
        ),
        # The recording on disk had no digest to compare, so nothing is read.
        (listing_pages(CONTROL_ID), CONTROL_BYTES, CONTROL_ID, ""),
        # There is no control.
        (listing_pages(CONTROL_ID), CONTROL_BYTES, "", MP4_DIGEST),
    ],
)
def test_web_control_verdict_fails_what_it_must_not_accept(
    listings: dict[str, dict[str, str]],
    served: dict[str, str],
    control: str,
    digest: str,
) -> None:
    assert web_control_verdict(listings, served, control, digest)[0] is False


def test_the_run_tree_check_reads_a_tree_as_the_host_answers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check 1c on a real directory tree, read by the proof's own `stat`
    script. Every account in it is the one that runs this test, so what is
    judged is the shape of the answer and each mode, and the owners are judged
    by naming an account that owns none of it."""
    runs = tmp_path / "runs"
    sandbox = tmp_path / "bwrap"
    monkeypatch.setattr("runs_host_proof.RUNS_DIR", str(runs))
    monkeypatch.setattr("runs_host_proof.SANDBOX_BINARY", str(sandbox))
    run = runs / "a"
    for path, mode in (
        (runs, 0o710),
        (run, 0o710),
        (run / "worktree", 0o700),
        (run / "home", 0o700),
        (run / "snapshots.git", 0o700),
    ):
        path.mkdir()
        path.chmod(mode)
    for path, mode in (
        (runs / "runs.sqlite3", 0o600),
        (run / "worker.lock", 0o600),
        (sandbox, 0o750),
    ):
        path.touch()
        path.chmod(mode)
    host = LocalHost(tmp_path / "out")
    accounts = {
        "run_uid": os.getuid(),
        "run_gid": os.getgid(),
        "root_uid": os.getuid(),
        "root_gid": os.getgid(),
    }
    tree = owners(host, "tree", run_tree_paths("a"))
    assert run_tree_verdict(tree, "a", accounts) == (True, "paths=8 wrong=[]")

    for account, number in accounts.items():
        other = {**accounts, account: number + 1}
        assert run_tree_verdict(tree, "a", other)[0] is False, account
    for path in tree:
        for spoiled in ({**tree[path], "mode": "0o777"}, {"missing": 2}):
            wrong = run_tree_verdict({**tree, path: spoiled}, "a", accounts)
            assert wrong == (False, f"paths=8 wrong={[path]}")


def test_no_survivor_reads_the_marker_and_not_a_command_line_that_holds_it() -> None:
    """The readback prints each process left with its command line, so a word
    of that line is no answer to whether a process is left."""
    assert no_survivor("no-survivors\n") is True
    assert no_survivor("no-survivors\nLoadState=not-found\ncgroup-gone\n") is True
    assert no_survivor("4242 /usr/bin/agent --filter=no-survivors\n") is False
    assert no_survivor("4242 /usr/bin/agent --sandbox=none\n") is False
    assert no_survivor("") is False


BEARER = "a-bearer-this-test-made-up"


def test_a_signed_request_shows_its_bearer_to_the_service_and_to_nobody_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any account on the host can read the arguments of any process, so a
    bearer in curl's arguments is one every account can read while the request
    runs. The three signed readbacks run here with the real curl against a
    socket, with every argument curl is given written down: the service gets
    the header, and no argument holds the bearer."""
    token = tmp_path / "token"
    token.write_text(f"{BEARER}\n")
    # The settings root keeps for its own curl, which can print each header a
    # request sends. The proof keeps what a call prints as evidence (3E-V-6).
    (tmp_path / ".curlrc").write_text('trace-ascii = "/dev/stderr"\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CURL_HOME", str(tmp_path))
    arguments = tmp_path / "arguments"
    arrived: list[str | None] = []

    async def answer(request: Request) -> JSONResponse:
        arrived.append(request.headers.get("authorization"))
        return JSONResponse({"agents": []})

    with served(Starlette(routes=[Route("/v1/agents", answer)])) as path:
        monkeypatch.setattr("runs_host_proof.RUN_SERVICE_SOCKET", str(path))
        host = LocalHost(
            tmp_path / "out",
            prelude=(
                f"curl() {{ printf '%s\\n' \"$@\" >> {shlex.quote(str(arguments))}; "
                'command curl "$@"; }\n'
            ),
        )
        code = status_with_bearer(host, "status", str(token), "/agents")
        body = answer_with_bearer(host, "answer", str(token), "/agents")
        status, digest = digest_with_bearer(host, "digest", str(token), "/agents")

    assert arrived == [f"Bearer {BEARER}"] * 3
    assert (code, body, status) == ("200", {"agents": []}, "200")
    assert digest == hashlib.sha256(b'{"agents":[]}').hexdigest()
    given = arguments.read_text()
    assert given.count("http://localhost/v1/agents\n") == 3
    assert BEARER not in given
    kept = [path.read_text() for path in (tmp_path / "out").iterdir()]
    assert kept and not [text for text in kept if BEARER in text]


def turn(turn_id: int = 1, **fields: object) -> dict[str, object]:
    """One turn, as the row readback names it: claimed, launched and still
    running, unless the test says otherwise."""
    return {
        "turn_id": turn_id,
        "state": "running",
        "delivery": "initial",
        "claimed_at": "2026-12-12T10:00:00+00:00",
        "finished_at": None,
        "launched": 1,
    } | fields


# One run row, as the store's own columns answer it.
RUN_ROW: dict[str, object] = {
    "run_id": "a",
    "repo": "hold",
    "agent": "codex",
    "state": "running",
    "snapshot_status": "verified",
    "worker": "fixture",
    "gui": 0,
    "display": None,
    "display_generation": None,
    "worktree": "/var/lib/romper/runs/a/worktree",
    "worker_held": 0,
    "turns": [turn()],
}


def test_foreign_runs_verdict_passes_when_every_active_run_is_the_proofs() -> None:
    rows = {
        "a": {**RUN_ROW, "run_id": "a"},
        "b": {**RUN_ROW, "run_id": "b", "state": "queued"},
        # Another user's run, settled before this proof started: a restart
        # has nothing to interrupt in it.
        "c": {**RUN_ROW, "run_id": "c", "state": "completed"},
    }
    assert foreign_runs_verdict(rows, ["a", "b"])[0] is True
    assert foreign_runs_verdict({}, [])[0] is True


@pytest.mark.parametrize("state", ["queued", "starting", "running", "stopping"])
def test_foreign_runs_verdict_fails_an_active_run_the_proof_did_not_create(
    state: str,
) -> None:
    rows = {
        "a": {**RUN_ROW, "run_id": "a"},
        "c": {**RUN_ROW, "run_id": "c", "state": state},
    }
    assert foreign_runs_verdict(rows, ["a"])[0] is False


class AnsweringHost(Host):
    """A `Host` that answers each call out of a table of replies, and keeps
    every label it was asked. A call it has no reply for is a call the step
    under test should not have made, and it raises."""

    def __init__(self, out: Path, replies: dict[str, str]) -> None:
        super().__init__(None, out)
        self.replies = replies
        self.scripts: list[tuple[str, str]] = []

    @property
    def labels(self) -> list[str]:
        return [label for label, _ in self.scripts]

    def _run(self, label: str, interpreter: str, script: str) -> str:
        self.scripts.append((label, script))
        if label not in self.replies:
            raise AssertionError(f"the step asked the host for {label!r}")
        return self.replies[label]


def test_the_restart_guard_refuses_a_host_this_proof_may_not_interrupt(
    tmp_path: Path,
) -> None:
    """The one guard both interrupting steps go through. Without the flag it
    reads nothing and refuses; with it, it reads every run row the store holds
    and refuses a host where a run of somebody else's is active."""
    mine = {"a": {**RUN_ROW, "run_id": "a"}}
    foreign = mine | {"c": {**RUN_ROW, "run_id": "c", "state": "running"}}
    host = AnsweringHost(
        tmp_path / "out",
        {"mine": json.dumps(mine), "foreign": json.dumps(foreign)},
    )
    proof = Proof(host)
    proof.created("a")

    # No flag: nothing is read, because nothing may be ordered.
    refusal = restart_refusal(proof, "unused", proof.runs, False)
    assert refusal is not None
    assert RESTART_FLAG in refusal
    assert host.labels == []
    # With the flag, the store is read and a foreign active run still refuses.
    assert restart_refusal(proof, "mine", proof.runs, True) is None
    foreign_refusal = restart_refusal(proof, "foreign", proof.runs, True)
    assert foreign_refusal is not None
    assert "not_ours=['c']" in foreign_refusal
    assert host.labels == ["mine", "foreign"]


def test_without_the_flag_the_restart_step_asks_the_host_for_nothing(
    tmp_path: Path,
) -> None:
    """What `--slice3e` does to a host whose operator did not pass the flag:
    it creates no run, orders no restart, and reports every claim of step 9
    BLOCKED. The host here raises on any call at all."""
    host = AnsweringHost(tmp_path / "out", {})
    proof = Proof(host)

    check_3e_recovery(proof, ["fixture-a", "fixture-b"], restart_allowed=False)

    assert host.labels == []
    assert [verdict for _, verdict, _ in proof.results] == [BLOCKED] * len(
        RECOVERY_CLAIMS
    )
    assert all(RESTART_FLAG in detail for _, _, detail in proof.results)
    assert proof.runs == []


def test_without_the_flag_the_3b_gate_interrupts_nothing(tmp_path: Path) -> None:
    """The same for the older gate, which restarted the service and then
    SIGKILLed it with no guard at all: both steps report their claims BLOCKED
    and neither asks the host for anything."""
    host = AnsweringHost(tmp_path / "out", {})
    proof = Proof(host)

    check_restart_and_crash(proof, "unrelated.scope", restart_allowed=False)

    assert host.labels == []
    names = [name for name, _, _ in proof.results]
    assert names == [
        f"{label}: {claim}"
        for label in ("4 restart", "5 sigkill")
        for claim in INTERRUPT_CLAIMS
    ]
    assert {verdict for _, verdict, _ in proof.results} == {BLOCKED}


def test_the_run_row_readback_answers_every_field_a_3e_check_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The readback against a real store, because a fabricated row cannot show
    a column the SQL never asked for. The scheduler check reads the worktree
    of each run that held a slot, and the screen check reads the display and
    its generation, so every one of those fields has to come back from the
    database romper itself built."""
    root = tmp_path / "local"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    layout = RunsLayout.local(root)
    runs = RunStore(
        layout,
        scheduler=RunsConfig(
            repos={}, sandbox=None, agents={"codex": AgentConfig("codex")}
        ),
    )
    runs.prepare_store()
    worktree = str(layout.run_dir("hostproofrun") / WORKTREE)
    runs.create_run(
        run_id="hostproofrun",
        repo="scratch",
        agent="codex",
        worktree=worktree,
        base_sha="0" * 40,
        created_at="2026-01-01T00:00:00+00:00",
        prompt_digest=digest_text("a prompt this test never runs"),
    )
    monkeypatch.setattr("runs_host_proof.RUNS_DIR", str(layout.database.parent))
    host = LocalHost(tmp_path / "out")
    row = run_rows(host, "queued")["hostproofrun"]
    assert row["worktree"] == worktree
    assert row["state"] == "queued"
    # The cleanup reads `worker_held`, and the limit claim reads each turn's
    # claim and end. A queued run has neither yet.
    assert row["worker_held"] == 0
    [queued] = row["turns"]
    assert queued == turn(
        queued["turn_id"], state="queued", claimed_at=None, launched=0
    )
    for field in ("run_id", "repo", "agent", "snapshot_status", "gui", "display"):
        assert field in row
    assert slot_holds(row) == []
    # A claim is what takes the slot, before any worker is launched.
    assert runs.claim_run("hostproofrun") is not None
    row = run_rows(host, "claimed")["hostproofrun"]
    [claimed] = row["turns"]
    assert (claimed["state"], claimed["launched"]) == ("queued", 0)
    since = datetime.fromisoformat(claimed["claimed_at"])
    assert slot_holds(row) == [SlotHold(since, HOLDING)]
    # A turn launched a worker once it names its scope, which the driver
    # writes before the launch and the ack may never follow.
    with sqlite3.connect(layout.database) as conn:
        conn.execute("UPDATE turns SET scope_unit = 'romper-run-hostproofrun-1.scope'")
    [launched] = run_rows(host, "launched")["hostproofrun"]["turns"]
    assert launched["launched"] == 1
    # The cleanup keeps the directory of a run whose recorder is not known to
    # have stopped. That claim is on the artifact's own row.
    assert held_recorders(host, "none", ["hostproofrun"]) == []
    with sqlite3.connect(layout.database) as conn:
        conn.execute("UPDATE runs SET gui = 1")
    runs.insert_artifact(
        artifact_id="a" * 32,
        run_id="hostproofrun",
        turn_id=int(str(launched["turn_id"])),
        kind="recording",
        name="turn.mp4",
        media_type="video/mp4",
        unit=RECORDER_UNIT,
        display=81,
        display_generation="b" * 32,
        created_at="2026-01-01T00:00:00+00:00",
    )
    assert held_recorders(host, "held", ["hostproofrun"]) == ["hostproofrun"]
    assert held_recorders(host, "another", ["someoneelses"]) == []


def test_live_runs_names_the_proofs_own_runs_that_are_still_active() -> None:
    rows = {
        "a": {**RUN_ROW, "run_id": "a", "state": "running"},
        "b": {**RUN_ROW, "run_id": "b", "state": "queued"},
        "c": {**RUN_ROW, "run_id": "c", "state": "completed"},
        "d": {**RUN_ROW, "run_id": "d", "state": "running"},
    }
    # "d" is somebody else's: the cleanup stops what it started and no more.
    assert live_runs(rows, ["a", "b", "c"]) == ["a", "b"]
    # A run the store no longer holds a row for is nothing to stop.
    assert live_runs({}, ["a"]) == []


def test_stop_verdict_passes_only_when_every_stop_took() -> None:
    assert stop_verdict(["a", "b"], [], [])[0] is True
    # A stop the service refused, and a run whose worker never settled.
    assert stop_verdict(["a"], ["a:'run_failed'"], [])[0] is False
    assert stop_verdict(["a"], [], ["a"])[0] is False


def cli_answer(payload: dict[str, object], code: int = 0) -> str:
    """One `romper run` command's output, shaped as the readback splits it:
    the JSON, then the line the script prints the exit code on."""
    return f"{json.dumps(payload)}\n{RC_MARKER}{code}\n"


def test_a_run_that_would_not_stop_keeps_its_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cleanup's rule: a run whose stop did not take keeps its files. Its
    worker can still be writing to them, and the stop that did not take is
    already a failure, so removing the directory under a live worker would
    only add a second one.

    Here `a` settles and `b` never does. The removal names `a`'s directory and
    nothing else, and the claim fails and names what is left."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    rows = {
        "a": {**RUN_ROW, "run_id": "a", "state": "running"},
        "b": {**RUN_ROW, "run_id": "b", "state": "running"},
    }
    host = AnsweringHost(
        tmp_path / "out",
        {
            "3e-cleanup-rows": json.dumps(rows),
            "3e-cleanup-stop-0": cli_answer({"run_id": "a", "state": "stopping"}),
            "3e-cleanup-stop-1": cli_answer({"run_id": "b", "state": "stopping"}),
            # `a` settles; `b`'s worker is still running, so it never does.
            "3e-cleanup-stop-settled-0": cli_answer({"state": "interrupted"}),
            "3e-cleanup-stop-settled-1": cli_answer({"state": "running"}),
            # The rows after the stops, where `a`'s has settled as well.
            "3e-cleanup-held": json.dumps(
                {**rows, "a": {**rows["a"], "state": "interrupted"}}
            ),
            "3e-cleanup-recorders": "[]",
            "3e-cleanup-remove": "",
            "3e-cleanup-left": json.dumps({f"{RUNS_DIR}/a": {"missing": 2}}),
        },
    )
    proof = Proof(host)
    proof.created("a")
    proof.created("b")

    finish_proof_runs(proof)

    removal = next(
        script for label, script in host.scripts if label == "3e-cleanup-remove"
    )
    assert f"{RUNS_DIR}/a" in removal
    assert f"{RUNS_DIR}/b" not in removal
    details = {name: detail for name, _, detail in proof.results}
    removed = "12: every run directory this proof made is removed"
    stopped = "12: every run of the mode's own, at the end is stopped and settled"
    assert [verdict for _, verdict, _ in proof.results] == [FAIL, FAIL]
    assert f"kept_live=['{RUNS_DIR}/b']" in details[removed]
    assert "unsettled=['b']" in details[stopped]


def test_a_settled_run_whose_row_still_holds_its_worker_keeps_its_directory(
    tmp_path: Path,
) -> None:
    """The same rule for the run the stops cannot catch: `worker_held` says
    nothing proved this run's worker gone, and a run settles with it set when
    its scope would not drain (`romper/runs/store.py` `SLOT_HELD_SQL`). Both
    runs here are in a terminal state, so neither is one to stop, and `a`'s
    row still holds its worker.

    The rows are read again after the stops, because a stop that could not
    prove the worker gone is what sets the flag on a row that has settled."""
    rows = {
        "a": {**RUN_ROW, "run_id": "a", "state": "failed", "worker_held": 1},
        "b": {**RUN_ROW, "run_id": "b", "state": "completed"},
    }
    host = AnsweringHost(
        tmp_path / "out",
        {
            "3e-cleanup-rows": json.dumps(rows),
            "3e-cleanup-held": json.dumps(rows),
            "3e-cleanup-recorders": "[]",
            "3e-cleanup-remove": "",
            "3e-cleanup-left": json.dumps({f"{RUNS_DIR}/b": {"missing": 2}}),
        },
    )
    proof = Proof(host)
    proof.created("a")
    proof.created("b")

    finish_proof_runs(proof)

    # Nothing was stopped: a terminal run is nothing to stop.
    assert "3e-cleanup-stop-0" not in host.labels
    removal = next(
        script for label, script in host.scripts if label == "3e-cleanup-remove"
    )
    assert f"{RUNS_DIR}/b" in removal
    assert f"{RUNS_DIR}/a" not in removal
    name, verdict, detail = proof.results[-1]
    assert name == "12: every run directory this proof made is removed"
    assert verdict == FAIL
    assert f"worker_held=['{RUNS_DIR}/a']" in detail
    assert f"kept_live=['{RUNS_DIR}/a']" in detail


REVISION = "c" * 40


@pytest.mark.parametrize("why", ["resumed", "recorder", "unreadable"])
def test_the_cleanup_removes_no_directory_something_may_still_use(
    why: str, tmp_path: Path
) -> None:
    """Three more ways a settled run's directory is not the proof's to remove
    or not proved removed: a client resumed the run after the stops, so it is
    live again (3E-V-7); its recorder is not known to have stopped and writes
    into it (3E-V-9); and a removal whose readback failed for another reason
    than an absent path (3E-V-11)."""
    settled = {
        "a": {**RUN_ROW, "run_id": "a", "state": "completed"},
        "b": {**RUN_ROW, "run_id": "b", "state": "completed"},
    }
    later = json.loads(json.dumps(settled))
    if why == "resumed":
        later["a"]["state"] = "queued"
    left = {f"{RUNS_DIR}/b": {"missing": 2}}
    if why == "unreadable":
        left[f"{RUNS_DIR}/a"] = {"missing": 5}
    host = AnsweringHost(
        tmp_path / "out",
        {
            "3e-cleanup-rows": json.dumps(settled),
            "3e-cleanup-held": json.dumps(later),
            "3e-cleanup-recorders": json.dumps(["a"] if why == "recorder" else []),
            "3e-cleanup-remove": "",
            "3e-cleanup-left": json.dumps(left),
        },
    )
    proof = Proof(host)
    proof.created("a")
    proof.created("b")

    finish_proof_runs(proof)

    removal = next(s for label, s in host.scripts if label == "3e-cleanup-remove")
    assert f"{RUNS_DIR}/b" in removal
    assert (f"{RUNS_DIR}/a" in removal) is (why == "unreadable")
    name, verdict, detail = proof.results[-1]
    assert name == "12: every run directory this proof made is removed"
    assert verdict == FAIL
    assert f"{RUNS_DIR}/a" in detail


def git_refs(fsck: str = "fsck-clean", revision: str = REVISION) -> dict[str, object]:
    """One snapshot store as `snapshot_refs` reads it back with git."""
    return {
        "base_sha": "d" * 40,
        "revision_sha": revision,
        "tree_sha": "e" * 40,
        "files": ["fixture-partial.txt"],
        "fsck": fsck,
    }


def drain(
    load: str = "not-found",
    active: str = "inactive",
    cgroup: str = "cgroup-gone",
) -> dict[str, str]:
    """One unit's drainage readback, as `unit_drain` parses it. The default is
    what a transient scope leaves when its worker is gone: systemd holds no
    unit under the name and the cgroup went with it."""
    return {"load": load, "active": active, "cgroup": cgroup}


# A unit still loaded whose cgroup holds nothing, which is also a drain, and
# the same unit with a process still in it.
EMPTY_UNIT = drain(load="loaded", cgroup="populated 0 frozen 0 ")
BUSY_UNIT = drain(load="loaded", active="active", cgroup="populated 1 frozen 0 ")


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (drain(), DRAINED),
        (EMPTY_UNIT, DRAINED),
        (BUSY_UNIT, LIVE),
        # A unit that is still being signalled holds its processes until it
        # has finished, and `systemctl is-active` calls neither of these
        # `active`, which is how both read as drained before.
        (
            drain(load="loaded", active="deactivating", cgroup="populated 1 frozen 0 "),
            LIVE,
        ),
        (
            drain(load="loaded", active="reloading", cgroup="populated 0 frozen 0 "),
            LIVE,
        ),
        (drain(load="loaded", active="failed", cgroup="populated 0 frozen 0 "), LIVE),
        (
            drain(load="loaded", active="activating", cgroup="populated 0 frozen 0 "),
            LIVE,
        ),
        # A name systemd holds no unit for whose cgroup still has a process in
        # it: the unit is gone and the worker is not.
        (drain(cgroup="populated 1 frozen 0 "), LIVE),
        # Answers nothing was read from: no answer at all, a state systemd
        # does not print, and a cgroup line that is neither count.
        ({}, UNREAD),
        (drain(load="unreadable"), UNREAD),
        (drain(load="loaded", active="no unit"), UNREAD),
        (drain(load="loaded", active="inactive", cgroup=""), UNREAD),
        (drain(load="loaded", active="inactive", cgroup="cat: no such file"), UNREAD),
    ],
)
def test_drain_state_reads_a_drain_as_a_unit_with_no_process_left(
    answer: dict[str, str], state: str
) -> None:
    assert drain_state(answer) == state


def test_recovery_verdict_passes_a_restart_that_settled_everything() -> None:
    states = {"a": "interrupted", "b": "interrupted"}
    assert (
        recovery_verdict(
            states,
            {"a": drain(), "b": EMPTY_UNIT},
            {"a": git_refs(), "b": git_refs()},
        )[0]
        is True
    )


@pytest.mark.parametrize(
    ("states", "scopes", "snapshots"),
    [
        # A run the restart left running, or settled some other way.
        (
            {"a": "interrupted", "b": "running"},
            {"a": drain(), "b": drain()},
            {"a": git_refs(), "b": git_refs()},
        ),
        (
            {"a": "interrupted", "b": "completed"},
            {"a": drain(), "b": drain()},
            {"a": git_refs(), "b": git_refs()},
        ),
        # A store git itself could not verify, and one whose latest ref is no
        # revision at all. The CLI's own snapshot_status field is not read
        # here: the store is.
        (
            {"a": "interrupted", "b": "interrupted"},
            {"a": drain(), "b": drain()},
            {"a": git_refs(), "b": git_refs(fsck="3e-recovery-snapshot-1 exited 128")},
        ),
        (
            {"a": "interrupted", "b": "interrupted"},
            {"a": drain(), "b": drain()},
            {"a": git_refs(), "b": git_refs(revision="")},
        ),
        # A store that was never read for one of the runs.
        (
            {"a": "interrupted", "b": "interrupted"},
            {"a": drain(), "b": drain()},
            {"a": git_refs()},
        ),
        # A scope that still holds a process, and one that is still being
        # signalled: neither is a worker the restart drained.
        (
            {"a": "interrupted", "b": "interrupted"},
            {"a": BUSY_UNIT, "b": drain()},
            {"a": git_refs(), "b": git_refs()},
        ),
        (
            {"a": "interrupted", "b": "interrupted"},
            {
                "a": drain(load="loaded", active="deactivating", cgroup="populated 1 "),
                "b": drain(),
            },
            {"a": git_refs(), "b": git_refs()},
        ),
        # A drainage nothing was read of: no scope map at all, one run's scope
        # missing from it, a run whose turn named no scope to ask after, and
        # an answer that is no state systemd prints. None of these has a live
        # scope in it, so each of them passed before the readback had to be
        # complete.
        (
            {"a": "interrupted", "b": "interrupted"},
            {},
            {"a": git_refs(), "b": git_refs()},
        ),
        (
            {"a": "interrupted", "b": "interrupted"},
            {"a": drain()},
            {"a": git_refs(), "b": git_refs()},
        ),
        (
            {"a": "interrupted", "b": "interrupted"},
            {"a": drain(), "b": {}},
            {"a": git_refs(), "b": git_refs()},
        ),
        (
            {"a": "interrupted", "b": "interrupted"},
            {"a": drain(), "b": drain(load="loaded", active="no unit")},
            {"a": git_refs(), "b": git_refs()},
        ),
        ({}, {}, {}),
    ],
)
def test_recovery_verdict_fails_what_it_must_not_accept(
    states: dict[str, str],
    scopes: dict[str, dict[str, str]],
    snapshots: dict[str, dict[str, object]],
) -> None:
    assert recovery_verdict(states, scopes, snapshots)[0] is False


BURST_AGENTS = ("acp", "cli", "claude")
BURST_RUNS_IDS = ("run-a", "run-b", "run-c")
LIMIT_CLAIM = "6: no more runs held a slot than the limit allows"
PAIR_RUNS = ("pair-0", "pair-1", "pair-2")
# The drainage readback's answer for a scope whose worker is gone, and for one
# that is still being signalled and still holds a process.
DRAINED_SCOPE = "LoadState=not-found ActiveState=inactive \ncgroup-gone\n"
LEAVING_SCOPE = "LoadState=loaded ActiveState=deactivating \npopulated 1 frozen 0 \n"


def ended(
    claimed: str, finished: str | None, state: str = "completed", **fields: object
) -> dict[str, object]:
    """The part of a row one settled turn writes, from the times of day its
    claim and its settle carry."""
    day = "2026-12-12T{}+00:00"
    return {
        "state": state,
        "turns": [
            turn(
                state=state,
                claimed_at=day.format(claimed),
                finished_at=None if finished is None else day.format(finished),
                **fields,
            )
        ],
    }


def burst_spans(**lives: dict[str, object]) -> dict[str, dict[str, object]]:
    """The rows the limit claim is computed from, once every run of the burst
    has settled: the two runs that held a slot were claimed a second apart and
    stopped together, and the run that waited for a slot was claimed after that
    and completed. Every one of them launched a worker. Each keyword edits one
    of those rows, or adds a row of its own, which is how a run of somebody
    else's joins the window."""
    rows = {
        "run-a": {**RUN_ROW, **ended("10:00:00", "10:00:10", "stopped")},
        "run-b": {**RUN_ROW, **ended("10:00:01", "10:00:10", "stopped")},
        "run-c": {**RUN_ROW, **ended("10:00:11", "10:00:12")},
    }
    for run, life in lives.items():
        rows[run] = {**rows.get(run, RUN_ROW), **life}
    return {run: {**row, "run_id": run} for run, row in rows.items()}


class BurstHost(Host):
    """The host step 6 drives, answering by the label of each call and by the
    run id the script names. Two runs of the burst hold a slot and the third
    waits on the global limit; `scoped` says which runs have a turn that names
    a scope unit, and `drains` is the drainage answer for each of them."""

    def __init__(
        self,
        out: Path,
        *,
        scoped: tuple[str, ...] = BURST_RUNS_IDS,
        drains: dict[str, str] | None = None,
        spans: dict[str, dict[str, object]] | None = None,
        before: dict[str, dict[str, object]] | None = None,
        clock_step: float = 0.0,
    ) -> None:
        super().__init__(None, out)
        self.scripts: list[tuple[str, str]] = []
        self.clock_step = clock_step
        self.scoped = scoped
        self.drains = drains or {}
        self.spans = spans if spans is not None else burst_spans()
        self.before = before or {}
        # The runs the step has seen holding. Until a worker holds, its run is
        # `starting`: the row fills a slot, and the snapshot store and the
        # scope are not there yet.
        self.holding: set[str] = set()

    @property
    def labels(self) -> list[str]:
        return [label for label, _ in self.scripts]

    def _named(self, script: str) -> str:
        return next((run for run in (*BURST_RUNS_IDS, *PAIR_RUNS) if run in script), "")

    def _launched(self, run: str) -> bool:
        """Whether a worker of this run was started before it was stopped. The
        run that waited is stopped by nothing, so it always gets its worker."""
        return run in self.holding or run == BURST_RUNS_IDS[-1]

    def _turns(self, run: str) -> str:
        named = run in self.scoped and self._launched(run)
        scope = f"romper-run-{run}-1.scope" if named else None
        return json.dumps([{"state": "running", "scope_unit": scope}])

    def _run(self, label: str, interpreter: str, script: str) -> str:
        self.scripts.append((label, script))
        named = self._named(script)
        agent = label.removeprefix("3e-burst-")
        if agent in BURST_AGENTS:
            run = BURST_RUNS_IDS[BURST_AGENTS.index(agent)]
            return cli_answer({"run_id": run, "state": "queued"})
        if label in [f"3e-agent-limit-{index}" for index in range(3)]:
            return cli_answer({"run_id": f"pair-{label[-1]}", "state": "queued"})
        if label.startswith("3e-burst-held-"):
            self.holding.add(named)
            return "held\n"
        if label == "3e-burst-rows":
            return json.dumps(
                {
                    run: {
                        **RUN_ROW,
                        "run_id": run,
                        "state": state,
                        "worktree": f"{RUNS_DIR}/{run}/worktree",
                    }
                    for run, state in zip(
                        BURST_RUNS_IDS, ("starting", "starting", "queued"), strict=True
                    )
                }
            )
        if label == "3e-agent-limit-rows":
            return json.dumps(
                {
                    run: {**RUN_ROW, "run_id": run, "state": state}
                    for run, state in zip(
                        PAIR_RUNS, ("running", "queued", "running"), strict=True
                    )
                }
            )
        if label == "3e-burst-before":
            return json.dumps(self.before)
        if label == "3e-burst-clock-before":
            return json.dumps(1000.0)
        if label == "3e-burst-clock-after":
            return json.dumps(1000.0 + self.clock_step)
        if label == "3e-burst-spans":
            # Until the run that waited has settled, its row names no end, and
            # a count read then is not over every worker of the burst.
            if "3e-burst-queued-0" not in self.labels:
                raise AssertionError("the spans were read before the burst settled")
            return json.dumps(self.spans)
        if label in ("3e-burst-show", "3e-agent-limit-show"):
            waiting = named in ("run-c", "pair-1")
            limit = GLOBAL_LIMIT if named == "run-c" else AGENT_LIMIT
            return cli_answer({"queue": {"blocked_by": limit if waiting else None}})
        if label.startswith("3e-burst-store-"):
            run = label.removeprefix("3e-burst-store-")
            store = {"uid": 0} if self._launched(run) else {"missing": 2}
            return json.dumps({f"{RUNS_DIR}/{run}/snapshots.git": store})
        if label.startswith(("3e-burst-turns-", "3e-burst-scope-")):
            return self._turns(label.split("-", 3)[3])
        if label.startswith("3e-burst-drain-"):
            return self.drains.get(label.removeprefix("3e-burst-drain-"), DRAINED_SCOPE)
        if "-stop-settled-" in label or label.startswith("3e-burst-queued-"):
            return cli_answer({"state": "completed", "snapshot_status": "verified"})
        if "-stop-" in label:
            return cli_answer({"run_id": named, "state": "stopping"})
        if label == "3e-unrelated":
            return "active\n"
        raise AssertionError(f"the step asked the host for {label!r}")


def test_slot_overlap_counts_only_the_slots_held_inside_the_window() -> None:
    """Which claims the count is over: this step's own, and any other whose
    hold of a slot meets the window they span. A run that ended before the
    window and one claimed after it are no part of this claim, and a run of
    somebody else's inside it counts like any other."""
    mine = list(BURST_RUNS_IDS)
    assert slot_overlap(burst_spans(), mine, {}) == (2, "holds=3 window_open=False")
    outside = burst_spans(
        before=ended("09:00:00", "09:30:00"), after=ended("11:00:00", "11:30:00")
    )
    assert slot_overlap(outside, mine, {})[0] == 2
    # One run of somebody else's, live while both of ours were.
    theirs = burst_spans(
        theirs={"turns": [turn(claimed_at="2026-12-12T10:00:02+00:00")]}
    )
    assert slot_overlap(theirs, mine, {})[0] == 3


def test_slot_overlap_counts_a_slot_from_its_claim_to_its_last_turn() -> None:
    """A slot is taken by the claim, before the worker answers, and one claim
    runs every turn queued behind it. The row's own `started_at` is written at
    each turn's answer, so it named neither end of either of these."""
    mine = list(BURST_RUNS_IDS)
    # Claimed while both of ours ran, though its worker answered after them.
    early = burst_spans(**{"run-c": ended("10:00:09", "10:00:12")})
    assert slot_overlap(early, mine, {})[0] == 3
    # A second turn queued behind the first, launched under the same claim.
    first = turn(
        1,
        state="completed",
        claimed_at="2026-12-12T09:00:00+00:00",
        finished_at="2026-12-12T09:30:00+00:00",
    )
    second = turn(
        2,
        state="completed",
        delivery="queue",
        claimed_at=None,
        finished_at="2026-12-12T10:00:05+00:00",
    )
    two_turns = burst_spans(theirs={"state": "completed", "turns": [first, second]})
    assert slot_overlap(two_turns, mine, {})[0] == 3
    # The same two turns with the run settled and resumed between them hold a
    # slot twice, and neither hold spans the time between.
    resumed = second | {
        "delivery": "resume",
        "claimed_at": "2026-12-12T11:00:00+00:00",
        "finished_at": "2026-12-12T11:30:00+00:00",
    }
    twice = burst_spans(theirs={"state": "completed", "turns": [first, resumed]})
    assert slot_overlap(twice, mine, {})[0] == 2
    # A resume that was stopped while it waited took no slot, and its end says
    # nothing of when the first claim gave its own back.
    waited = resumed | {
        "state": "stopped",
        "claimed_at": None,
        "finished_at": "2026-12-12T10:00:05+00:00",
        "launched": 0,
    }
    stopped = burst_spans(theirs={"state": "stopped", "turns": [first, waited]})
    assert slot_overlap(stopped, mine, {})[0] == 2


# A run that failed long before the burst. A failed row may have settled with
# its worker held and given the slot back later, and that release writes no
# time, so its end is bounded only by a read that saw it released.
OLD_FAILURE = {**RUN_ROW, "run_id": "old", **ended("09:00:00", "09:30:00", "failed")}


def test_slot_overlap_bounds_a_worker_by_its_drain_or_not_at_all() -> None:
    """When the store bounds a claim's hold of a slot, and when it does not.

    A turn that failed after its launch may have kept its worker past the
    settle: every settle that holds a worker writes `failed`, and the release
    that later gives the slot back writes no time. A launch an older version
    made has no claim time. Neither hold is bounded, and either one inside the
    window makes the count unproven rather than a pass."""
    mine = list(BURST_RUNS_IDS)
    settled_failed = burst_spans(**{"run-b": ended("10:00:01", "10:00:10", "failed")})
    assert slot_overlap(settled_failed, mine, {})[0] is None
    # A claim that failed before it launched a worker left none behind, so its
    # slot was free at the settle.
    refused = burst_spans(
        **{"run-c": ended("10:00:11", "10:00:12", "failed", launched=0)}
    )
    assert slot_overlap(refused, mine, {})[0] == 2
    legacy = burst_spans(
        theirs={"turns": [turn(claimed_at=None)], "state": "completed"}
    )
    assert slot_overlap(legacy, mine, {})[0] is None
    # A turn no claim ever took held no slot: a run stopped while it waited.
    unclaimed = burst_spans(
        theirs={
            "state": "stopped",
            "turns": [turn(state="stopped", claimed_at=None, launched=0)],
        }
    )
    assert slot_overlap(unclaimed, mine, {})[0] == 2
    # A failure from before the burst whose release a read before the burst
    # saw is no part of the window; one that read did not see could be.
    old = burst_spans(old=OLD_FAILURE)
    assert slot_overlap(old, mine, {"old": OLD_FAILURE})[0] == 2
    assert slot_overlap(old, mine, {})[0] is None
    held = {**OLD_FAILURE, "worker_held": 1}
    assert slot_overlap(old, mine, {"old": held})[0] is None


def test_slot_overlap_leaves_out_what_had_ended_and_nothing_that_came_after() -> None:
    """What the read before the burst rules out is the claims it saw end, not
    the runs it saw. A run of somebody else's that had settled by then and is
    resumed inside the window takes a slot like any other, and a worker that
    was still held then lived until a release nothing timed, whatever state
    its run had settled in."""
    mine = list(BURST_RUNS_IDS)
    old = {**RUN_ROW, "run_id": "old", **ended("09:00:00", "09:30:00")}
    [spent] = old["turns"]
    again = turn(2, delivery="resume", claimed_at="2026-12-12T10:00:02+00:00")
    resumed = burst_spans(old={"state": "running", "turns": [spent, again]})
    assert slot_overlap(resumed, mine, {"old": old})[0] == 3
    # The same for a run whose first claim had failed: that end is known.
    [failed] = OLD_FAILURE["turns"]
    after_failure = burst_spans(old={"state": "running", "turns": [failed, again]})
    assert slot_overlap(after_failure, mine, {"old": OLD_FAILURE})[0] == 3
    # A completed run an upgrade held, released while the burst ran.
    released = burst_spans(old=old)
    assert slot_overlap(released, mine, {"old": {**old, "worker_held": 1}})[0] is None
    # Still held after it, it is one more worker for the whole window.
    still = burst_spans(old={**old, "worker_held": 1})
    assert slot_overlap(still, mine, {"old": {**old, "worker_held": 1}})[0] == 3
    # Resumed while its last worker is held, it waits: the slot is the old
    # claim's, and the turn that waits holds none of its own.
    waits = turn(2, state="queued", delivery="resume", claimed_at=None, launched=0)
    queued = burst_spans(
        old={"state": "queued", "worker_held": 1, "turns": [spent, waits]}
    )
    assert slot_overlap(queued, mine, {"old": {**old, "worker_held": 1}})[0] == 3


def test_the_burst_step_drains_the_scope_of_every_run_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 6 driven end to end. The claim that every scope of a stopped run is
    gone is read for all three runs the burst started, the run that waited for
    a slot included, and each answer has to say the unit holds no process."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = BurstHost(tmp_path / "out")
    proof = Proof(host)

    check_3e_concurrency(proof, list(BURST_AGENTS), "other.scope")

    drained = "6: every scope of a stopped run is gone"
    asked = [label for label in host.labels if label.startswith("3e-burst-drain-")]
    assert sorted(asked) == [f"3e-burst-drain-{run}" for run in BURST_RUNS_IDS]
    results = {name: (verdict, detail) for name, verdict, detail in proof.results}
    assert results[drained] == (PASS, "units=3 unread=[] live=[]")
    # The limit claim is computed from the rows' own timestamps, and nothing
    # samples the slots while the burst runs.
    assert "3e-burst-spans" in host.labels
    assert not [label for label in host.labels if label.endswith("-slots")]
    assert results[LIMIT_CLAIM] == (PASS, "peak=2 limit=2 holds=3 window_open=False")
    # The count is read once every run of the burst has settled, and what it
    # leaves out was read before the burst created anything.
    assert host.labels.index("3e-burst-before") < host.labels.index(
        f"3e-burst-{BURST_AGENTS[0]}"
    )
    assert host.labels.index("3e-burst-spans") > host.labels.index("3e-burst-queued-0")
    # A slot is full from the claim, before the worker has a scope or a store,
    # so what each run has of its own is read once its worker holds.
    own = "6: each run that held a slot had its own scope, worktree and store"
    assert results[own] == (PASS, "runs=2 named=True distinct=True stores=True")


@pytest.mark.parametrize(
    ("lives", "verdict", "detail"),
    [
        # A third slot held inside the window, which is the limit not
        # holding. A sample taken before it was claimed and another after it
        # ended would miss it, and no sample can prove there was no such
        # moment.
        (
            {
                "run-c": {
                    "state": "running",
                    "turns": [turn(claimed_at="2026-12-12T10:00:02+00:00")],
                }
            },
            FAIL,
            "peak=3 limit=2",
        ),
        # A claim the store does not bound: one of this step's own rows holds
        # a slot and nothing says since when, so the count over the window
        # cannot be read.
        (
            {"run-a": {"worker_held": 1, "turns": [turn(claimed_at=None)]}},
            BLOCKED,
            "runs=3 slot holds=3 bounded=2",
        ),
        # The same for a run of somebody else's, which counts against the
        # limit like any other.
        (
            {"other": {"worker_held": 1, "turns": [turn(claimed_at=None)]}},
            BLOCKED,
            "the store bounds no slot hold for ['other']",
        ),
        # Neither of the two runs that held a slot has an end the store names:
        # each launched a worker and failed, and the settle of a worker nothing
        # proved gone reads the same.
        (
            {
                "run-a": ended("10:00:00", "10:00:10", "failed"),
                "run-b": ended("10:00:01", "10:00:10", "failed"),
            },
            BLOCKED,
            "slot holds=3 bounded=1",
        ),
        # A settled turn with no end the store wrote.
        (
            {"run-c": ended("10:00:11", None)},
            BLOCKED,
            "slot holds=3 bounded=2",
        ),
    ],
)
def test_the_burst_step_computes_the_peak_it_claims(
    lives: dict[str, dict[str, object]],
    verdict: str,
    detail: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim that no more runs held a slot than the limit allows, read out
    of the store's own claim and end times over the window this step's runs
    span."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = BurstHost(tmp_path / "out", spans=burst_spans(**lives))
    proof = Proof(host)

    check_3e_concurrency(proof, list(BURST_AGENTS), "other.scope")

    results = {name: (answer, shown) for name, answer, shown in proof.results}
    assert results[LIMIT_CLAIM][0] == verdict
    assert detail in results[LIMIT_CLAIM][1]


@pytest.mark.parametrize(
    ("step", "verdict"),
    [(-2.0, BLOCKED), (2.0, BLOCKED), (0.01, PASS)],
)
def test_the_burst_step_counts_no_slots_across_a_clock_that_stepped(
    step: float, verdict: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count orders the claims and ends of different runs by the host's
    clock. A clock set back between two of them can hide an overlap or make
    one, so the claim is not proved on a host whose clock was set while the
    burst ran. A clock being slewed never goes back, and is no reason."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = BurstHost(tmp_path / "out", clock_step=step)
    proof = Proof(host)

    check_3e_concurrency(proof, list(BURST_AGENTS), "other.scope")

    results = {name: answer for name, answer, _ in proof.results}
    assert results[LIMIT_CLAIM] == verdict
    assert host.labels.index("3e-burst-clock-after") > host.labels.index(
        "3e-burst-spans"
    )


@pytest.mark.parametrize(
    ("scoped", "drains", "unproven"),
    [
        # The run that waited for a slot ran a turn like the other two, and its
        # scope was read for neither a name nor a drain: before this the step
        # asked only about the runs that held a slot when it read the store, so
        # this run's worker was never read of at all.
        (("run-a", "run-b"), {}, "unread=['run-c']"),
        # A scope still being signalled, which `systemctl is-active` calls
        # neither `active` nor gone.
        (BURST_RUNS_IDS, {"run-c": LEAVING_SCOPE}, "live=['run-c']"),
    ],
)
def test_the_burst_step_fails_a_scope_it_could_not_prove_drained(
    scoped: tuple[str, ...],
    drains: dict[str, str],
    unproven: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = BurstHost(tmp_path / "out", scoped=scoped, drains=drains)
    proof = Proof(host)

    check_3e_concurrency(proof, list(BURST_AGENTS), "other.scope")

    drained = "6: every scope of a stopped run is gone"
    results = {name: (verdict, detail) for name, verdict, detail in proof.results}
    assert results[drained][0] == FAIL
    assert unproven in results[drained][1]


def test_the_drainage_readback_asks_systemd_and_the_cgroup(tmp_path: Path) -> None:
    """What one drainage answer is read from: the unit's own two states and the
    cgroup of that name. `systemctl is-active` alone cannot say a scope is
    empty, so a readback that asks it alone is one this claim may not use."""
    host = BurstHost(tmp_path / "out")
    unit = "romper-run-run-a-1.scope"

    answer = unit_drain(host, "3e-burst-drain-run-a", unit)

    script = host.scripts[-1][1]
    assert f"systemctl show -p LoadState,ActiveState {unit}" in script
    assert f"{SYSTEM_CGROUP}/{unit}/cgroup.events" in script
    assert answer == {
        "load": "not-found",
        "active": "inactive",
        "cgroup": "cgroup-gone",
    }
    # A scope no turn named is not asked after at all.
    assert unit_drain(host, "3e-burst-drain-none", "") == {}
    assert len(host.scripts) == 1


@pytest.mark.parametrize(("readable", "state"), [(True, DRAINED), (False, UNREAD)])
def test_a_host_whose_slice_is_not_there_proves_no_drain(
    readable: bool, state: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cgroup that is not there means its processes are gone only where the
    slice that held it is. With no `system.slice` to look in nothing was read,
    which is the rule the product's own drain reads (3E-V-16)."""
    tree = tmp_path / "system.slice"
    monkeypatch.setattr("runs_host_proof.SYSTEM_CGROUP", str(tree))
    if readable:
        tree.mkdir()
        (tree / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    host = LocalHost(
        tmp_path / "out",
        prelude=(
            "systemctl() { echo LoadState=not-found; echo ActiveState=inactive; }\n"
        ),
    )

    assert drain_state(unit_drain(host, "drain", "romper-run-a-1.scope")) == state


# Where the desktop's own X server puts its socket, as the step reads it back.
X_SOCKET_PATH = "/tmp/.X11-unix/X77"


# The id systemd gave the desktop unit's current start.
DESKTOP_INVOCATION = "c" * 32


# A recorder unit as the artifact row stores it: the bare name `systemd-run
# --unit=` was given, which systemd runs as a `.service` (romper/runs/artifacts.py).
RECORDER_UNIT = f"romper-run-record-{'f' * 32}"


COMPLETE_RECORDING = {"state": "complete", "bytes": 4096, "sha256": DIGEST}


class RecoveryHost(Host):
    """The host step 9 drives, answering by the label of each call. `scoped`
    says which runs have a turn that names a scope unit, which is what the
    drainage readback can be read of."""

    # What the drainage readback prints for a scope whose worker is gone:
    # systemd holds no unit under the name, and the cgroup went with it.
    drained = "LoadState=not-found ActiveState=inactive \ncgroup-gone\n"

    def __init__(
        self,
        out: Path,
        *,
        scoped: tuple[str, ...],
        recorder_left: bool = False,
        artifact: dict[str, object] | None = None,
    ) -> None:
        super().__init__(None, out)
        self.scripts: list[tuple[str, str]] = []
        self.scoped = scoped
        self.recorder_left = recorder_left
        # What a restart leaves of the recording. The daemon ends each turn
        # itself when it is asked to stop, and that turn's teardown stops the
        # recorder and reads the file, so the row says `complete`
        # (`test_a_turn_a_daemon_stop_ends_keeps_the_recording_it_made`).
        self.artifact = artifact or COMPLETE_RECORDING
        self.restarted = False
        # How many times each resumed run's turns were read, and whether every
        # interrupt was sent to a turn that had been read running.
        self.reads: dict[str, int] = {}
        self.refused: list[str] = []
        # What the display directory holds after the restart, one read at a
        # time: the daemon settles the run before it releases the display.
        self.displays = [["78.env", "78.json"], []]

    def _recorder(self, script: str) -> str:
        """What the drainage readback prints for the GUI run's recorder. systemd
        has collected the transient unit, so it holds nothing under the name,
        and `recorder_left` says whether a process is still in the cgroup the
        unit ran in, which only the unit's own cgroup path can show."""
        real = f"{SYSTEM_CGROUP}/{RECORDER_UNIT}.service/cgroup.events"
        cgroup = (
            "populated 1 frozen 0 "
            if self.recorder_left and real in script
            else "cgroup-gone"
        )
        return f"LoadState=not-found ActiveState=inactive \n{cgroup}\n"

    def _run(self, label: str, interpreter: str, script: str) -> str:
        self.scripts.append((label, script))
        run = "a" if label.endswith(("0", "-a")) else "b"
        if label.startswith("3e-recovery-gui"):
            return cli_answer({"run_id": "a", "state": "queued"})
        if label.startswith("3e-recovery-second"):
            return cli_answer({"run_id": "b", "state": "queued"})
        if label.startswith("3e-recovery-held"):
            return "held\n"
        if label.startswith(("3e-recovery-turns", "3e-recovery-count")):
            scope = f"romper-run-{run}-1.scope" if run in self.scoped else ""
            return json.dumps([{"state": "running", "scope_unit": scope}])
        if label.startswith(
            ("3e-recovery-rows", "3e-recovery-active", "3e-recovery-live")
        ):
            state = "interrupted" if self.restarted else "running"
            return json.dumps(
                {
                    "a": {**RUN_ROW, "run_id": "a", "state": state, "display": 78},
                    "b": {**RUN_ROW, "run_id": "b", "state": state},
                }
            )
        if label == "3e-recovery-displays-after":
            left = self.displays
            return json.dumps(left.pop(0) if left[1:] else left[0])
        if label == "3e-recovery-displays-before":
            return json.dumps(["78.env", "78.json"])
        if label == "3e-recovery-restart":
            self.restarted = True
            return ""
        if label.startswith("3e-recovery-settled"):
            return cli_answer({"state": "interrupted", "resumable": True})
        if label.startswith("3e-recovery-snapshot"):
            return f"{'d' * 40}\n{REVISION}\n{'e' * 40}\nfixture-partial.txt \nfsck-clean\n"
        if label.startswith("3e-recovery-scope"):
            return self.drained
        if label.startswith("3e-recovery-artifacts"):
            return json.dumps([{"unit": RECORDER_UNIT, **self.artifact}])
        if label.startswith("3e-recovery-recorder"):
            return self._recorder(script)
        if "-desktop-" in label:
            if label.endswith("-invocation"):
                return f"{DESKTOP_INVOCATION}\n"
            if label.endswith("-socket"):
                return json.dumps({X_SOCKET_PATH: {"uid": 1000, "link": False}})
            return "active\n"
        if label.startswith("3e-recovery-resume-end"):
            return json.dumps([{"state": "running"}, {"state": "interrupted"}])
        if label.startswith("3e-recovery-resumed"):
            scope = f"romper-run-{run}-2.scope" if run in self.scoped else ""
            # The driver writes the scope before the launch, so the first read
            # that names one is of a turn its worker has not taken yet.
            self.reads[run] = self.reads.get(run, 0) + 1
            state = "running" if self.reads[run] > 1 else "queued"
            return json.dumps(
                [{"state": "interrupted"}, {"state": state, "scope_unit": scope}]
            )
        if label.startswith("3e-recovery-resume-interrupt"):
            if self.reads.get(run, 0) < 2:
                self.refused.append(run)
                return cli_answer({"run_id": run, "error": "no_active_turn"}, 1)
            return cli_answer({"run_id": run, "turn": 2})
        if label.startswith("3e-recovery-resume"):
            return cli_answer({"run_id": run, "turn": 2})
        if label.startswith("3e-recovery-stop-settled"):
            return cli_answer({"state": "interrupted" if self.restarted else "stopped"})
        if label.startswith("3e-recovery-stop"):
            # What the service answers a stop of a run the restart settled.
            if self.restarted:
                return cli_answer({"run_id": run, "error": "run_interrupted"}, 1)
            return cli_answer({"run_id": run, "state": "stopping"})
        raise AssertionError(f"the step asked the host for {label!r}")


def test_the_restart_step_reads_a_scope_back_for_every_run_it_left_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 9 driven end to end against a host that answers every call. Both
    runs name a scope, both scopes read `inactive`, and the drainage claim
    passes."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = RecoveryHost(tmp_path / "out", scoped=("a", "b"))
    proof = Proof(host)

    check_3e_recovery(proof, ["fixture-a", "fixture-b"], restart_allowed=True)

    asked = [
        label for label, _ in host.scripts if label.startswith("3e-recovery-scope")
    ]
    assert sorted(asked) == ["3e-recovery-scope-a", "3e-recovery-scope-b"]
    # With the flag and no foreign run, the restart is the one this step is
    # for, and it was ordered.
    restart = next(
        script for label, script in host.scripts if label == "3e-recovery-restart"
    )
    assert f"systemctl restart {SERVICE}" in restart
    verdicts = {name: verdict for name, verdict, _ in proof.results}
    assert verdicts[RECOVERY_CLAIMS[0]] == PASS
    details = {name: detail for name, _, detail in proof.results}
    assert "unread=[] live=[]" in details[RECOVERY_CLAIMS[0]]


def test_the_restart_step_fails_a_run_whose_scope_it_could_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same host, with the second run's turn naming no scope unit. There
    is no live scope to count either way, so the claim passed before: now the
    run with no answer is named and the claim fails."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = RecoveryHost(tmp_path / "out", scoped=("a",))
    proof = Proof(host)

    check_3e_recovery(proof, ["fixture-a", "fixture-b"], restart_allowed=True)

    asked = [
        label for label, _ in host.scripts if label.startswith("3e-recovery-scope")
    ]
    assert asked == ["3e-recovery-scope-a"]
    verdicts = {name: verdict for name, verdict, _ in proof.results}
    details = {name: detail for name, _, detail in proof.results}
    assert verdicts[RECOVERY_CLAIMS[0]] == FAIL
    assert "unread=['b']" in details[RECOVERY_CLAIMS[0]]


def test_the_restart_step_passes_on_a_host_where_the_restart_settles_every_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every claim of step 9 passes on a healthy host, and nothing the step
    does on its way out fails it. The restart settles both runs and the resumed
    turns are interrupted, so there is no run left to stop, and the service
    refuses a stop of a run that is already interrupted. Each interrupt waits
    until the store says the resumed turn is running: one sent while the worker
    was still starting is refused, and the turn then holds until the proof
    gives up on it."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda seconds: None)
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 5)
    host = RecoveryHost(tmp_path / "out", scoped=("a", "b"))
    proof = Proof(host)

    check_3e_recovery(proof, ["fixture-a", "fixture-b"], restart_allowed=True)

    assert host.refused == []
    assert [entry for entry in proof.results if entry[1] != PASS] == []
    assert {name for name, _, _ in proof.results} == set(RECOVERY_CLAIMS)


def test_the_restart_step_stops_the_runs_a_refused_restart_left_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other way out: a run of somebody else's blocks the restart, so both
    runs of this step are still live, and each one is stopped."""
    monkeypatch.setattr("runs_host_proof.restart_refusal", lambda *args: "not ours")
    host = RecoveryHost(tmp_path / "out", scoped=("a", "b"))
    proof = Proof(host)

    check_3e_recovery(proof, ["fixture-a", "fixture-b"], restart_allowed=True)

    stops = [s for label, s in host.scripts if label.startswith("3e-recovery-stop-")]
    assert [run for run in ("a", "b") if any(f"stop {run} " in s for s in stops)] == [
        "a",
        "b",
    ]
    stopped = "12: every run of the restart step is stopped and settled"
    assert {name: verdict for name, verdict, _ in proof.results}[stopped] == PASS


@pytest.mark.parametrize(("left", "verdict"), [(False, PASS), (True, FAIL)])
def test_the_restart_step_reads_the_cgroup_the_recorder_unit_ran_in(
    left: bool, verdict: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorder claim of step 9, read from the artifact row's own unit
    name. The row stores the bare name, and the unit systemd runs is that name
    with `.service`, so the cgroup is only at that path: a readback of the bare
    path finds nothing there whatever the recorder left, and calls a recorder
    with a process still in it gone."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = RecoveryHost(tmp_path / "out", scoped=("a", "b"), recorder_left=left)
    proof = Proof(host)

    check_3e_recovery(proof, ["fixture-a", "fixture-b"], restart_allowed=True)

    script = next(s for label, s in host.scripts if label == "3e-recovery-recorder")
    assert f"{SYSTEM_CGROUP}/{RECORDER_UNIT}.service/cgroup.events" in script
    assert f"systemctl show -p LoadState,ActiveState {RECORDER_UNIT}.service" in script
    verdicts = {name: verdict for name, verdict, _ in proof.results}
    assert verdicts[RECOVERY_CLAIMS[1]] == verdict


@pytest.mark.parametrize(
    ("artifact", "verdict"),
    [
        (COMPLETE_RECORDING, PASS),
        # A daemon that died before its turn ended leaves it to the next start.
        ({"state": "failed", "bytes": None, "sha256": None}, PASS),
        # Nothing settled the row.
        ({"state": "recording", "bytes": None, "sha256": None}, FAIL),
        # A recording called finished with no bytes behind it.
        ({"state": "complete", "bytes": 0, "sha256": DIGEST}, FAIL),
        ({"state": "complete", "bytes": 4096, "sha256": None}, FAIL),
    ],
)
def test_the_restart_step_reads_a_recording_its_restart_settled(
    artifact: dict[str, object],
    verdict: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim asked for a `failed` recording, which only a daemon that died
    leaves, so it failed on a healthy host (3E-V-8)."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    host = RecoveryHost(tmp_path / "out", scoped=("a", "b"), artifact=artifact)
    proof = Proof(host)

    check_3e_recovery(proof, ["fixture-a", "fixture-b"], restart_allowed=True)

    verdicts = {name: verdict for name, verdict, _ in proof.results}
    assert verdicts[RECOVERY_CLAIMS[1]] == verdict


def test_the_restart_claims_say_what_the_operators_flag_covers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What both lines of step 9 say about the flag. A restart settles every
    active run on the host, and a read of the store cannot close the window
    between the read and the restart, so the flag is the operator's word that
    no other client creates runs while this proof runs. Excluding one needs a
    maintenance state the run service does not have, which is issue #105, so
    the BLOCKED line without the flag and the proved line with it both carry
    that, where the person reading --out sees it."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    refused = Proof(AnsweringHost(tmp_path / "refused", {}))
    check_3e_recovery(refused, ["fixture-a", "fixture-b"], restart_allowed=False)

    allowed = Proof(RecoveryHost(tmp_path / "allowed", scoped=("a", "b")))
    check_3e_recovery(allowed, ["fixture-a", "fixture-b"], restart_allowed=True)

    blocked = {name: detail for name, _, detail in refused.results}
    proved = {name: detail for name, _, detail in allowed.results}
    for detail in (blocked[RECOVERY_CLAIMS[0]], proved[RECOVERY_CLAIMS[0]]):
        assert "no other client creates runs" in detail
        assert "#105" in detail
    assert RESTART_FLAG in blocked[RECOVERY_CLAIMS[0]]


def resumed_run(**fields: object) -> dict[str, object]:
    """One resumed run, as the restart step reads it back."""
    return {
        "accepted": True,
        "turns_before": 1,
        "turns_after": 2,
        "scope": "romper-run-a-2.scope",
        "turn_state": "interrupted",
    } | fields


def test_resume_verdict_passes_a_resume_whose_turn_ran_and_ended() -> None:
    assert resume_verdict({"a": resumed_run(), "b": resumed_run()})[0] is True
    assert resume_verdict({"a": resumed_run(turn_state="completed")})[0] is True


@pytest.mark.parametrize(
    "resumed",
    [
        # The service took the request and no turn followed it, which is what
        # the old check read as a pass.
        {"a": resumed_run(turns_after=1, scope="", turn_state="interrupted")},
        # A turn that was stored and never got a scope, so no worker ran.
        {"a": resumed_run(scope="")},
        # A turn still running when the step ended, or one that failed.
        {"a": resumed_run(turn_state="running")},
        {"a": resumed_run(turn_state="failed")},
        # The request itself was refused.
        {"a": resumed_run(accepted=False)},
        # One of the two runs resumed.
        {"a": resumed_run(), "b": resumed_run(turns_after=1, scope="")},
        {},
    ],
)
def test_resume_verdict_fails_what_it_must_not_accept(
    resumed: dict[str, dict[str, object]],
) -> None:
    assert resume_verdict(resumed)[0] is False


def preserved(**fields: object) -> dict[str, object]:
    """One preservation snapshot, with the shapes each readback really
    answers: digests and states per unit, package names, the Serve
    configuration, the firewall's tables, two endpoint statuses and the
    desktop's own display."""
    return {
        "listeners": ["tcp 127.0.0.1:8783", "tcp 100.64.0.1:8445"],
        "units": {"romper-runs.service": "a" * 64},
        "unit_states": {"romper-runs.service": "active"},
        "packages": ["bubblewrap", "git"],
        "recorded_packages": ["bubblewrap"],
        "serve": {"TCP": {"8445": {"HTTPS": True}}},
        "firewall": {"nftables": [{"table": {"family": "inet", "name": "romper"}}]},
        "endpoints": {"mcp": "404", "runs": "401"},
        "desktop": {
            "socket": {"uid": 1000, "link": False},
            "unit": "active",
            "invocation": DESKTOP_INVOCATION,
        },
    } | fields


def test_preserved_verdict_passes_a_host_nothing_of_the_mode_changed() -> None:
    assert preserved_verdict(preserved(), preserved())[0] is True


def test_a_desktop_that_was_restarted_is_a_change(tmp_path: Path) -> None:
    """What the desktop's own display is read for. A restarted desktop has the
    same socket and is active again, so only the unit's own invocation says it
    is another start. No record of display 77 is asked for: no host has one."""

    class DesktopHost(Host):
        def __init__(self) -> None:
            super().__init__(None, tmp_path / "out")
            self.starts = 0
            self.scripts: list[str] = []

        def _run(self, label: str, interpreter: str, script: str) -> str:
            self.scripts.append(script)
            if label.endswith("-socket"):
                return json.dumps({X_SOCKET_PATH: {"uid": 1000, "link": False}})
            if label.endswith("-invocation"):
                return f"{self.starts:032x}\n"
            return "active\n"

    host = DesktopHost()
    before = desktop_state(host, "before")
    assert untouched_verdict(before, desktop_state(host, "after"))[0] is True
    host.starts += 1
    assert untouched_verdict(before, desktop_state(host, "after"))[0] is False
    assert not [script for script in host.scripts if "77.json" in script]


def unit_directory(root: Path) -> Path:
    """A unit directory shaped like the one romper installs into: unit files,
    a template, an alias symlink, and a `.wants` directory of enablement
    symlinks. Every one of these is in `/etc/systemd/system` on a host romper
    installed, and only the plain unit files name a unit systemd can load."""
    root.mkdir()
    (root / "romper-runs.service").write_text("[Service]\nExecStart=/bin/true\n")
    (root / "romper-web.service").write_text("[Service]\nExecStart=/bin/false\n")
    (root / "romper-run-display@.service").write_text("[Service]\nExecStart=Xvfb\n")
    (root / "chronyd.service").symlink_to("/usr/lib/systemd/system/chrony.service")
    wants = root / "multi-user.target.wants"
    wants.mkdir()
    (wants / "romper-runs.service").symlink_to(root / "romper-runs.service")
    return root


def test_the_unit_readback_reads_each_name_the_way_it_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How the preservation comparison reads romper's unit directory: a unit
    file by its contents, an alias and an enablement by what it points at, and
    a `.wants` directory by its own entries, so an enablement edited to point
    somewhere else is a change this sees.

    None of it goes through systemd's loaded units. A template, an alias, a
    `.wants` directory and a unit file nobody started are names systemd lists
    no loaded unit for, and a state read per name made every one of them a
    field nothing was read from."""
    root = unit_directory(tmp_path / "system")
    monkeypatch.setattr("runs_host_proof.UNIT_DIR", str(root))
    host = LocalHost(tmp_path / "out")

    read = unit_digests(host, "units")

    assert (
        read["romper-runs.service"]
        == hashlib.sha256((root / "romper-runs.service").read_bytes()).hexdigest()
    )
    assert read["romper-run-display@.service"] != read["romper-runs.service"]
    assert read["chronyd.service"] == "link:/usr/lib/systemd/system/chrony.service"
    assert read["multi-user.target.wants"] == "dir"
    assert read["multi-user.target.wants/romper-runs.service"] == (
        f"link:{root / 'romper-runs.service'}"
    )
    # An enablement pointed somewhere else, with every file byte unchanged.
    (root / "multi-user.target.wants" / "romper-runs.service").unlink()
    (root / "multi-user.target.wants" / "romper-runs.service").symlink_to(
        root / "romper-web.service"
    )
    assert (
        preserved_verdict({"units": read}, {"units": unit_digests(host, "after")})[0]
        is False
    )


@pytest.mark.skipif(
    not Path("/usr/bin/systemctl").is_file() or not os.access(UNIT_DIR, os.R_OK),
    reason="needs a host with systemd and a readable unit directory",
)
def test_the_unit_snapshot_of_a_real_host_leaves_no_field_unread() -> None:
    """The snapshot of the unit directory of the machine this runs on, read
    through the proof's own two readbacks. Nothing in it may be a field
    nothing was read from: a host nothing changed must pass step 10.

    This is the measurement the fix came from. The old snapshot read a loaded
    state for every name in the directory and called a name systemd lists no
    unit for `not-loaded`, which the comparison counts as a field nothing was
    read from. On this serving host that was 35 of 49 names, and step 10
    answered `unread=['unit_states']` on a host the mode had not touched.

    The snapshot is compared with itself. Two reads of a live host are not
    equal whenever a unit of its own changes state between them, a timer's
    service among them, and that is a change the proof is right to report and
    this test has no business racing."""
    host = LocalHost(Path(tempfile.mkdtemp()))
    snapshot = unit_snapshot(host, "units")
    names = snapshot["units"]
    states = snapshot["unit_states"]
    assert isinstance(names, dict) and isinstance(states, dict)
    # The directory really does hold names systemd lists no loaded unit for,
    # so this is not a test that passes because there was nothing to trip
    # over. Every systemd host has the `.wants` directories and the enablements
    # in them. A template is only on some, and `unit_directory` above has one.
    assert any(name.endswith(".wants") for name in names)
    assert any("/" in name for name in names)
    assert set(states) < set(names)
    assert preserved_verdict(snapshot, dict(snapshot)) == (
        True,
        "compared=2 unread=[] changed=[]",
    )


class TimerHost(Host):
    """A host whose timer starts a oneshot service. Each reading of the units
    answers the next of these states for it, and the last one from then on."""

    def __init__(self, out: Path, states: list[str], *, timer: bool = True) -> None:
        super().__init__(None, out)
        self.states = states
        self.names = ["romper-usage.service"] + ["romper-usage.timer"] * timer

    def _run(self, label: str, interpreter: str, script: str) -> str:
        if not label.endswith("-unit-states"):
            return json.dumps(dict.fromkeys(self.names, "a" * 64))
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        # A unit outside romper's directory is nobody's change here, so its
        # state must not hold the reading up.
        return json.dumps({"romper-usage.service": state, "other.mount": "activating"})


def test_a_unit_read_on_its_way_between_two_states_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timer starts `romper-usage.service` every five minutes, on a host
    this mode never touches. A first reading taken in the second it runs said
    `activating`, the last one said `inactive`, and step 10 called that a
    change (3E-DD-1)."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda _seconds: None)
    host = TimerHost(tmp_path / "out", ["activating", "deactivating", "inactive"])
    before = unit_snapshot(host, "before")
    assert before["unit_states"] == {"romper-usage.service": "inactive"}
    assert preserved_verdict(before, unit_snapshot(host, "after"))[0] is True


def test_a_service_no_timer_starts_is_read_once(tmp_path: Path) -> None:
    """A service that ends and is started again every few seconds is `active`
    now and then. Waiting for that reading would report it unchanged
    (3E-EE-3)."""
    host = TimerHost(tmp_path / "out", ["activating", "active"], timer=False)
    states = unit_snapshot(host, "after")["unit_states"]
    assert states == {"romper-usage.service": "activating"}


def test_the_wait_for_a_timer_s_unit_keeps_the_first_reading_of_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading every unit again gave a service that keeps ending and starting
    a second chance to look `active` (3E-FF-3)."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda _seconds: None)
    readings = [
        {"romper-usage.service": "activating", "romper-web.service": "activating"},
        {"romper-usage.service": "inactive", "romper-web.service": "active"},
    ]

    class FlappingHost(Host):
        def _run(self, label: str, interpreter: str, script: str) -> str:
            if label.endswith("-unit-states"):
                return json.dumps(readings.pop(0))
            names = [*readings[0], "romper-usage.timer"]
            return json.dumps(dict.fromkeys(names, "a" * 64))

    states = unit_snapshot(FlappingHost(None, tmp_path / "out"), "after")["unit_states"]
    assert states == {
        "romper-usage.service": "inactive",
        "romper-web.service": "activating",
    }


@pytest.mark.parametrize(("code", "expected"), [(0, {"a.service": "active"}), (1, {})])
def test_units_are_read_from_a_listing_that_ended_well(
    tmp_path: Path, code: int, expected: dict[str, str]
) -> None:
    """A listing cut short names some units and not others, which reads as
    units that went away (3E-II-2)."""
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f"#!/bin/sh\necho a.service loaded active x\nexit {code}\n")
    systemctl.chmod(0o755)
    shown = subprocess.run(
        [
            sys.executable,
            "-c",
            UNIT_STATES.replace("/usr/bin/systemctl", str(systemctl)),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(shown.stdout) == expected


def test_a_reading_that_failed_settles_no_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`systemctl` answers nothing when it cannot ask, and a unit still on its
    way was then left out as one no longer loaded (3E-HH-3)."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda _seconds: None)
    states = ["activating", None, "failed"]

    class DeafHost(Host):
        def _run(self, label: str, interpreter: str, script: str) -> str:
            if label.endswith("-unit-states"):
                state = states.pop(0)
                return json.dumps({"romper-usage.service": state} if state else {})
            names = ["romper-usage.service", "romper-usage.timer"]
            return json.dumps(dict.fromkeys(names, "a" * 64))

    snapshot = unit_snapshot(DeafHost(None, tmp_path / "out"), "after")
    assert snapshot["unit_states"] == {"romper-usage.service": "failed"}


def test_a_unit_that_never_settles_is_read_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait has an end, and what it ends on is reported: a unit stuck on
    its way up is a change from one that was active (3E-DD-1)."""
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda _seconds: None)
    before = unit_snapshot(TimerHost(tmp_path / "before", ["active"]), "before")
    after = unit_snapshot(TimerHost(tmp_path / "after", ["activating"]), "after")
    assert after["unit_states"] == {"romper-usage.service": "activating"}
    assert preserved_verdict(before, after) == (
        False,
        "compared=2 unread=[] changed=['unit_states']",
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # A unit romper installed was rewritten, or stopped, while the file
        # names stayed the same.
        (preserved(), preserved(units={"romper-runs.service": "b" * 64})),
        (preserved(), preserved(unit_states={"romper-runs.service": "failed"})),
        # A package appeared, a Serve entry changed, a firewall table changed,
        # and an endpoint stopped answering what it answered.
        (preserved(), preserved(packages=["bubblewrap", "git", "nmap"])),
        (preserved(), preserved(serve={"TCP": {"8445": {"HTTPS": False}}})),
        (preserved(), preserved(firewall={"nftables": []})),
        (preserved(), preserved(endpoints={"mcp": "404", "runs": "503"})),
        # A readback that could not read: both sides agree, and the field is
        # unproven rather than unchanged.
        (
            preserved(recorded_packages=[]),
            preserved(recorded_packages=[]),
        ),
        (
            preserved(endpoints={"mcp": "404", "runs": "curl-failed"}),
            preserved(endpoints={"mcp": "404", "runs": "curl-failed"}),
        ),
        (
            preserved(serve={"unreadable": 1}),
            preserved(serve={"unreadable": 1}),
        ),
        (
            preserved(desktop={"unit": "active", "invocation": ""}),
            preserved(desktop={"unit": "active", "invocation": ""}),
        ),
        ({}, {}),
    ],
)
def test_preserved_verdict_fails_what_it_must_not_accept(
    before: dict[str, object], after: dict[str, object]
) -> None:
    assert preserved_verdict(before, after)[0] is False


def test_untouched_verdict_reads_every_field_it_was_given() -> None:
    before = {"listeners": ["tcp 127.0.0.1:8782"], "desktop": {"unit": "active"}}
    assert untouched_verdict(before, dict(before))[0] is True
    assert (
        untouched_verdict(before, {**before, "desktop": {"unit": "inactive"}})[0]
        is False
    )
    assert untouched_verdict(before, {"listeners": before["listeners"]})[0] is False


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({**AGENT_ROW, "agent": "codex", "worker": "codex"}, None),
        (None, "adapter_absent"),
        ("codex", "adapter_absent"),
        # The host runs the fixture for this agent, so no real CLI is measured.
        ({**AGENT_ROW, "agent": "codex"}, "adapter_not_configured"),
        # Configured and not ready, which is a missing install, sign-in or key.
        (
            {
                **AGENT_ROW,
                "worker": "codex",
                "status": "not_ready",
                "reasons": ["credential_missing"],
            },
            "not_ready:credential_missing",
        ),
        (
            {**AGENT_ROW, "worker": "codex", "status": "not_ready", "reasons": []},
            "not_ready",
        ),
    ],
)
def test_adapter_blocked_reason_names_why_a_real_adapter_cannot_be_measured(
    row: object, reason: str | None
) -> None:
    assert adapter_blocked_reason(row, "codex") == reason


@pytest.mark.parametrize(
    ("shown", "pinned", "passed"),
    [
        ("codex-cli 0.163.0", "0.163.0", True),
        ("codex-cli 0.164.0", "0.163.0", False),
        ("", "0.163.0", False),
        ("codex-cli 0.163.0", "", False),
    ],
)
def test_version_verdict_reads_only_the_build_the_catalog_pins(
    shown: str, pinned: str, passed: bool
) -> None:
    assert version_verdict(shown, pinned)[0] is passed


def steer_row(state: str, seq: int = 1) -> dict[str, object]:
    """One steer as the store holds it, with the columns the readback selects."""
    return {
        "seq": seq,
        "turn_id": 1,
        "state": state,
        "settled_at": "2026-12-12T10:00:03+00:00",
    }


def test_steer_verdict_reads_a_steer_the_worker_answered() -> None:
    assert steer_verdict(0, [steer_row("delivered")], "completed")[0] is True


@pytest.mark.parametrize(
    ("code", "rows", "state"),
    [
        # The service refused the steer.
        (1, [steer_row("delivered")], "completed"),
        # A steer the worker never answered, and one it refused. Each leaves a
        # turn that ends by itself, which is what the old check read as a
        # steer taking effect.
        (0, [steer_row("pending")], "completed"),
        (0, [steer_row("sent")], "completed"),
        (0, [steer_row("rejected")], "completed"),
        # The service accepted a steer the store holds nothing for.
        (0, [], "completed"),
        # A run that never settled.
        (0, [steer_row("delivered")], "running"),
    ],
)
def test_steer_verdict_fails_what_it_must_not_accept(
    code: int, rows: list[dict[str, object]], state: str
) -> None:
    assert steer_verdict(code, rows, state)[0] is False


def codex_listed(
    steer: str, *, usage: str = "none", version: str | None = "1.2.3"
) -> dict[str, object]:
    """What `run agents` answers for one ready CLI that steers this way."""
    return {
        "agents": [
            {
                "agent": "codex",
                "worker": "codex",
                "version": version,
                "status": "ready",
                "capabilities": {"steer": steer, "usage": usage},
            }
        ]
    }


class AdapterHost(Host):
    """The host steps 3 and 4 drive for one real CLI. `steers` is what the
    store holds for the run the steer was sent to."""

    def __init__(
        self,
        out: Path,
        *,
        steers: list[dict[str, object]],
        late: str | None = None,
        ended: str = "completed",
        changed: str = "ROMPER_PROOF.txt",
        usage: list[list[dict[str, object]]] | None = None,
    ) -> None:
        super().__init__(None, out)
        self.scripts: list[tuple[str, str]] = []
        self.steers = steers
        # What the service answers a steer or an interrupt when the turn has
        # ended since the step last read it, and what the first turn changed.
        self.late = late
        self.ended = ended
        self.changed = changed
        # What the ledger holds, one read at a time.
        self.usage = usage or [[]]
        # How far the run the steer goes to has come, one read at a time: its
        # turn is stored with no scope, then names one, then its worker takes it.
        self.turns = [
            {"seq": 1, "state": "queued", "scope_unit": None},
            {"seq": 1, "state": "queued", "scope_unit": "romper-run-real-2-1.scope"},
            {"seq": 1, "state": "running", "scope_unit": "romper-run-real-2-1.scope"},
        ]
        # The state the step last read, which is all it knows when it steers.
        self.read = ""

    @property
    def labels(self) -> list[str]:
        return [label for label, _ in self.scripts]

    def _run(self, label: str, interpreter: str, script: str) -> str:
        self.scripts.append((label, script))
        if label == "3e-measure-codex":
            return f"codex 1.2.3\n{VERSION_MARKER}codex-cli 1.2.3\n"
        if label == "3e-real-create-codex":
            return cli_answer(
                {
                    "run_id": "real-1",
                    "state": "completed",
                    "snapshot_status": "verified",
                }
            )
        if label == "3e-real-resume-codex":
            return cli_answer({"run_id": "real-1", "state": "completed"})
        if label == "3e-real-snapshot-codex":
            return (
                f"{'d' * 40}\n{REVISION}\n{'e' * 40}\nROMPER_PROOF.txt \nfsck-clean\n"
            )
        if label == "3e-real-resumed-codex":
            return (
                f"{'d' * 40}\n{'f' * 40}\n{'e' * 40}\nROMPER_PROOF.txt \nfsck-clean\n"
            )
        if label == "3e-real-turn-codex":
            return cli_answer({"run_id": "real-2", "state": "running"})
        if label == "3e-real-taken-codex":
            turn = self.turns.pop(0) if self.turns[1:] else self.turns[0]
            self.read = str(turn["state"])
            return json.dumps([turn])
        if label == "3e-real-changed-codex":
            return f"{self.changed}\n"
        if label in ("3e-real-steer-codex", "3e-real-interrupt-codex"):
            if self.late is not None:
                return cli_answer({"run_id": "real-2", "error": self.late}, 1)
            if self.read != "running":
                return cli_answer({"run_id": "real-2", "error": "no_active_turn"}, 1)
            return cli_answer({"run_id": "real-2", "steer": 1})
        if label == "3e-real-interrupted-codex":
            ended = "interrupted" if self.late is None else self.ended
            return cli_answer({"state": ended})
        if label == "3e-real-steered-codex":
            return cli_answer({"state": self.ended})
        if label == "3e-real-steers-codex":
            return json.dumps(self.steers)
        if label == "3e-real-turns-codex":
            return json.dumps([{"seq": 1}, {"seq": 2}])
        if label == "3e-real-usage-codex":
            return json.dumps(self.usage.pop(0) if self.usage[1:] else self.usage[0])
        raise AssertionError(f"the step asked the host for {label!r}")


@pytest.mark.parametrize(
    ("steers", "verdict"),
    [
        # The first two reads of the turn are of a worker still starting, and
        # the service refuses a steer until the turn is running.
        ([steer_row("delivered")], PASS),
        # The steer the service accepted is still pending: the worker never
        # answered it, and the turn completed anyway.
        ([steer_row("pending")], FAIL),
    ],
)
def test_the_real_adapter_step_reads_its_steer_back_from_the_store(
    steers: list[dict[str, object]],
    verdict: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Steps 3 and 4 driven end to end for one CLI that steers. The steer claim
    is read from the store's own steer row, so a steer the service accepted
    and a turn that ended are not enough for it to pass."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda seconds: None)
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(
        "runs_host_proof.catalog_pin",
        lambda key: {"version": "codex-cli 1.2.3", "command": "codex"},
    )
    host = AdapterHost(tmp_path / "out", steers=steers)
    proof = Proof(host)
    check_3e_real_adapter(proof, "codex", codex_listed("turn"))

    assert "3e-real-steers-codex" in host.labels
    claim = "4: codex answers a steer or an interrupt"
    results = {name: (answer, shown) for name, answer, shown in proof.results}
    assert results[claim][0] == verdict
    assert (
        f"delivered={sum(1 for row in steers if row['state'] == 'delivered')}"
        in (results[claim][1])
    )


def test_the_real_adapter_step_interrupts_a_turn_its_worker_has_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same step for a CLI that cannot be steered: the interrupt waits for
    a running turn as the steer does."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda seconds: None)
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(
        "runs_host_proof.catalog_pin",
        lambda key: {"version": "codex-cli 1.2.3", "command": "codex"},
    )
    host = AdapterHost(tmp_path / "out", steers=[])
    proof = Proof(host)

    check_3e_real_adapter(proof, "codex", codex_listed("none"))

    claim = "4: codex answers a steer or an interrupt"
    results = {name: (answer, shown) for name, answer, shown in proof.results}
    assert results[claim] == (PASS, "interrupt_rc=0 state='interrupted'")


@pytest.fixture
def measured_hermes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
):
    """Drive step 3 for a Hermes whose installed file has this mode, and answer
    the claim's verdict and the programs that ran. The shell is this machine's
    own, and the desktop's `hermes` is first on its PATH."""
    pinned = catalog.load()["hermes"]
    root = tmp_path / "host"
    root.mkdir(mode=0o700)
    layout = RunsLayout.local(root)
    request.addfinalizer(layout.close)
    ran = tmp_path / "ran"
    ran.touch()
    # Hermes run from its package environment knows its version only when it is
    # told where its checkout is, and like every CLI it writes into its home.
    tree = build_runtime(
        layout.host_path(Path(HERMES_RUNTIME_PARENT)) / pinned.version,
        f"""#!/bin/sh
echo "$0" >> {ran}
mkdir -p "$HOME/.hermes"
[ -d "$HERMES_INSTALL_ROOT" ] || {{ echo hermes vunknown; exit; }}
echo hermes {pinned.version}
""".encode(),
    )
    built = hermes.runtime(layout, pinned).binary
    monkeypatch.setattr("runs_host_proof.HERMES_RUNTIME_PARENT", str(tree.parent))
    desktop = tmp_path / "bin" / "hermes"
    desktop.parent.mkdir()
    desktop.write_text(f'#!/bin/sh\necho "$0" >> {ran}\necho hermes 0.0.1\n')
    desktop.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{desktop.parent}:{os.environ['PATH']}")
    listed = codex_listed("none", version=pinned.version)
    listed["agents"][0].update(agent="hermes", worker="hermes")

    class Measured(ShellHost):
        def _run(self, label: str, interpreter: str, script: str) -> str:
            if label in ("3e-measure-hermes", "3e-hermes-environment"):
                return super()._run(label, interpreter, script)
            return cli_answer({"error": "daemon_unavailable"}, 1)

    def drive(mode: int) -> tuple[str, set[str]]:
        built.chmod(mode)
        proof = Proof(Measured(None, tmp_path / "out"))
        check_3e_real_adapter(proof, "hermes", listed)
        results = {name: verdict for name, verdict, _ in proof.results}
        named = {
            "run's" if line == str(built) else "desktop's"
            for line in ran.read_text(encoding="utf-8").splitlines()
        }
        assert list(home.iterdir()) == [], "the measurement wrote into root's home"
        return results["3: hermes on this host is the build the catalog pins"], named

    return drive


def test_step_3_measures_the_hermes_a_run_launches(measured_hermes) -> None:
    """The proof runs as root, and the `hermes` on the PATH is the desktop's,
    a file the desktop account may write. A run launches the root-owned tree
    setup built, so that is the program step 3 asks for its version, and the
    other one never runs (3E-V-17). Every CLI writes into the home it is given,
    so it is given one that goes when the measurement ends (3E-DD-6)."""
    assert measured_hermes(0o755) == (PASS, {"run's"})


def test_a_cli_that_will_not_run_names_no_version(measured_hermes) -> None:
    """The path of a run's Hermes holds its version, and so does the shell's
    own message about a file it may not run. That message is no version of the
    program, so the claim is BLOCKED and never PASS (3E-W-4)."""
    assert measured_hermes(0o644) == (BLOCKED, set())


@pytest.fixture
def one_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Drive steps 3 and 4 for one CLI and answer each claim's verdict."""
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda seconds: None)
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(
        "runs_host_proof.catalog_pin",
        lambda key: {"version": "1.2.3", "command": "codex"},
    )

    def drive(listed: dict[str, object], **answers: object) -> dict[str, str]:
        host = AdapterHost(tmp_path / "out", **{"steers": [], **answers})
        proof = Proof(host)
        check_3e_real_adapter(proof, "codex", listed)
        drive.labels = host.labels
        return {name: verdict for name, verdict, _ in proof.results}

    return drive


@pytest.mark.parametrize(
    ("steer", "late", "verdict"),
    [
        ("turn", "run_not_active", BLOCKED),
        ("none", "no_active_turn", BLOCKED),
        # A refusal that has nothing to do with the turn's end.
        ("turn", "steer_unsupported", FAIL),
        ("none", "daemon_unavailable", FAIL),
    ],
)
def test_a_turn_that_ended_before_its_steer_proves_nothing(
    one_adapter, steer: str, late: str, verdict: str
) -> None:
    """A fast model can end its turn between the read that saw it running and
    the steer or the interrupt. The adapter did nothing wrong, and nothing was
    proved, so the claim is BLOCKED (3E-V-12)."""
    verdicts = one_adapter(codex_listed(steer), late=late)
    assert verdicts["4: codex answers a steer or an interrupt"] == verdict


@pytest.mark.parametrize(
    ("reason", "verdict"), [("turn_ended", BLOCKED), ("worker_refused", FAIL)]
)
def test_a_steer_the_turn_s_end_rejected_proves_nothing(
    one_adapter, reason: str, verdict: str
) -> None:
    """The same turn, ended after the service took the steer and before the
    worker got it. A steer the worker itself refused is a failure (3E-V-12)."""
    rejected = {**steer_row("rejected"), "reason": reason}
    verdicts = one_adapter(
        codex_listed("turn"), late="steer_rejected", steers=[rejected]
    )
    assert verdicts["4: codex answers a steer or an interrupt"] == verdict


@pytest.mark.parametrize(
    ("steer", "answers"),
    [
        ("turn", {"late": "run_not_active"}),
        ("none", {"late": "no_active_turn"}),
        (
            "turn",
            {
                "late": "steer_rejected",
                "steers": [{**steer_row("rejected"), "reason": "turn_ended"}],
            },
        ),
    ],
)
def test_a_turn_that_failed_before_its_steer_fails_the_claim(
    one_adapter, steer: str, answers: dict[str, object]
) -> None:
    """The turn was over first here as well, because the adapter failed it.
    That is the adapter's failure and not a turn too fast to steer
    (3E-X-3)."""
    verdicts = one_adapter(codex_listed(steer), ended="failed", **answers)
    assert verdicts["4: codex answers a steer or an interrupt"] == FAIL


def test_the_usage_claim_waits_for_the_outbox(one_adapter) -> None:
    """The daemon delivers a turn's usage after the turn has settled, and later
    still when another writer holds the ledger (3E-V-13)."""
    delivered = [
        {"event_id": usage_event_id("real-1", seq), "agent": "codex"} for seq in (1, 2)
    ]
    claim = "4: codex records the usage its row declares"
    listed = codex_listed("none", usage="protocol")
    assert one_adapter(listed, usage=[[], delivered[:1], delivered])[claim] == PASS


def test_a_real_turn_has_to_make_the_change_it_was_asked_for(one_adapter) -> None:
    """A repository that held the file already would have passed a turn that
    changed nothing (3E-V-14)."""
    claim = "4: codex completes a real turn whose change is in the snapshot store"
    assert one_adapter(codex_listed("none"))[claim] == PASS


def test_a_real_turn_that_changed_nothing_fails(one_adapter) -> None:
    claim = "4: codex completes a real turn whose change is in the snapshot store"
    assert one_adapter(codex_listed("none"), changed="")[claim] == FAIL


def test_a_binary_the_config_names_is_not_measured_through_the_path(
    one_adapter,
) -> None:
    """The measurement asks the CLI on the PATH. A config that pins a binary of
    its own runs another one, so the claim about the catalog's build is
    BLOCKED (3E-V-15), and the program nothing checked never runs (3E-W-5)."""
    claim = "3: codex on this host is the build the catalog pins"
    verdicts = one_adapter(codex_listed("none", version=None))
    assert verdicts[claim] == BLOCKED
    assert "3e-measure-codex" not in one_adapter.labels
    completed = "4: codex completes a real turn whose change is in the snapshot store"
    assert verdicts[completed] == PASS


@pytest.fixture
def usage_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalHost:
    database = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    records = tuple(
        Record("codex", event_id(run, seq), "gpt", now, Counts(input=seq), now)
        for run, seq in (("real-1", 1), ("real-1", 2), ("real-2", 1))
    )
    Ledger(database).ingest("host", Batch(records, (), (), now))
    monkeypatch.setattr("runs_host_proof.USAGE_DATABASE", str(database))
    return LocalHost(tmp_path / "ledger")


def test_usage_rows_verdict_reads_one_row_for_each_turn_that_ran(
    usage_ledger: LocalHost,
) -> None:
    turns = [usage_event_id("real-1", seq) for seq in (1, 2)]
    rows = usage_rows(usage_ledger, "usage", turns)
    assert {row["event_id"] for row in rows} == {
        event_id("real-1", 1),
        event_id("real-1", 2),
    }
    assert usage_rows_verdict(rows, "codex", "protocol", turns)[0] is True
    assert usage_rows_verdict([], "codex", "none", turns)[0] is True
    # One row for two turns, which is the shape a host really answers with.
    assert usage_rows_verdict(rows[:1], "codex", "protocol", turns)[0] is False
    # A row the ledger does not hold for an adapter that promised one.
    assert usage_rows_verdict([], "codex", "protocol", turns)[0] is False
    # The same turn counted twice would double its spend.
    assert (
        usage_rows_verdict([rows[0], rows[0]], "codex", "protocol", turns[:1])[0]
        is False
    )
    # A row for an adapter that declared no frame is a number nothing read.
    assert usage_rows_verdict(rows, "codex", "none", turns)[0] is False
    # No turn ran, so the ledger proves nothing either way.
    assert usage_rows_verdict([], "codex", "protocol", [])[0] is False


def test_fixture_agents_names_only_ready_rows_on_the_bundled_worker() -> None:
    listed = {
        "agents": [
            {**AGENT_ROW, "agent": "codex"},
            {**AGENT_ROW, "agent": "claude", "worker": "claude"},
            {**AGENT_ROW, "agent": "grok", "status": "not_ready"},
            {**AGENT_ROW, "agent": "hermes"},
        ]
    }
    assert fixture_agents(listed) == ["codex", "hermes"]
    assert fixture_agents({"agents": []}) == []
    assert fixture_agents(None) == []


def test_measured_version_reads_the_line_the_measurement_ended_with() -> None:
    assert measured_version(f"help text\n{VERSION_MARKER}codex-cli 0.163.0\n") == (
        "codex-cli 0.163.0"
    )
    assert measured_version("help text with no marker\n") == ""


def test_stdout_carries_the_verdict_and_the_name_alone(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """What a person sees while the proof runs: one line per check, with no
    readback on it. A detail can hold a path, an address or a host name, so it
    is kept with the command output under --out and printed nowhere."""
    out = tmp_path / "out"
    proof = Proof(Host(None, out))
    proof.check("a claim with a readback behind it", False, "listeners=3 /var/lib")
    proof.blocked("a claim this host could not answer", "no --token-file")
    assert capsys.readouterr().out == (
        "FAIL  a claim with a readback behind it\n"
        "BLOCKED  a claim this host could not answer\n"
    )
    kept = (out / VERDICTS).read_text(encoding="utf-8")
    assert "listeners=3 /var/lib" in kept
    assert "no --token-file" in kept


class ShellHost(Host):
    """A `Host` that runs its scripts in this machine's own interpreter, with
    no sudo and no ssh, so the evidence each call keeps is written by the
    proof's own code."""

    def _argv(self, interpreter: str) -> list[str]:
        return [*interpreter.split(), "-s"]


def test_a_reused_out_is_refused_before_the_host_is_asked_anything(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--out holds the evidence of one run. A directory that already holds a
    file, and a link to a directory, each mean the run would write beside or
    through what is there, so the proof refuses both as a usage error before
    it asks the host for anything, and leaves what was there as it was."""

    def no_host(host: Host, label: str, interpreter: str, script: str) -> str:
        raise AssertionError(f"the proof asked the host for {label!r}")

    # `main` drives the real `Host`, which would run each call as root on this
    # machine, so every call it makes fails here instead.
    monkeypatch.setattr("runs_host_proof.Host._run", no_host)
    used = tmp_path / "used"
    used.mkdir()
    (used / VERDICTS).write_text("PASS  an earlier run\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(elsewhere)
    for out in (used, linked):
        with pytest.raises(SystemExit) as ended:
            main(["--local", "--slice3e", "--out", str(out)])
        assert ended.value.code == 2
        assert "--out" in capsys.readouterr().err
    assert (used / VERDICTS).read_text(encoding="utf-8") == "PASS  an earlier run\n"
    assert list(elsewhere.iterdir()) == []
    # A directory that does not exist yet, and one that is empty, are fresh.
    Host(None, tmp_path / "new" / "out")
    empty = tmp_path / "empty"
    empty.mkdir()
    Host(None, empty)
    assert oct(empty.stat().st_mode & 0o777) == "0o700"


@pytest.mark.parametrize("name", ["001-planted.private", VERDICTS])
def test_evidence_is_never_written_through_a_link(name: str, tmp_path: Path) -> None:
    """A name under --out that turns into a link after the run made the
    directory. Writing an evidence file through it would put a script's output
    and a verdict line wherever the link points, so each file is created new,
    and the verdict file is only ever appended to, and neither follows a link."""
    target = tmp_path / "target"
    target.write_text("left alone\n", encoding="utf-8")
    host = ShellHost(None, tmp_path / "out")
    (host.out / name).unlink(missing_ok=True)
    (host.out / name).symlink_to(target)
    with pytest.raises(OSError):
        if name == VERDICTS:
            Proof(host).check("a claim", True, "a detail")
        else:
            host.sh("planted", "echo written")
    assert target.read_text(encoding="utf-8") == "left alone\n"


def test_each_call_keeps_its_evidence_in_a_file_of_its_own(tmp_path: Path) -> None:
    """The calls' own files, written by the code a host run uses."""
    host = ShellHost(None, tmp_path / "out")
    assert host.sh("first", "echo one") == "one\n"
    Proof(host).check("a claim", True, "a detail")
    kept = host.out / "001-first.private"
    assert "--- stdout\none\n" in kept.read_text(encoding="utf-8")
    assert oct(kept.stat().st_mode & 0o777) == "0o600"
    assert "a detail" in (host.out / VERDICTS).read_text(encoding="utf-8")
    assert oct((host.out / VERDICTS).stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize(
    ("verdict", "code"),
    [(True, 2), (False, 1)],
)
def test_the_whole_run_ends_in_one_verdict_word(
    verdict: bool,
    code: int,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the mode leaves on stdout: the checks, then one word. The counts
    and the lists of names a summary used to print are already in those lines,
    and a name a reader wants the readback for is under --out."""
    monkeypatch.setattr(Host, "py", lambda self, label, script: {"root_uid": 0})

    def one_step(proof: Proof, accounts: dict[str, int], **rest: object) -> None:
        proof.check("a claim this host answered", verdict, "listeners=3 /var/lib")
        proof.blocked("a claim this host could not answer", "no --token-file")

    monkeypatch.setattr("runs_host_proof.check_slice3e", one_step)

    answered = main(["--local", "--out", str(tmp_path / "out"), "--slice3e"])

    assert answered == code
    assert capsys.readouterr().out == (
        f"{PASS if verdict else FAIL}  a claim this host answered\n"
        "BLOCKED  a claim this host could not answer\n"
        f"verdict: {'INCONCLUSIVE' if verdict else 'FAIL'}\n"
    )


def test_the_real_adapter_variable_is_a_catalog_key_or_a_usage_error(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What `ROMPER_RUNS_REAL_ADAPTER` may hold. Its value becomes part of the
    name of five checks, and every check name is printed, so a value that is
    not an adapter this proof can measure ends the run before it reads the
    host, and neither the message nor the output holds any part of it. An
    adapter the catalog pins reaches steps 3 and 4 as it always did."""
    monkeypatch.setattr(Host, "py", lambda self, label, script: {"root_uid": 0})
    driven: list[object] = []

    def one_step(proof: Proof, accounts: dict[str, int], **rest: object) -> None:
        driven.append(rest.get("real_adapter"))

    monkeypatch.setattr("runs_host_proof.check_slice3e", one_step)

    def argv(run: str) -> list[str]:
        # Each run keeps its evidence in a directory of its own.
        return ["--local", "--out", str(tmp_path / run), "--slice3e"]

    secret = "codex; cat /etc/romper/secrets/runs-tokens"
    monkeypatch.setenv("ROMPER_RUNS_REAL_ADAPTER", secret)
    with pytest.raises(SystemExit) as refused:
        main(argv("refused"))

    assert refused.value.code == 2
    printed = capsys.readouterr()
    assert "runs-tokens" not in printed.err + printed.out
    assert "ROMPER_RUNS_REAL_ADAPTER" in printed.err
    assert driven == []

    # An empty value names no adapter, which blocks steps 3 and 4 rather than
    # refusing the run, and a catalog key is driven.
    monkeypatch.setenv("ROMPER_RUNS_REAL_ADAPTER", "")
    main(argv("empty"))
    monkeypatch.setenv("ROMPER_RUNS_REAL_ADAPTER", "codex")
    main(argv("codex"))
    assert driven == [None, "codex"]


def test_slice3e_runs_every_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recordings_host: LocalHost,
    usage_ledger: LocalHost,
) -> None:
    """Drive the CLI through cleanup. Only the isolated web and ledger reads run locally."""
    burst = BurstHost(tmp_path / "burst")
    recovery = RecoveryHost(tmp_path / "restart", scoped=("a", "b"))
    adapter = AdapterHost(tmp_path / "adapter", steers=[steer_row("delivered")])
    listed = {
        "agents": [
            {
                **AGENT_ROW,
                "agent": key,
                "worker": "codex" if key == "codex" else "fixture",
                "version": "1.2.3" if key == "codex" else None,
            }
            for key in ADAPTER_KEYS
        ]
    }
    listed["agents"][-1].update(status="not_ready", reasons=["missing"])
    # A CLI signed in with an account: the route never probes it.
    remote = json.loads(json.dumps(listed))
    for answered, verified in (
        (listed, ["credential", "handshake"]),
        (remote, ["credential"]),
    ):
        codex = next(row for row in answered["agents"] if row["agent"] == "codex")
        codex.update(credential="account", verified=verified)
    displays = [["78.env", "78.json"], []]
    tree = f"{HERMES_RUNTIME_PARENT}/1.2.3"
    artifact = {
        "artifact_id": ARTIFACT_ID,
        "name": "turn.mp4",
        "state": "complete",
        "sha256": DIGEST,
    }
    replies = {
        "accounts": json.dumps(
            {
                **ACCOUNTS,
                "root_uid": 0,
                "root_gid": 0,
                "run_uid": RUN_UID,
                "run_gid": RUN_UID,
            }
        ),
        "3e-store-version": json.dumps(RUN_STORE_VERSION),
        "3e-hermes-owners": json.dumps({tree: TREE_0755, f"{tree}/src": TREE_0755}),
        "3e-hermes-head": COMMIT,
        "3e-display-unit": json.dumps({UNIT_PATH: FILE_0600}),
        "3e-owned": json.dumps([UNIT_PATH]),
        "3e-packages": json.dumps(RUNS_PACKAGES),
        "3e-dpkg": json.dumps(RUNS_PACKAGES),
        "3e-rows": "{}",
        "3e-artifact-dirs": "{}",
        "3e-agents-cli": cli_answer(listed),
        "3e-tailnet-name": json.dumps(TAILNET_HOST),
        "3e-hostname": "HOST",
        "3e-agents-401": "401",
        "3e-agents-rest": json.dumps(remote),
        "3e-agents-403": "403",
        "3e-create-not-ready": cli_answer(
            {"error": "agent_not_ready", "reasons": ["missing"]}, 1
        ),
        "3e-gui-create": cli_answer({"run_id": "gui", "state": "queued"}),
        "3e-gui-held": "held",
        "3e-gui-rows": json.dumps({"gui": {**DISPLAY_ROW, "run_id": "gui"}}),
        "3e-gui-record": json.dumps(DISPLAY_RECORD),
        "3e-gui-user": "romper-run",
        "3e-gui-socket": json.dumps({f"/tmp/.X11-unix/X{DISPLAY}": X_SOCKET}),
        "3e-gui-unit": "active",
        "3e-displays-before-stop": json.dumps(["78.env", "78.json"]),
        "3e-gui-stop-0": cli_answer({"state": "stopping"}),
        "3e-gui-stop-settled-0": cli_answer({"state": "stopped"}),
        "3e-artifact-rows": json.dumps([artifact]),
        "3e-artifact-as-run": "refused",
        "3e-artifact-as-root": "opened",
        "3e-artifact-copy": DIGEST,
        "3e-artifact-owner": json.dumps(
            {f"{RUNS_DIR}/gui/artifacts/turn.mp4": FILE_0600}
        ),
        "3e-artifact-401-0": "401",
        "3e-artifact-401-1": "401",
        "3e-artifact-rest": json.dumps({"artifacts": [artifact]}),
        "3e-artifact-bytes": f"200\n{DIGEST}\n",
        "3e-artifact-403-0": "403",
        "3e-artifact-403-1": "403",
        "3e-recordings": json.dumps(
            [
                recording_row(
                    CONTROL_ID, "complete", sha256=MP4_DIGEST, bytes=len(MP4_BYTES)
                )
            ]
        ),
        "3e-cleanup-rows": "{}",
        "3e-cleanup-held": "{}",
        "3e-cleanup-recorders": "[]",
        "3e-cleanup-remove": "",
        "3e-cleanup-left": "{}",
    }
    snapshot = preserved()
    for side in ("3e-before", "3e-after"):
        for field in ("listeners", "units", "unit_states", "serve", "firewall"):
            replies[f"{side}-{field.replace('_', '-')}"] = json.dumps(snapshot[field])
        replies[f"{side}-dpkg"] = replies["3e-dpkg"]
        replies[f"{side}-packages"] = replies["3e-packages"]
        replies[f"{side}-tailnet-name"] = json.dumps(TAILNET_HOST)
        replies[f"{side}-tailnet"] = json.dumps(TAILNET)
        replies[f"{side}-endpoints-mcp"] = "404"
        replies[f"{side}-endpoints-runs"] = "401"

    calls: dict[str, str] = {}

    def answer(host: Host, label: str, interpreter: str, script: str) -> str:
        calls[label] = script
        if label.startswith(("3e-burst-", "3e-agent-limit-", "3e-unrelated")):
            return burst._run(label, interpreter, script)
        if label.startswith("3e-recovery-") or "-desktop-" in label:
            return recovery._run(label, interpreter, script)
        if label == "3e-displays-after-stop":
            return json.dumps(displays.pop(0) if displays[1:] else displays[0])
        if label in {
            "3e-web-0",
            "3e-web-1",
            "3e-web-run-bytes",
            "3e-web-control-bytes",
        }:
            return recordings_host.sh(label, script)
        if label == "3e-real-usage-codex":
            return json.dumps(usage_ledger.py(label, script))
        if label.startswith(("3e-measure-", "3e-real-")):
            return adapter._run(label, interpreter, script)
        return replies[label]

    monkeypatch.setattr(LocalHost, "_run", Host._run)
    monkeypatch.setattr(Host, "_run", answer)
    monkeypatch.setattr("runs_host_proof.time.sleep", lambda seconds: None)
    monkeypatch.setattr("runs_host_proof.SETTLE_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(
        "runs_host_proof.catalog_pin",
        lambda key: {"version": "1.2.3", "checkout": "src", "commit": COMMIT},
    )
    monkeypatch.setenv("ROMPER_RUNS_REAL_ADAPTER", "codex")
    out = tmp_path / "out"
    result = main(
        [
            "--local",
            "--slice3e",
            "--out",
            str(out),
            RESTART_FLAG,
            "--unrelated-scope",
            "other.scope",
            "--token-file",
            "read",
            "--scope-poor-token-file",
            "poor",
            "--other-repo-token-file",
            "other",
        ]
    )

    lines = capsys.readouterr().out.splitlines()
    assert result == 2, [line for line in lines if line.startswith(FAIL)]
    assert lines[-1] == "verdict: INCONCLUSIVE"
    assert [line for line in lines if line.startswith(BLOCKED)] == [
        "BLOCKED  5: the MCP agents_list tool answers the same rows",
        "BLOCKED  7: the worker reaches its own display and no display beside it",
    ]
    assert {
        int(line.split()[1].rstrip(":")) for line in lines if line.startswith(PASS)
    } == {2, 3, 4, 5, 6, 7, 8, 9, 10, 12}
    assert "PASS  4: codex records the usage its row declares" in lines
    assert "PASS  8: the desktop's recording pages show nothing of the run" in lines
    assert (
        "PASS  8: a recording of the desktop's own is listed and its bytes are served"
        in lines
    )
    assert "PASS  12: every run directory this proof made is removed" in lines
    assert f"systemctl restart {SERVICE}" in calls["3e-recovery-restart"]
    assert list(calls).index("3e-cleanup-remove") < list(calls).index(
        "3e-after-listeners"
    )
    assert {
        line.split()[-1]
        for line in calls["3e-cleanup-remove"].splitlines()
        if line.startswith("rm ")
    } == {
        f"{RUNS_DIR}/{run}"
        for run in (*BURST_RUNS_IDS, *PAIR_RUNS, "gui", "a", "b", "real-1", "real-2")
    }


def test_the_preservation_comparison_reads_the_host_after_the_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When step 10 reads the host the second time: after step 12 has stopped
    the mode's runs and removed their directories.

    Step 12 is part of what this mode does to the host, so a comparison made
    before it ran could not see what the cleanup left behind. The two reads
    here record which host calls had already been made, and the steps between
    them are stubbed out: what this proves is the order."""
    host = AnsweringHost(
        tmp_path / "out",
        {
            "3e-cleanup-rows": json.dumps({}),
            "3e-cleanup-held": json.dumps({}),
            "3e-cleanup-recorders": "[]",
            "3e-cleanup-remove": "",
            "3e-cleanup-left": json.dumps({}),
        },
    )
    proof = Proof(host)
    seen: list[list[str]] = []

    def read_host(given: Host, label: str) -> dict[str, object]:
        seen.append(list(host.labels))
        return {"listeners": ["tcp 127.0.0.1:8786"]}

    def one_step(proof: Proof, accounts: dict[str, int], **rest: object) -> None:
        proof.created("a")

    monkeypatch.setattr("runs_host_proof._preserved", read_host)
    monkeypatch.setattr("runs_host_proof._slice3e_steps", one_step)

    check_slice3e(
        proof,
        {"root_uid": 0},
        tokens={},
        unrelated=None,
        real_adapter=None,
        restart_allowed=False,
    )

    names = [name for name, _, _ in proof.results]
    assert names == [
        "12: every run directory this proof made is removed",
        "10: every unit, package, Serve entry, table and endpoint is unchanged",
    ]
    # The first read saw a host nothing had been asked of; the second saw the
    # cleanup's own calls behind it.
    assert seen[0] == []
    assert "3e-cleanup-remove" in seen[1]


class RefusingHost(AnsweringHost):
    """An `AnsweringHost` whose one call `refused` fails the way a host call
    fails, and whose call `broken` raises an error no step handles."""

    def __init__(
        self, out: Path, replies: dict[str, str], *, refused: str = "", broken: str = ""
    ) -> None:
        super().__init__(out, replies)
        self.refused = refused
        self.broken = broken

    def _run(self, label: str, interpreter: str, script: str) -> str:
        if label == self.refused:
            self.scripts.append((label, script))
            raise HostError(f"{label} exited 1")
        if label == self.broken:
            self.scripts.append((label, script))
            raise OSError(f"{label} could not run")
        return super()._run(label, interpreter, script)


CLEANUP_REPLIES = {
    "3e-cleanup-rows": json.dumps({}),
    "3e-cleanup-held": json.dumps({}),
    "3e-cleanup-recorders": "[]",
    "3e-cleanup-remove": "",
    "3e-cleanup-left": json.dumps({}),
}
PRESERVED_CLAIM = (
    "10: every unit, package, Serve entry, table and endpoint is unchanged"
)


@pytest.mark.parametrize(
    ("refused", "broken"), [("3e-cleanup-remove", ""), ("", "3e-cleanup-left")]
)
def test_the_preservation_comparison_runs_after_a_cleanup_that_failed(
    refused: str, broken: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 10 after a step 12 that could not finish. A host call the cleanup
    makes can fail, and so can the code around it, and either one used to end
    the guard before step 10 read the host again, so the run lost the one claim
    that says what the cleanup left. Both are reported now: a failed host call
    as step 12's own failure, and any other error after step 10 has run."""
    host = RefusingHost(
        tmp_path / "out", CLEANUP_REPLIES, refused=refused, broken=broken
    )
    proof = Proof(host)
    seen: list[list[str]] = []

    def read_host(given: Host, label: str) -> dict[str, object]:
        seen.append(list(host.labels))
        return {"listeners": ["tcp 127.0.0.1:8786"]}

    def one_step(proof: Proof, accounts: dict[str, int], **rest: object) -> None:
        proof.created("a")

    monkeypatch.setattr("runs_host_proof._preserved", read_host)
    monkeypatch.setattr("runs_host_proof._slice3e_steps", one_step)

    def drive() -> None:
        check_slice3e(
            proof,
            {"root_uid": 0},
            tokens={},
            unrelated=None,
            real_adapter=None,
            restart_allowed=False,
        )

    if broken:
        with pytest.raises(OSError, match=broken):
            drive()
    else:
        drive()

    results = {name: verdict for name, verdict, _ in proof.results}
    assert results[PRESERVED_CLAIM] == PASS
    assert (refused or broken) in seen[1]
    if refused:
        cleanup = "12: the mode's own runs are stopped and removed ran to its end"
        assert results[cleanup] == FAIL


def test_a_blocked_check_is_neither_a_pass_nor_a_failure() -> None:
    """The verdict a missing install reaches: the run says what it could not
    prove, and `failed` stays empty so a caller cannot read it as a pass."""
    proof = Proof(Host(None, Path(tempfile.mkdtemp())))
    proof.check("a claim this host answered", True)
    proof.blocked("a claim this host could not answer", "no credential")
    assert proof.failed() == []
    assert proof.unproven() == ["a claim this host could not answer"]
    proof.check("a claim this host answered wrongly", False)
    assert proof.failed() == ["a claim this host answered wrongly"]


def test_endpoint_codes_asks_the_doors_under_this_host_tailnet_name(
    tmp_path: Path,
) -> None:
    """How the preservation comparison reads the two tailnet doors. Tailscale
    serves them under this host's own tailnet name and chooses the handler by
    the name the request carries, so a request to a bare tailnet address is
    refused before any handler sees it: measured on a serving host, where
    `curl https://ADDRESS:443/v1/agents` ends in `tlsv1 alert internal error`
    and the same request under the name answers a status. A refusal would read
    as a field nothing was read from, which fails the comparison on a host the
    mode changed nothing on, so the request carries the name and pins it to the
    address."""

    class Recorder(Host):
        def __init__(self) -> None:
            super().__init__(None, tmp_path / "out")
            self.scripts: list[str] = []

        def sh(self, label: str, script: str) -> str:
            self.scripts.append(script)
            return "401\n"

    host = Recorder()
    codes = endpoint_codes(host, "endpoints", TAILNET_HOST, TAILNET)
    assert codes == {"mcp": "401", "runs": "401"}
    assert len(host.scripts) == 2
    doors = (
        (MCP_PUBLISHED_PORT, host.scripts[0]),
        (RUN_PUBLISHED_PORT, host.scripts[1]),
    )
    for port, script in doors:
        assert f"--resolve {TAILNET_HOST}:{port}:{TAILNET[0]}" in script
        assert f"https://{TAILNET_HOST}:{port}" in script
        assert f"https://{TAILNET[0]}:" not in script
    # No name or no address is a door this host does not have, and the
    # comparison says so rather than reading a refusal as an answer.
    assert endpoint_codes(host, "endpoints", "", TAILNET) == {
        "mcp": "no-tailnet-door",
        "runs": "no-tailnet-door",
    }
    assert endpoint_codes(host, "endpoints", TAILNET_HOST, []) == {
        "mcp": "no-tailnet-door",
        "runs": "no-tailnet-door",
    }

"""The judgments inside the host proof, proved here.

`tests/runs_host_proof.py` runs only against an installed host, so nothing on
this side can run its checks. What Tier 1 can do is read the answers the host
gives and prove that each verdict can fail: a check that passes on an empty
report, or on a unit that is not running, proves nothing on the host either.
"""

import json

import pytest
from runs_host_proof import (
    EGRESS_REACHED,
    EGRESS_TARGETS,
    LOCK_TAKEN,
    LOCK_TARGET,
    PROBE_TARGETS,
    RUN_PUBLISHED_PORT,
    RUN_RESERVED_PORT,
    RUN_SERVE_TARGET,
    USERNS_REFUSED,
    USERNS_TARGET,
    WRITABLE_MOUNTS,
    WRITABLE_TARGET,
    HostError,
    egress_verdict,
    is_active,
    new_listeners,
    probe_verdict,
    serve_record_verdict,
    service_listener_verdict,
    split_cli_output,
)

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

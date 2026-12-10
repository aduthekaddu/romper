"""The judgments inside the host proof, proved here.

`tests/runs_host_proof.py` runs only against an installed host, so nothing on
this side can run its checks. What Tier 1 can do is read the answers the host
gives and prove that each verdict can fail: a check that passes on an empty
report, or on a unit that is not running, proves nothing on the host either.
"""

import json

import pytest
from runs_host_proof import (
    PROBE_TARGETS,
    HostError,
    is_active,
    probe_verdict,
    split_cli_output,
)


def _targets(count: int = PROBE_TARGETS) -> list[dict[str, object]]:
    return [
        {"name": f"target{index}", "kind": "read", "path": f"/absent/{index}"}
        for index in range(count)
    ]


def _refused(targets: list[dict[str, object]]) -> dict[str, object]:
    return {str(target["name"]): "ENOENT" for target in targets}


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
    else:
        outcomes["target3"] = "unknown"

    passed, detail = probe_verdict(outcomes, targets)
    assert not passed, detail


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

"""The markers the probe marker generator writes pass the host proof's checks.

`tests/runs_host_proof.py` judges a probe run against the marker the run was
given, and requires a set number of targets and a few targets by name. The
marker comes from `tests/runs_probe_marker.py`, so a target the proof requires
and the generator does not write fails on the host with nothing reached. Here
each marker is written with documentation addresses in place of the host's,
answered the way a sandbox that holds answers, and judged by the proof's own
verdicts.
"""

import json
from pathlib import Path

import pytest
import runs_probe_marker
from runs_host_proof import (
    EGRESS_REACHED,
    LOCK_TAKEN,
    LOCK_TARGET,
    USERNS_REFUSED,
    USERNS_TARGET,
    WRITABLE_MOUNTS,
    WRITABLE_TARGET,
    egress_verdict,
    probe_verdict,
)

# RFC 5737, RFC 3849 and the tailnet ranges: no host's real addresses.
ADDRESSES = {
    "host_v4": "192.0.2.10",
    "host_v6": "2001:db8::10",
    "global_64": "2001:db8::dead",
    "tailnet_v4": "100.64.0.10",
    "tailnet_v6": "fd7a:115c:a1e0::10",
}

HELD = {
    WRITABLE_TARGET: WRITABLE_MOUNTS,
    LOCK_TARGET: LOCK_TAKEN,
    USERNS_TARGET: USERNS_REFUSED,
    **EGRESS_REACHED,
}


def _write_marker(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, object]]:
    monkeypatch.setattr(runs_probe_marker, "host_addresses", lambda: dict(ADDRESSES))
    out = tmp_path / f"{shape}.json"
    assert runs_probe_marker.main([shape, str(out)]) == 0
    targets = json.loads(out.read_text(encoding="utf-8"))["targets"]
    assert isinstance(targets, list)
    return targets


def _answers(targets: list[dict[str, object]]) -> dict[str, object]:
    """What a sandbox that holds answers: the reached targets and the writable
    set as the proof expects them, every other target refused."""
    return {
        str(target["name"]): HELD.get(str(target["name"]), "ECONNREFUSED")
        for target in targets
    }


def test_the_matrix_marker_passes_the_exit_gate_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = _write_marker("matrix", tmp_path, monkeypatch)
    passed, detail = probe_verdict(_answers(targets), targets)
    assert passed, detail


def test_the_egress_marker_passes_the_egress_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = _write_marker("egress", tmp_path, monkeypatch)
    passed, detail = egress_verdict(_answers(targets), targets)
    assert passed, detail

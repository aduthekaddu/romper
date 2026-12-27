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
import os
import subprocess
from collections.abc import Iterator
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


@pytest.fixture(autouse=True)
def keep_umask() -> Iterator[None]:
    # The mirror is made readable to every account, whatever umask came in.
    umask = os.umask(0o077)
    yield
    os.umask(umask)


def _git(mirror: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(mirror), *arguments],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _make_mirror(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, dict[str, set[str]]]:
    """The mirror, and the files each of its branches holds."""
    monkeypatch.setattr(runs_probe_marker, "host_addresses", lambda: dict(ADDRESSES))
    mirror = tmp_path / "romper-proof" / "scratch.git"
    monkeypatch.setattr(runs_probe_marker, "MIRROR", str(mirror))
    assert runs_probe_marker.main(["mirror", shape]) == 0
    branches = _git(mirror, "for-each-ref", "--format=%(refname:lstrip=2)").split()
    return mirror, {
        branch: set(_git(mirror, "ls-tree", "--name-only", branch).split())
        for branch in branches
    }


def test_the_mirror_holds_one_branch_for_each_proof_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror, held = _make_mirror("matrix", tmp_path, monkeypatch)

    assert held == {
        "main": {"README.md"},
        "hold": {"README.md", "fixture-hold.txt"},
        "probe": {"README.md", "fixture-probe.json"},
        "gate": {
            "README.md",
            "fixture-gate.txt",
            "fixture-approval.txt",
            "fixture-flood.json",
            "fixture-usage.json",
        },
    }
    assert _git(mirror, "rev-parse", "--is-bare-repository").strip() == "true"
    assert not mirror.stat().st_mode & 0o022
    # The denial matrix asks a worker to read this very mirror's own path.
    paths = {target.get("path") for target in runs_probe_marker.MATRIX}
    assert "/srv/romper-proof/scratch.git/HEAD" in paths


def test_a_second_mirror_command_moves_only_the_probe_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exit gate and the egress check read one slug with two markers, so
    the operator runs this again between them."""

    def targets(mirror: Path) -> list[dict[str, object]]:
        shown = _git(mirror, "show", "probe:fixture-probe.json")
        return json.loads(shown)["targets"]

    mirror, held = _make_mirror("matrix", tmp_path, monkeypatch)
    assert len(targets(mirror)) == len(runs_probe_marker.MATRIX)
    trees = {name: _git(mirror, "rev-parse", f"{name}^{{tree}}") for name in held}

    _, again = _make_mirror("egress", tmp_path, monkeypatch)

    assert again == held and len(targets(mirror)) == len(runs_probe_marker.EGRESS)
    moved = {
        name
        for name in held
        if _git(mirror, "rev-parse", f"{name}^{{tree}}") != trees[name]
    }
    assert moved == {"probe"}


def test_the_fixture_accepts_every_marker_of_the_gate_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker the fixture cannot read fails the turn, and a file under
    another name is no marker at all."""
    from romper.runs import _codex_fixture as fixture

    mirror, held = _make_mirror("matrix", tmp_path, monkeypatch)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    for name in held["gate"]:
        (checkout / name).write_text(_git(mirror, "show", f"gate:{name}"))
    monkeypatch.chdir(checkout)

    assert fixture.GATE_MARKER_FILE in held["gate"]
    assert fixture.HOLD_MARKER_FILE in held["hold"]
    assert fixture.PROBE_MARKER_FILE in held["probe"]
    approvals = fixture._approval_plan()
    assert approvals is not None and approvals["when"] == "in-turn"
    flood = fixture._flood_plan()
    assert flood is not None and flood["items"] and flood["command_output_bytes"]
    usage = fixture._usage_plan()
    assert usage is not None and usage["steps"]


def test_the_driver_releases_a_turn_by_the_name_the_fixture_looks_for() -> None:
    import runs_smoke

    from romper.runs import _codex_fixture as fixture

    assert runs_smoke.GATE_RELEASE == fixture.GATE_RELEASE_FILE


@pytest.mark.parametrize(
    "held",
    [
        "a repository",
        "a link",
        "a link to a mirror",
        "a linked folder",
        "in its place",
        "in its very folder",
    ],
)
def test_the_mirror_never_takes_the_place_of_something_it_did_not_make(
    held: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It runs as root and replaces every branch, so a repository that is
    already there has to be one it made."""
    theirs = tmp_path / "theirs" / "scratch.git"
    theirs.mkdir(parents=True)
    _git(theirs, "init", "--quiet", "--bare")
    before = sorted(str(path) for path in theirs.rglob("*"))
    folder = tmp_path / "romper-proof"
    if held == "a linked folder":
        folder.symlink_to(theirs.parent)
    elif held.startswith("in its"):
        # The mirror was made here once, then removed for another repository. A
        # file system may give the new folder the number of the old one.
        mirror, _ = _make_mirror("matrix", tmp_path, monkeypatch)
        old = tmp_path / "old.git"
        if held == "in its place":
            mirror.rename(old)
            theirs.rename(mirror)
        else:
            old.mkdir()
            for part in list(mirror.iterdir()):
                part.rename(old / part.name)
            for part in list(theirs.iterdir()):
                part.rename(mirror / part.name)
        theirs = mirror
        before = sorted(str(path) for path in theirs.rglob("*"))
    elif held == "a link to a mirror":
        mirror, _ = _make_mirror("matrix", tmp_path, monkeypatch)
        theirs = tmp_path / "elsewhere.git"
        mirror.rename(theirs)
        mirror.symlink_to(theirs)
        before = sorted(str(path) for path in theirs.rglob("*"))
    else:
        folder.mkdir()
        if held == "a link":
            (folder / "scratch.git").symlink_to(theirs)
        else:
            theirs.rename(folder / "scratch.git")
            theirs = folder / "scratch.git"
            before = sorted(str(path) for path in theirs.rglob("*"))

    with pytest.raises(SystemExit, match="did not make"):
        _make_mirror("matrix", tmp_path, monkeypatch)

    assert sorted(str(path) for path in theirs.rglob("*")) == before


def test_the_mirror_made_before_is_brought_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_mirror("matrix", tmp_path, monkeypatch)
    mirror, _ = _make_mirror("egress", tmp_path, monkeypatch)
    probe = json.loads(_git(mirror, "show", "probe:fixture-probe.json"))
    assert len(probe["targets"]) == len(runs_probe_marker.SHAPES["egress"])


def test_the_run_service_takes_the_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service refuses a repository whose settings it does not know, so
    nothing of this script's own may sit in there."""
    from romper.runs.layout import RunsLayout
    from romper.runs.worktree import resolve_source_repo

    tmp_path.chmod(0o700)
    mirror, _ = _make_mirror("matrix", tmp_path, monkeypatch)

    _, revision = resolve_source_repo(
        RunsLayout.local(tmp_path), mirror, "refs/heads/gate"
    )

    assert revision == _git(mirror, "rev-parse", "gate").strip()

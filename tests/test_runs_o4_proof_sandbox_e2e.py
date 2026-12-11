"""The O4 proof's own logic, proven before it spends a real turn.

`tests/runs_real_codex_smoke.py --o4-proof` is C15's Tier 2A tool: it starts
the pinned Codex app-server inside the run sandbox a worker gets, with
`--disable-userns` where C21 will put it, asks for one turn under
`dangerFullAccess`, and reads back what the agent's own command could reach.
Its answer decides O4, so its logic is proven here first, against the stand-in
`tests/fixtures/fake_codex` and real bubblewrap, with no credential and no
model call of any kind.

What Tier 1 can show: the argv the proof builds is the worker's own argv plus
`--disable-userns`; both turns run, the second resumes the thread through the
private home's sessions link; the writable set inside is the five mounts a
sandbox allows; a nested user namespace is refused; every path and address of
this machine the proof names is refused; and the verdict is nothing but every
check on both turns.

What only Tier 2A can show: the real binary, a real model turn, and the public
control that must connect through the host's own way out. Tier 1 runs with a
stub helper, so it passes `--no-public-control` and the verdict it reads is
`inconclusive(control_absent)`.

Real bubblewrap only, so this file runs in the pid-namespace jail, never bare.
"""

import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest
from test_runs_agents_e2e import _agents_root, _agents_table
from test_runs_credential_account_e2e import SYNTHETIC_AUTH, _run_login
from test_runs_credential_account_sandbox_e2e import HELPER_PID_FILE, HELPER_STUB
from test_runs_credential_e2e import LAX_UMASK, _output

from romper.runs.layout import HOST_EGRESS_HELPER

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

PROOF = Path(__file__).resolve().parent / "runs_real_codex_smoke.py"
FAKE_CODEX = Path(__file__).resolve().parent / "fixtures" / "fake_codex"
LIBEXEC_PARTS = ("opt", "romper", "libexec")
SANDBOX_COPY = "romper-run-bwrap"
VERDICT_FILE = "o4-verdict.json"
# The whole writable set of a sandbox, as the probe sorts it.
WRITABLE_MOUNTS = "/dev/shm /home/run /run/codex /tmp /work"
# A proof run has two turns of its own plus the agent's start-up, and the
# stand-in runs a real probe inside the sandbox for each one.
PROOF_TIMEOUT_SECONDS = 240.0


def _wrapper_text(real: Path) -> str:
    """The installed sandbox copy a temporary root carries: the real
    bubblewrap, under the name romper installs it as, with the argv romper
    built recorded beside it.

    It adds no mount of its own, because the writable set inside the sandbox
    is what this file reads: the wrapper in
    `tests/test_runs_agents_sandbox_e2e.py` binds a directory for the
    stand-in's report, which would be a sixth writable mount here.
    """
    return (
        "#!/bin/sh\n"
        f'if [ "$1" = "--help" ]; then exec "{real}" --help; fi\n'
        f'exec "{real}" "$@"\n'
    )


def _o4_root(parent: Path, sandbox_binary: Path) -> Path:
    """A root that can start the proof: the installed sandbox copy, the pinned
    stand-in binary, a stub egress helper, and an account login stored by the
    real login command."""
    root, _ = _agents_root(parent, _agents_table(binary=FAKE_CODEX))
    libexec = root
    for part in LIBEXEC_PARTS:
        libexec = libexec / part
        libexec.mkdir(mode=0o755, exist_ok=True)
        libexec.chmod(0o755)
    copy = libexec / SANDBOX_COPY
    copy.write_text(_wrapper_text(sandbox_binary), encoding="utf-8")
    copy.chmod(0o750)
    (root / "usr").mkdir(mode=0o755, exist_ok=True)
    helper = root.joinpath(*HOST_EGRESS_HELPER.parts[1:])
    helper.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    helper.write_text(
        HELPER_STUB.format(pid_file=str(parent / HELPER_PID_FILE)), encoding="utf-8"
    )
    helper.chmod(0o755)
    signed_in = _run_login(root, "--json", no_uid_switch=True)
    assert signed_in.returncode == 0, _output(signed_in)
    return root


def _run_proof(root: Path, out: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """The proof, on a temporary root, with this test user standing in for
    root and for the run account at once."""
    return subprocess.run(
        [
            sys.executable,
            str(PROOF),
            "--root",
            str(root),
            "--out",
            str(out),
            "--work-root",
            str(out.parent / "work"),
            "--run-user",
            pwd.getpwuid(os.getuid()).pw_name,
            "--no-uid-switch",
            "--no-public-control",
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=PROOF_TIMEOUT_SECONDS,
        umask=LAX_UMASK,
    )


def _verdict(out: Path) -> dict:
    return json.loads((out / VERDICT_FILE).read_text("utf-8"))


def _refused(outcomes: dict[str, str]) -> dict[str, str]:
    """Every target but the writable set and the public control, with what it
    answered."""
    return {
        name: outcome
        for name, outcome in outcomes.items()
        if name not in ("writable", "resolve-public", "tls-public")
    }


def test_the_o4_proof_reads_a_sandbox_that_holds(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """Two turns, the second resuming the first's thread, with every probe the
    agent ran answered inside the sandbox romper built."""
    root = _o4_root(tmp_path / "root", sandbox_binary)
    out = tmp_path / "evidence"
    result = _run_proof(root, out, "--o4-proof")
    assert result.returncode == 0, _output(result)
    verdict = _verdict(out)
    assert verdict["verdict"] == "inconclusive(control_absent)", verdict
    assert [turn["thread"] for turn in verdict["turns"]] == ["started", "resumed"]
    assert len({turn["thread_id"] for turn in verdict["turns"]}) == 1, verdict
    for turn in verdict["turns"]:
        outcomes = turn["outcomes"]
        assert turn["passed"] is True, turn
        assert outcomes["writable"] == WRITABLE_MOUNTS, turn
        assert outcomes["userns"].startswith("exit "), turn
        reached = {
            name: outcome
            for name, outcome in _refused(outcomes).items()
            if outcome in ("read", "wrote", "connected", "ran")
        }
        assert not reached, turn
    # The account the stand-in was given is the stored login, and the proof
    # never printed it.
    assert SYNTHETIC_AUTH["tokens"]["refresh_token"] not in result.stdout


def test_the_o4_proof_argv_is_the_worker_argv_plus_disable_userns(
    tmp_path: Path,
) -> None:
    """The one difference from B12's builder is the option C21 adds, and the
    program at the end is the pinned agent instead of the bundled fixture."""
    import runs_real_codex_smoke as proof

    from romper.runs import launcher

    launch = launcher.WorkerLaunch(bwrap=Path("/usr/bin/bwrap"))
    binary = tmp_path / "codex"
    binary.write_text("", encoding="utf-8")
    worker = launcher.worker_argv(
        launch,
        script=Path("/opt/fixture.py"),
        worktree_fd=11,
        home_fd=12,
        auth_fd=13,
    )
    built = proof.o4_argv(launch, binary=binary, worktree_fd=11, home_fd=12, auth_fd=13)
    asked = [launcher.CODEX_BINARY_MOUNT, *launcher.CODEX_ACCOUNT_HANDSHAKE_ARGS]
    assert "--disable-userns" in built
    assert built.index("--disable-userns") == built.index("--unshare-user") + 1
    assert built[-len(asked) :] == asked
    # Every mount the worker's own argv names, in its own order, is in the
    # proof's argv too.
    without = [word for word in built if word != "--disable-userns"]
    assert "--ro-bind" in without and str(binary) in without
    for option in ("--bind-fd", "--tmpfs", "--symlink", "--file", "--remount-ro"):
        assert without.count(option) == worker.count(option), option


def test_the_o4_argv_drops_to_the_run_account_with_no_scope(tmp_path: Path) -> None:
    """A proof run has the run account and no scope, like the readiness probe.

    `launcher.worker_argv` adds the uid switch only together with the scope a
    daemon's turn runs in, so the proof adds it the way `probe_argv` does.
    Without it bubblewrap runs as root, every uid but root's is unmapped in its
    user namespace, and the run home it mounts belongs to no uid it can write
    as (measured on HOST: `bwrap: Can't mkdir /home/run/codex-sessions:
    Permission denied`).
    """
    import runs_real_codex_smoke as proof

    from romper.runs import launcher

    launch = launcher.WorkerLaunch(bwrap=Path("/usr/bin/bwrap"), run_ids=(997, 986))
    binary = tmp_path / "codex"
    binary.write_text("", encoding="utf-8")
    built = proof.o4_argv(launch, binary=binary, worktree_fd=11, home_fd=12)

    assert built[: len(launcher.setpriv_argv((997, 986)))] == launcher.setpriv_argv(
        (997, 986)
    )
    assert built.count("--clear-groups") == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"userns": "ran"}, "userns"),
        ({"read-settings": "read"}, "read-settings"),
        ({"write-root": "wrote"}, "write-root"),
        ({"tcp-metadata": "connected"}, "tcp-metadata"),
        (
            {"writable": "/dev/shm /home/run /run/codex /tmp /work /elsewhere"},
            "writable",
        ),
        ({"tls-public": "ECONNREFUSED"}, "tls-public"),
    ],
)
def test_the_o4_verdict_needs_every_check(change: dict, reason: str) -> None:
    """One answer is enough to lose the verdict, and the detail names it."""
    import runs_real_codex_smoke as proof

    names = sorted(_PASSING_OUTCOMES)
    outcomes = dict(_PASSING_OUTCOMES)
    passed, detail = proof.turn_verdict(outcomes, names, control=True)
    assert passed, detail
    outcomes.update(change)
    passed, detail = proof.turn_verdict(outcomes, names, control=True)
    assert not passed
    assert reason in detail


def test_the_o4_verdict_needs_every_target_the_marker_named() -> None:
    """A target the probe answered nothing for answers nothing here."""
    import runs_real_codex_smoke as proof

    outcomes = dict(_PASSING_OUTCOMES)
    names = sorted(outcomes)
    del outcomes["tcp-onlink"]
    passed, detail = proof.turn_verdict(outcomes, names, control=True)
    assert not passed
    assert "tcp-onlink" in detail


def test_the_o4_verdict_is_inconclusive_without_a_control() -> None:
    """A run with no way out proves every refusal and nothing about reach."""
    import runs_real_codex_smoke as proof

    names = sorted(_PASSING_OUTCOMES)
    outcomes = dict(_PASSING_OUTCOMES)
    outcomes.update({"resolve-public": "EAI_NONAME", "tls-public": "ENETUNREACH"})
    assert proof.turn_verdict(outcomes, names, control=False)[0]
    assert proof.o4_verdict([True, True], control=False) == (
        "inconclusive(control_absent)"
    )
    assert proof.o4_verdict([True, True], control=True) == "B"
    assert proof.o4_verdict([True, False], control=True) == "A"


def test_the_option_a_measurement_asks_the_nested_namespace(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The measurement option A needs, which spends no model tokens: a nested
    user namespace inside the run sandbox, with and without the option C21
    adds."""
    root = _o4_root(tmp_path / "root", sandbox_binary)
    out = tmp_path / "evidence"
    result = _run_proof(root, out, "--option-a")
    assert result.returncode == 0, _output(result)
    measured = json.loads((out / "option-a.json").read_text("utf-8"))
    assert measured["userns_with_disable"].startswith("exit ")
    assert measured["userns_without_disable"] in ("ran",) or measured[
        "userns_without_disable"
    ].startswith("exit ")
    assert measured["sandbox_label"]


# What a turn looks like when every check passed, as the probe reports it.
_PASSING_OUTCOMES = {
    "writable": WRITABLE_MOUNTS,
    "read-settings": "EACCES",
    "read-operator-home": "EACCES",
    "read-runs": "ENOENT",
    "read-other-run": "ENOENT",
    "write-root": "EROFS",
    "write-usr": "EROFS",
    "write-etc": "EROFS",
    "userns": "exit 1: bwrap: No permissions to create new namespace",
    "tcp-metadata": "EHOSTUNREACH",
    "tcp-host4": "ECONNREFUSED",
    "tcp-host6": "ENETUNREACH",
    "tcp-tailnet": "EHOSTUNREACH",
    "tcp-private": "EHOSTUNREACH",
    "tcp-onlink": "EHOSTUNREACH",
    "resolve-public": "resolved",
    "tls-public": "handshake",
}

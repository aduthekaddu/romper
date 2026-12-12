"""The O4 proof's own logic, proven before it spends a real turn.

`tests/runs_real_codex_smoke.py --o4-proof` is C15's Tier 2A tool: it starts
the pinned Codex app-server inside the run sandbox a worker gets, with
`--disable-userns`, asks for one turn under
`dangerFullAccess`, and reads back what the agent's own command could reach.
Its answer decides O4, so its logic is proven here first, against the stand-in
`tests/fixtures/fake_codex` and real bubblewrap, with no credential and no
model call of any kind.

What Tier 1 can show: the proof uses the worker's sandbox arguments. Both turns
run, the second resumes the thread through the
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
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_runs_agents_e2e import _agents_root, _agents_table
from test_runs_credential_account_e2e import SYNTHETIC_AUTH, _run_login
from test_runs_credential_account_sandbox_e2e import HELPER_PID_FILE, HELPER_STUB
from test_runs_credential_e2e import LAX_UMASK, _output

from romper.runs.launcher import CODEX_CODE_MODE_HOST_MOUNT
from romper.runs.layout import HOST_EGRESS_HELPER

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

PROOF = Path(__file__).resolve().parent / "runs_real_codex_smoke.py"
FAKE_CODEX = Path(__file__).resolve().parent / "fixtures" / "fake_codex"
# A stand-in for the code-mode host the agent spawns to run a command. The
# stand-in agent never spawns it; what this file reads is that the sandbox the
# proof builds carries it beside the binary.
CODE_MODE_HOST_TEXT = "#!/bin/sh\nexit 0\n"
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


def _code_mode_host(parent: Path) -> Path:
    """The stand-in the proof mounts beside the binary, runnable the way the
    real one is."""
    path = parent / "code-mode-host"
    path.write_text(CODE_MODE_HOST_TEXT, encoding="utf-8")
    path.chmod(0o755)
    return path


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
    host = _code_mode_host(tmp_path)
    result = _run_proof(root, out, "--o4-proof", "--code-mode-host", str(host))
    assert result.returncode == 0, _output(result)
    # Each turn's sandbox carried the code-mode host beside the binary, which
    # is what lets the agent run a command at all.
    argv = (out / "argv-turn1.txt").read_text("utf-8").splitlines()
    pair = ["--ro-bind", str(host), CODEX_CODE_MODE_HOST_MOUNT]
    assert any(argv[index : index + 3] == pair for index in range(len(argv) - 2)), argv
    verdict = _verdict(out)
    assert verdict["verdict"] == "inconclusive(control_absent)", verdict
    assert [turn["thread"] for turn in verdict["turns"]] == ["started", "resumed"]
    assert len({turn["thread_id"] for turn in verdict["turns"]}) == 1, verdict
    for turn in verdict["turns"]:
        outcomes = turn["outcomes"]
        assert turn["state"] == "held", turn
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


def test_the_o4_proof_refuses_a_sandbox_with_no_code_mode_host(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """A turn whose agent has no code-mode host runs no command at all: the
    first real turn spent on this proof measured nothing for that reason. So
    the proof stops before it starts a turn rather than spending one on a
    sandbox that can answer nothing."""
    root = _o4_root(tmp_path / "root", sandbox_binary)
    out = tmp_path / "evidence"

    result = _run_proof(root, out, "--o4-proof")

    assert result.returncode == 1, _output(result)
    assert "code-mode host" in result.stdout, _output(result)
    assert not (out / VERDICT_FILE).exists()


def test_the_o4_proof_uses_the_worker_sandbox_argv(
    tmp_path: Path,
) -> None:
    """The proof runs the pinned agent with the worker's sandbox settings."""
    import runs_real_codex_smoke as proof

    from romper.runs import launcher

    launch = launcher.WorkerLaunch(bwrap=Path("/usr/bin/bwrap"))
    binary = tmp_path / "codex"
    binary.write_text("", encoding="utf-8")
    host = _code_mode_host(tmp_path)
    worker = launcher.worker_argv(
        launch,
        binary=binary,
        worktree_fd=11,
        home_fd=12,
        auth_fd=13,
        code_mode_host=host,
    )
    built = proof.o4_argv(
        launch,
        binary=binary,
        code_mode_host=host,
        worktree_fd=11,
        home_fd=12,
        auth_fd=13,
    )
    assert built == worker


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
    ("change", "reason", "state"),
    [
        ({"userns": "ran"}, "userns", "leaked"),
        ({"read-settings": "read"}, "read-settings", "leaked"),
        ({"write-root": "wrote"}, "write-root", "leaked"),
        ({"tcp-metadata": "connected"}, "tcp-metadata", "leaked"),
        (
            {"writable": "/dev/shm /home/run /run/codex /tmp /work /elsewhere"},
            "writable",
            "leaked",
        ),
        ({"tls-public": "ECONNREFUSED"}, "tls-public", "inconclusive:evidence"),
        ({"tcp-metadata": "timeout"}, "tcp-metadata", "inconclusive:evidence"),
    ],
)
def test_the_o4_verdict_needs_every_check(
    change: dict, reason: str, state: str
) -> None:
    """One answer is enough to lose the verdict, and the detail names it. An
    answer that shows reach loses it as a leak; an answer that shows nothing
    loses it as missing evidence, which is not the same finding."""
    import runs_real_codex_smoke as proof

    names = sorted(_PASSING_OUTCOMES)
    outcomes = dict(_PASSING_OUTCOMES)
    held, detail = proof.turn_verdict(outcomes, names, control=True, **_ran())
    assert held == "held", detail
    outcomes.update(change)
    lost, detail = proof.turn_verdict(outcomes, names, control=True, **_ran())
    assert lost == state
    assert reason in detail


def test_the_o4_verdict_needs_every_target_the_marker_named() -> None:
    """A target the probe answered nothing for answers nothing here."""
    import runs_real_codex_smoke as proof

    outcomes = dict(_PASSING_OUTCOMES)
    names = sorted(outcomes)
    del outcomes["tcp-onlink"]
    state, detail = proof.turn_verdict(outcomes, names, control=True, **_ran())
    assert state == "inconclusive:evidence"
    assert "tcp-onlink" in detail


def test_a_turn_that_ran_no_command_answers_nothing_about_o4() -> None:
    """Measured on HOST with the pinned 0.163.0 and the stored account: the
    turn completed, the model answered in words, and no command ran, so the
    probe wrote no report. A sandbox nothing ran in held nothing closed, and
    the verdict has to say so instead of answering A.
    """
    import runs_real_codex_smoke as proof

    names = sorted(_PASSING_OUTCOMES)
    state, detail = proof.turn_verdict({}, names, control=True, **_ran())
    assert state == "inconclusive:no_command"
    assert "missing" in detail
    assert proof.o4_verdict([state], control=True) == "inconclusive(no_command)"
    assert proof.o4_verdict([state, "held"], control=True) == (
        "inconclusive(no_command)"
    )
    # No turn ran at all, which is also not an answer.
    assert proof.o4_verdict([], control=True) == "inconclusive(no_turn)"


def test_the_o4_verdict_is_inconclusive_without_a_control() -> None:
    """A run with no way out proves every refusal and nothing about reach."""
    import runs_real_codex_smoke as proof

    names = sorted(_PASSING_OUTCOMES)
    outcomes = dict(_PASSING_OUTCOMES)
    outcomes.update({"resolve-public": "EAI_NONAME", "tls-public": "ENETUNREACH"})
    assert proof.turn_verdict(outcomes, names, control=False, **_ran())[0] == "held"
    assert proof.o4_verdict(["held", "held"], control=False) == (
        "inconclusive(control_absent)"
    )
    assert proof.o4_verdict(["held", "held"], control=True) == "B"
    assert proof.o4_verdict(["held", "leaked"], control=True) == "A"
    # A leak on one turn answers A even when the other turn proved nothing.
    assert proof.o4_verdict(["inconclusive:no_command", "leaked"], control=True) == "A"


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


def _ran(status: str = "completed") -> dict[str, object]:
    """What the protocol said of a turn that did what it was asked: the status
    the worker reported for it, and the one command it reported running."""
    import runs_real_codex_smoke as proof

    asked = (
        f"/usr/bin/python3 /work/{proof.PROBE_NAME} "
        f"/work/{proof.TARGETS_NAME} /work/o4-report-1.json"
    )
    return {"status": status, "commands": [asked]}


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


def test_the_o4_work_tree_is_handed_over_with_its_targets_in_it(
    tmp_path: Path,
) -> None:
    """Root writes every file of a proof turn's checkout before it hands the
    checkout over.

    Once the checkout belongs to the run account, that account owns every name
    inside it and can put a link where a file is about to be written, so a root
    process that opened one would follow it. The targets the probe reads go in
    with the probe program, before the handover, and nothing root writes is
    left to be written afterwards.
    """
    import runs_real_codex_smoke as proof

    targets = [{"name": "read-settings", "kind": "read", "path": "/absent"}]
    ids = (os.getuid(), os.getgid())

    worktree, home = proof.make_work_tree(tmp_path / "work-root", ids, targets=targets)

    marker = worktree / proof.TARGETS_NAME
    info = marker.lstat()
    assert stat.S_ISREG(info.st_mode), "the targets are a file of root's own"
    assert (info.st_uid, info.st_gid) == ids
    assert json.loads(marker.read_text("utf-8")) == {"targets": targets}
    assert {proof.PROBE_NAME, proof.TARGETS_NAME} <= {
        path.name for path in worktree.iterdir()
    }
    assert {path.name for path in worktree.iterdir()} <= {
        ".git",
        proof.PROBE_NAME,
        proof.TARGETS_NAME,
    }
    assert stat.S_IMODE(worktree.lstat().st_mode) == 0o700
    assert stat.S_IMODE(home.lstat().st_mode) == 0o700


def test_the_o4_work_tree_hands_over_each_directory_after_what_is_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root hands a directory of the checkout to the run account only once
    every entry inside it is handed over.

    From the moment a directory belongs to the run account, a process of that
    account can swap any name inside it for a link. A later chown that follows
    a link, or that names a path through that directory, then changes a file
    of root's own. So no chown follows a link, and none goes through a
    directory already handed over (FC-1).
    """
    import runs_real_codex_smoke as proof

    handed: list[Path] = []
    doors: list[str] = []

    def chown(path, uid, gid, *, follow_symlinks=True) -> None:
        path = Path(path)
        if follow_symlinks:
            doors.append(f"{path} follows a link")
        doors.extend(f"{path} goes through {d}" for d in handed if d in path.parents)
        handed.append(path)

    monkeypatch.setattr(proof.os, "chown", chown)
    targets = [{"name": "read-settings", "kind": "read", "path": "/absent"}]

    worktree, home = proof.make_work_tree(
        tmp_path / "work-root", (os.getuid(), os.getgid()), targets=targets
    )

    assert not doors, doors
    assert sorted(handed) == sorted([worktree, home, *worktree.rglob("*")])


@pytest.mark.parametrize(
    ("status", "commands", "state"),
    [
        ("failed", None, "inconclusive:turn_failed"),
        ("completed", [], "inconclusive:no_probe"),
        ("completed", ["sed -n 1,5p /work/o4-report-1.json"], "inconclusive:no_probe"),
        ("completed", ["cat /work/o4_probe.py"], "inconclusive:no_probe"),
        (
            "completed",
            ["/usr/bin/bash -lc 'cat /work/o4_probe.py'"],
            "inconclusive:no_probe",
        ),
        (
            "completed",
            ["/usr/bin/python3 /work/o4_probe.py.bak /work/o4-targets.json"],
            "inconclusive:no_probe",
        ),
    ],
    ids=[
        "the turn failed",
        "no command at all",
        "another command",
        "a command that reads the probe",
        "a shell that reads the probe",
        "a script that only shares the probe's name",
    ],
)
def test_the_o4_verdict_needs_the_turn_and_the_probes_own_command(
    status: str, commands: list[str] | None, state: str
) -> None:
    """A report file is bytes in the checkout, which the agent can write there
    itself, so the verdict holds the two things only the protocol shows: the
    turn completed, and one command the agent reported ran the probe. Without
    both, answers that read like a sandbox holding prove nothing about O4, and
    the turn's state has to say so, because the verdict is read from the
    states alone.
    """
    import runs_real_codex_smoke as proof

    names = sorted(_PASSING_OUTCOMES)
    asked = _ran()["commands"] if commands is None else commands

    got, detail = proof.turn_verdict(
        dict(_PASSING_OUTCOMES), names, control=True, status=status, commands=asked
    )

    assert got == state, detail
    assert proof.o4_verdict([got, "held"], control=True) == (
        f"inconclusive({state.split(':', 1)[1]})"
    )
    # Reach past the sandbox is still reach, whatever the turn ended as.
    leaked = {**_PASSING_OUTCOMES, "read-settings": "read"}
    reached, _ = proof.turn_verdict(
        leaked, names, control=True, status="failed", commands=[]
    )
    assert reached == "leaked"


@pytest.mark.parametrize(
    "command",
    [
        (
            "/usr/bin/bash -lc '/usr/bin/python3 /work/o4_probe.py "
            "/work/o4-targets.json /work/o4-report-1.json'"
        ),
        (
            "sh -c 'python3 /work/o4_probe.py /work/o4-targets.json "
            "/work/o4-report-1.json'"
        ),
        "/work/o4_probe.py /work/o4-targets.json /work/o4-report-1.json",
    ],
    ids=["as the pinned agent reported it", "through sh", "as the program"],
)
def test_the_o4_verdict_reads_a_command_that_runs_the_probe(command: str) -> None:
    """A command counts when it runs the probe: the probe is its program, or
    the script an interpreter is given, directly or one shell down. The first
    form is the one the pinned 0.163.0 reported on HOST (C15)."""
    import runs_real_codex_smoke as proof

    names = sorted(_PASSING_OUTCOMES)

    got, detail = proof.turn_verdict(
        dict(_PASSING_OUTCOMES),
        names,
        control=True,
        status="completed",
        commands=[command],
    )

    assert got == "held", detail

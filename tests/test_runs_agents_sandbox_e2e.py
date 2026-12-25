"""The readiness handshake: the pinned Codex binary, inside the run sandbox.

`romper run agents` runs the binary a host pins, inside the same bubblewrap
sandbox a worker gets, and asks it to take the stored API key. These tests
drive that through the real CLI in host mode on a temporary root, with this
test user standing in for root and for the run account, and read back what the
sandbox gave the binary: its argv, its Codex home, the network it could see and
the core limit it inherited.

The stand-in `tests/fixtures/fake_codex` is what the root pins, with its own
digest. The sandbox romper builds mounts nothing of the host that a process
inside it can write, so the stand-in has no way to report what it saw: the
bubblewrap these tests install is a wrapper that records the argv romper built
and binds one directory the stand-in writes its report into. Everything the
report is read for is what romper's own argv put there.

Real bubblewrap only, so this file runs in the pid-namespace jail, never bare.
"""

import hashlib
import json
import stat
import subprocess
import time
from pathlib import Path

import pytest
from test_runs_agents_e2e import (
    CODE_MODE_HOST_BYTES,
    FAKE_CODEX,
    REPORT_FILE,
    _agents_root,
    _agents_table,
    _install_catalog,
    _report,
    _run_agents,
)
from test_runs_credential_e2e import (
    CLI_TIMEOUT_SECONDS,
    LAX_UMASK,
    SYNTHETIC_KEY,
    _credential_command,
    _host_command,
    _output,
    _run_credential,
)

from romper.runs.launcher import (
    CODEX_BINARY_MOUNT,
    CODEX_CODE_MODE_HOST,
    CODEX_CODE_MODE_HOST_MOUNT,
    CODEX_HANDSHAKE_ARGS,
)

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

# Where the wrapper binds the directory the stand-in reports into.
PROBE_LOG_MOUNT = "/romper-probe-log"
LIBEXEC_PARTS = ("opt", "romper", "libexec")
SANDBOX_COPY = "romper-run-bwrap"
HOLD_MARKER = "hold-before-login"
HELD_MARKER = "held"
RELEASE_MARKER = "release"
FAIL_READ_MARKER = "fail-account-read"
BAD_JSONRPC_MARKER = "bad-jsonrpc"
THIN_READ_MARKER = "thin-account-read"
HOLD_WAIT_SECONDS = 30.0
POLL_SECONDS = 0.02
# Long enough that a `clear` which does not wait for the hand-off finishes
# inside it on this host, short enough for a test to spend.
CLEAR_WAIT_SECONDS = 1.0


def _wrapper_text(real: Path, log: Path) -> str:
    return (
        "#!/bin/sh\n"
        f'printf %s\\\\n "$@" > "{log}/argv-$$.txt"\n'
        f'if [ "$1" = "--help" ]; then exec "{real}" --help; fi\n'
        f'exec "{real}" --bind "{log}" "{PROBE_LOG_MOUNT}" "$@"\n'
    )


def _probe_root(
    parent: Path,
    sandbox_binary: Path,
    *,
    binary: Path = FAKE_CODEX,
    binary_sha256: str | None = None,
    key: str | None = SYNTHETIC_KEY,
    agents: str | None = None,
) -> tuple[Path, Path]:
    """A root that can start a handshake: the installed sandbox copy, the
    pinned stand-in binary, and a stored API key."""
    root, _ = _agents_root(
        parent,
        agents
        if agents is not None
        else _agents_table(binary=binary, binary_sha256=binary_sha256),
    )
    log = parent / "probe-log"
    log.mkdir()
    libexec = root
    for part in LIBEXEC_PARTS:
        libexec = libexec / part
        libexec.mkdir(mode=0o755, exist_ok=True)
        libexec.chmod(0o755)
    copy = libexec / SANDBOX_COPY
    copy.write_text(_wrapper_text(sandbox_binary, log), encoding="utf-8")
    copy.chmod(0o750)
    # The one host directory a worker's sandbox mounts, as the launch checks
    # it for sockets before anything starts.
    (root / "usr").mkdir(mode=0o755, exist_ok=True)
    if key is not None:
        stored = _run_credential(root, "set", "codex", stdin=f"{key}\n")
        assert stored.returncode == 0, _output(stored)
    return root, log


def _reports(log: Path) -> list[dict]:
    path = log / REPORT_FILE
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def _argv_logs(log: Path) -> list[list[str]]:
    """Every argv the wrapper was called with, in the order it was called."""
    return [
        path.read_text("utf-8").splitlines()
        for path in sorted(
            log.glob("argv-*.txt"), key=lambda path: path.stat().st_mtime
        )
    ]


def _probe_argv(log: Path) -> list[str]:
    built = [argv for argv in _argv_logs(log) if argv != ["--help"]]
    assert len(built) == 1, built
    return built[0]


def _holds(argv: list[str], part: list[str]) -> bool:
    """Whether one argv holds these words, in this order, next to each other.
    A mount is its option and its two paths together, so the three are read as
    one."""
    return any(
        argv[index : index + len(part)] == part
        for index in range(len(argv) - len(part) + 1)
    )


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    """What the host's own directories hold, so a probe that leaves anything
    behind is seen."""
    found: dict[str, tuple[int, int]] = {}
    for part in ("var", "etc", "run", "opt"):
        for path in sorted((root / part).rglob("*")):
            info = path.lstat()
            found[str(path.relative_to(root))] = (
                stat.S_IFMT(info.st_mode),
                info.st_size,
            )
    return found


def _wait_for(path: Path, seconds: float = HOLD_WAIT_SECONDS) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(POLL_SECONDS)


def test_agents_reports_codex_handshake_through_the_sandbox(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The probe runs the pinned binary inside the sandbox, hands it the
    stored key over its stdin and reads the account back. Everything it is
    given is what the plan's handshake asks for, and the only thing left when
    it ends is the report the stand-in wrote outside the sandbox."""
    root, log = _probe_root(tmp_path, sandbox_binary)
    before = _tree(root)

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    report = _report(result)
    # The handshake passed, so the worker is ready and the handshake is the
    # last of the checks this report verified.
    assert report["reasons"] == [], _output(result)
    assert report["status"] == "ready"
    assert report["credential"] == "api_key"
    assert report["verified"] == [
        "worker",
        "transport",
        "sandbox",
        "binary",
        "digest",
        "credential",
        "egress",
        "handshake",
    ], _output(result)

    seen = _reports(log)
    assert len(seen) == 1, seen
    world = seen[0]
    # It ran the pinned binary with the ephemeral store, and nothing else.
    assert world["argv"][0] == "/opt/codex/codex"
    assert world["argv"][1:] == list(CODEX_HANDSHAKE_ARGS)
    assert world["settings"]["cli_auth_credentials_store"] == "ephemeral"
    # Its Codex home is the sandbox's own tmpfs, with the sessions link in it.
    assert world["env"]["CODEX_HOME"] == "/run/codex"
    assert world["env"]["CODEX_SQLITE_HOME"] == "/home/run/codex-state"
    assert world["env"]["HOME"] == "/home/run"
    assert world["codex_home_entries"] == ["sessions"]
    assert sorted(world["env_names"]) == [
        "CODEX_HOME",
        "CODEX_SQLITE_HOME",
        "HOME",
        "LC_ALL",
        "PATH",
        # bubblewrap sets the working directory it was given.
        "PWD",
        "TMPDIR",
    ]
    # One network namespace of its own, with nothing in it but loopback.
    assert world["interfaces"] == ["lo"]
    assert world["no_new_privs"] == "1"
    # It took the key, which reached it over its stdin and in no argv.
    frames = [frame["method"] for frame in world["frames"]]
    assert frames == [
        "initialize",
        "initialized",
        "account/login/start",
        "account/read",
    ]
    login = world["frames"][2]
    assert login["login_type"] == "apiKey"
    assert login["param_names"] == ["apiKey", "type"]
    assert (
        login["key_sha256"] == hashlib.sha256(SYNTHETIC_KEY.encode("utf-8")).hexdigest()
    )
    argv = _probe_argv(log)
    assert SYNTHETIC_KEY not in "\n".join(argv)
    assert "--unshare-net" in argv and "--die-with-parent" in argv
    assert argv[argv.index("--tmpfs") : argv.index("--tmpfs") + 2] == [
        "--tmpfs",
        "/dev/shm",
    ]
    assert "/home/run" in argv and "--remount-ro" in argv
    # No run directory and no way out: nothing of the host is mounted from a
    # descriptor, and no resolver file is rendered.
    assert "--bind-fd" not in argv and "--ro-bind-data" not in argv
    # Nothing under the host's own directories changed.
    assert _tree(root) == before


def test_the_handshake_binds_the_code_mode_host_beside_the_binary(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """A root that pins Codex through the catalog mounts both files the agent
    needs: its binary, and the code-mode host it spawns to run a command,
    which it looks for beside its own program.

    Both are read-only. The stand-in reports what it found beside itself, so
    this is the mount as a process inside the sandbox sees it, not only the
    argv romper built.
    """
    root, log = _probe_root(tmp_path, sandbox_binary, agents=_agents_table(binary=None))
    installed = _install_catalog(root)

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    # The handshake passed with the catalog's own pin: the adapter is the only
    # reason left.
    assert _report(result)["reasons"] == [], _output(result)
    # What a process inside the sandbox found beside its own program: the file
    # is there, it can be run, and it cannot be written.
    world = _reports(log)[0]
    assert world["argv"][0] == CODEX_BINARY_MOUNT
    assert world["code_mode_host"] == {
        "executable": True,
        "writable": False,
        "size": len(CODE_MODE_HOST_BYTES),
    }
    # And the argv that put it there: the catalog's own two files, each bound
    # read-only at the path the agent looks in.
    argv = _probe_argv(log)
    assert _holds(argv, ["--ro-bind", str(installed / "codex"), CODEX_BINARY_MOUNT])
    assert _holds(
        argv,
        [
            "--ro-bind",
            str(installed / CODEX_CODE_MODE_HOST),
            CODEX_CODE_MODE_HOST_MOUNT,
        ],
    ), argv


def test_a_root_that_pins_its_own_build_mounts_one_file(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The control for that mount: a root whose own settings name the binary
    name one file and one digest, so nothing is mounted beside it and the
    agent's code mode fails closed inside the sandbox."""
    root, log = _probe_root(tmp_path, sandbox_binary)

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert _report(result)["reasons"] == [], _output(result)
    assert CODEX_CODE_MODE_HOST_MOUNT not in _probe_argv(log)
    assert _reports(log)[0]["code_mode_host"] is None


def test_workers_inherit_no_core_dumps(tmp_path: Path, sandbox_binary: Path) -> None:
    """Every process romper starts after it has read a credential inherits a
    hard core limit of 0, so no dump of one can hold the key."""
    root, log = _probe_root(tmp_path, sandbox_binary)

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert _report(result)["reasons"] == [], _output(result)
    world = _reports(log)[0]
    assert world["core_limit"] == [0, 0]
    assert world["core_limit_line"].split()[-3:-1] == ["0", "0"]


def test_agents_refuses_a_frame_of_another_protocol_version(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The pinned binary names no protocol version, and romper reads its
    frames; a binary that names another version is a worker speaking a
    protocol this driver does not read, and its handshake fails."""
    root, log = _probe_root(tmp_path / "root", sandbox_binary)
    (log / BAD_JSONRPC_MARKER).write_text("", encoding="utf-8")

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert sorted(report["reasons"]) == sorted(["handshake_failed"]), _output(result)


def test_agents_names_a_handshake_the_agent_refuses(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """A binary that will not take the credential is not ready, and the
    control is the same root with the same binary answering."""
    root, log = _probe_root(tmp_path, sandbox_binary)
    (log / FAIL_READ_MARKER).write_text("", encoding="utf-8")

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert _report(result)["reasons"] == [
        "handshake_failed",
    ], _output(result)
    assert SYNTHETIC_KEY not in result.stdout + result.stderr
    assert _reports(log)[0]["frames"][-1]["method"] == "account/read"

    (log / FAIL_READ_MARKER).unlink()
    (log / REPORT_FILE).unlink()
    again = _run_agents(root, "--json", no_uid_switch=True)
    assert _report(again)["reasons"] == [], _output(again)


def test_agents_never_repeats_what_the_agent_said_about_a_credential(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """A refusal the agent writes is the agent's own words about a credential
    it was just handed, so none of it is printed: the report names the check
    that failed by its code, and carries no sentence the agent could have
    chosen the words of."""
    root, log = _probe_root(tmp_path, sandbox_binary)
    (log / FAIL_READ_MARKER).write_text("", encoding="utf-8")

    result = _run_agents(root, no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert "handshake_failed" in result.stdout
    assert SYNTHETIC_KEY not in result.stdout + result.stderr
    # The agent did repeat the key in its own refusal, which is the whole
    # point: what it says is never copied on.
    assert "fake_codex" not in result.stdout + result.stderr
    # A reason prints as its code alone. The sentence a reason carries is
    # built from the error the check hit, and the error here is the worker's
    # own refusal, so no line of the report can carry a word of it.
    assert [line for line in result.stdout.splitlines() if "handshake" in line] == [
        "  handshake_failed"
    ], _output(result)


def test_agents_names_an_account_the_agent_read_nothing_for(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """An agent that answers `account/read` with an account naming nothing has
    read no account, so the handshake fails rather than passing on a reply that
    says nothing."""
    root, log = _probe_root(tmp_path, sandbox_binary)
    (log / THIN_READ_MARKER).write_text("", encoding="utf-8")

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert _report(result)["reasons"] == [
        "handshake_failed",
    ], _output(result)


def test_agents_refuses_a_binary_that_is_not_the_pinned_one(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The control for the digest: the same stand-in under another digest is
    never run at all."""
    root, log = _probe_root(tmp_path, sandbox_binary, binary_sha256="f" * 64)

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert _report(result)["reasons"] == [
        "binary_mismatch",
    ], _output(result)
    assert _reports(log) == []
    assert _argv_logs(log) == [["--help"]]


def test_clear_waits_for_a_probe_handing_over_the_key(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """`credential clear` returns only once the probe that is handing the key
    over has handed it over, and the probe after it finds nothing stored."""
    root, log = _probe_root(tmp_path, sandbox_binary)
    (log / HOLD_MARKER).write_text("", encoding="utf-8")

    probe = subprocess.Popen(
        _host_command(root, "agents", "--json", no_uid_switch=True),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        umask=LAX_UMASK,
    )
    try:
        _wait_for(log / HELD_MARKER)
        clear = subprocess.Popen(
            _credential_command(root, "clear", "codex"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            umask=LAX_UMASK,
        )
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                clear.wait(timeout=CLEAR_WAIT_SECONDS)
            assert _reports(log) == [], "the hold let the handshake finish"
            (log / RELEASE_MARKER).write_text("", encoding="utf-8")
            assert clear.wait(timeout=CLI_TIMEOUT_SECONDS) == 0
        finally:
            clear.kill()
        out, err = probe.communicate(timeout=CLI_TIMEOUT_SECONDS)
    finally:
        probe.kill()

    assert probe.returncode == 0, f"{out}\n{err}"
    # The key reached the stand-in before `clear` returned.
    world = _reports(log)[0]
    assert world["held"] is True
    assert (
        world["frames"][2]["key_sha256"]
        == hashlib.sha256(SYNTHETIC_KEY.encode("utf-8")).hexdigest()
    )
    # And no probe after the clear receives it.
    (log / HOLD_MARKER).unlink()
    (log / REPORT_FILE).unlink()
    after = _run_agents(root, "--json", no_uid_switch=True)
    assert _report(after)["reasons"] == [
        "credential_missing",
    ], _output(after)
    assert _report(after)["credential"] == "absent"
    assert _reports(log) == []

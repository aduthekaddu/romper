"""`romper run credential login codex`, through a real sandbox.

A login runs the pinned Codex inside the same bubblewrap sandbox a worker
gets, with the worker's own way out, and keeps the account file it writes.
These tests drive that through the real CLI in host mode on a temporary root,
with this test user standing in for root and for the run account, and read
back what the sandbox gave the binary: the argv romper built, the Codex home
the login wrote into, whether it had a terminal, and what reached the
operator.

The stand-in `tests/fixtures/fake_codex` is what the root pins, with its own
digest. The sandbox romper builds mounts nothing of the host a process inside
it can write, so the stand-in has no way to report what it saw: the bubblewrap
these tests install is a wrapper that records the argv romper built and binds
one directory the stand-in writes its report into, as in
`tests/test_runs_agents_sandbox_e2e.py`.

The egress helper is a stub: it says the namespace is ready and then waits for
the pipe its launcher holds to close. A login needs no real way out here,
because the stand-in reaches nothing; what these tests read is the chain romper
built around it and what is left when the chain ends.

Real bubblewrap only, so this file runs in the pid-namespace jail, never bare.
"""

import hashlib
import itertools
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from test_runs_agents_e2e import REPORT_FILE, _agents_table, _report, _run_agents
from test_runs_agents_sandbox_e2e import (
    LIBEXEC_PARTS,
    PROBE_LOG_MOUNT,
    SANDBOX_COPY,
    _argv_logs,
    _probe_argv,
    _probe_root,
    _reports,
    _tree,
    _wait_for,
    _wrapper_text,
)
from test_runs_credential_account_e2e import (
    DEVICE_CODE,
    DEVICE_URL,
    SYNTHETIC_AUTH,
    _run_login,
)
from test_runs_credential_e2e import (
    CLI_TIMEOUT_SECONDS,
    LAX_UMASK,
    SYNTHETIC_KEY,
    _audit_records,
    _credential_path,
    _host_command,
    _output,
    _payload,
    _run_credential,
    _secrets_dir,
    _stored,
)

from romper.runs.credentials import MAX_AUTH_BYTES
from romper.runs.layout import HOST_EGRESS_HELPER

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

HELD_MARKER = "held"
RELEASE_MARKER = "release"
LOGIN_HOLD_MARKER = "login-hold"
LOGIN_BODY_MARKER = "login-body"
LOGIN_NO_FILE_MARKER = "login-no-file"
LOGIN_FAIL_MARKER = "login-fail"
LOGIN_ESCAPE_MARKER = "login-escape"
# An `account/read` that leaves out one of the two fields a real reply carries
# for a stored account login.
READ_NO_TYPE_MARKER = "read-no-account-type"
READ_NO_ID_MARKER = "read-no-account-id"
HELPER_PID_FILE = "helper.pid"
# How long a killed login has to leave nothing behind, and how often that is
# asked. The plan's own bound.
GONE_SECONDS = 2.0
POLL_SECONDS = 0.02
# Long enough that a `clear` which does not wait for the login finishes inside
# it on this host, short enough for a test to spend.
CLEAR_WAIT_SECONDS = 1.0
# Everything a login may add to the host: the credential file, the directory
# it is made in, and the audit line that names the action.
LOGIN_PATHS = {
    "etc/romper/secrets/runs",
    "etc/romper/secrets/runs/codex.json",
    "var/log/romper/runs-audit.jsonl",
}
# A stub of the egress helper. The real one puts a tap device in the sandbox's
# network namespace; this one only answers its launcher, which is what the
# chain under test waits for, and then holds on until the launcher's own pipe
# closes, which is how the real helper's lifetime ends too.
HELPER_STUB = """\
#!/usr/bin/python3 -I
import os
import sys

args = sys.argv[1:]
exit_fd = int(args[args.index("--exit-fd") + 1])
ready_fd = int(args[args.index("--ready-fd") + 1])
with open({pid_file!r}, "w", encoding="utf-8") as handle:
    handle.write(f"{{os.getpid()}}\\n")
os.write(ready_fd, b"1")
while os.read(exit_fd, 1):
    pass
"""


def _login_root(
    parent: Path,
    sandbox_binary: Path,
    *,
    binary_sha256: str | None = None,
    worker: str = "codex",
) -> tuple[Path, Path]:
    """A root that can start a login: the installed sandbox copy, the pinned
    stand-in binary, a stub egress helper, and no credential stored yet."""
    root, log = _probe_root(
        parent,
        sandbox_binary,
        key=None,
        agents=_agents_table(worker=worker, binary_sha256=binary_sha256),
    )
    helper = root.joinpath(*HOST_EGRESS_HELPER.parts[1:])
    helper.write_text(
        HELPER_STUB.format(pid_file=str(log / HELPER_PID_FILE)), encoding="utf-8"
    )
    helper.chmod(0o755)
    return root, log


def _helper_pid(log: Path) -> int | None:
    path = log / HELPER_PID_FILE
    if not path.is_file():
        return None
    return int(path.read_text("utf-8").strip())


def _children(pid: int) -> list[int]:
    try:
        raw = Path(f"/proc/{pid}/task/{pid}/children").read_text("utf-8")
    except OSError:
        return []
    return [int(part) for part in raw.split()]


def _descendants(pid: int) -> list[int]:
    """Every process under this one, as the kernel reports it."""
    found: list[int] = []
    pending = [pid]
    while pending:
        for child in _children(pending.pop()):
            found.append(child)
            pending.append(child)
    return found


def _alive(pid: int) -> bool:
    """Whether this process is still running. One that has exited and not been
    reaped yet is not: it holds nothing open and runs no code."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text("utf-8").rsplit(") ", 1)
    except OSError:
        return False
    return bool(fields[1:]) and fields[1].split()[0] != "Z"


def _wait_until_gone(pids: list[int]) -> list[int]:
    deadline = time.monotonic() + GONE_SECONDS
    while time.monotonic() < deadline:
        left = [pid for pid in pids if _alive(pid)]
        if not left:
            return []
        time.sleep(POLL_SECONDS)
    return [pid for pid in pids if _alive(pid)]


def _auth_digest(auth: dict) -> str:
    """The digest of the account file a worker or a probe is given, as romper
    renders the stored login into it."""
    return hashlib.sha256((json.dumps(auth) + "\n").encode("utf-8")).hexdigest()


def _login_argv(log: Path) -> list[str]:
    built = [argv for argv in _argv_logs(log) if argv != ["--help"]]
    assert len(built) == 1, built
    return built[0]


def test_credential_login_runs_codex_through_the_sandbox(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The login runs the pinned binary inside the run sandbox, shows the
    operator the device code, and stores what the binary wrote. The only thing
    it leaves on the host is the credential file."""
    root, log = _login_root(tmp_path, sandbox_binary)
    before = _tree(root)

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert _payload(result) == {"agent": "codex", "credential": "account"}
    # The operator saw what the login asked of them, on stderr, so the one
    # line of result stands alone on stdout.
    assert DEVICE_URL in result.stderr
    assert DEVICE_CODE in result.stderr
    # And none of what it wrote: the account file reaches the store alone.
    assert "SYNTHETIC-REFRESH-TOKEN" not in result.stdout + result.stderr
    assert _stored(root) == {
        "kind": "account",
        "auth": SYNTHETIC_AUTH,
        "generation": 1,
    }
    assert set(_tree(root)) - set(before) == LOGIN_PATHS
    assert {record["action"] for record in _audit_records(root)} == {"credential_login"}
    assert _audit_records(root)[0]["kind"] == "account"

    world = _reports(log)[0]
    # It ran the pinned binary under romper's wrapper, with the login argv.
    assert world["command"] == ["login", "--device-auth"]
    assert world["argv"][0] == "/opt/codex/codex"
    assert world["settings"] == {
        "check_for_update_on_startup": "false",
        "cli_auth_credentials_store": "file",
    }
    # Its stdin is /dev/null and it has no terminal at all.
    assert world["stdin"].endswith("null"), world["stdin"]
    assert world["isatty"] == [False, False, False]
    assert world["dev_tty"] == "ENXIO"
    # Its home and its Codex home are the sandbox's own, and the account file
    # it wrote is in the Codex home, not in the run home.
    assert world["env"]["CODEX_HOME"] == "/run/codex"
    assert world["env"]["HOME"] == "/home/run"
    assert world["codex_home_entries"] == ["auth.json", "sessions"]
    assert world["no_new_privs"] == "1"
    assert world["core_limit"] == [0, 0]

    argv = _login_argv(log)
    # The run launcher's own sandbox, with a way out and no run directory.
    assert "--unshare-net" in argv
    assert "--die-with-parent" in argv and "--new-session" in argv
    assert argv[argv.index("--tmpfs") : argv.index("--tmpfs") + 2] == [
        "--tmpfs",
        "/dev/shm",
    ]
    pairs = list(itertools.pairwise(argv))
    # Its home and its private Codex home are tmpfs of this sandbox, so
    # nothing the login writes outlives it.
    assert ("--tmpfs", "/home/run") in pairs
    assert ("--tmpfs", "/run/codex") in pairs
    assert ("--perms", "0700") in pairs
    assert "--remount-ro" in argv
    # A way out: the resolver file rendered in memory, and no run of the host
    # mounted from a descriptor.
    assert "--ro-bind-data" in argv
    assert "--bind-fd" not in argv


def test_credential_login_refuses_a_binary_with_the_wrong_digest(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The control for the digest: the same stand-in under another digest is
    never run, and no sandbox is built for it either."""
    root, log = _login_root(tmp_path, sandbox_binary, binary_sha256="f" * 64)
    before = _tree(root)

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "binary_mismatch", _output(result)
    assert _reports(log) == []
    assert _argv_logs(log) == []
    assert not _secrets_dir(root).exists()
    assert _tree(root) == before


@pytest.mark.parametrize(
    ("name", "body", "refusal"),
    [
        # The wrapper inside the sandbox refuses a file past the bound before
        # it hands anything out, so the login ends with its own failure; root
        # holds the same bound for what does arrive.
        (
            "oversized",
            b'{"tokens": {"refresh_token": "' + b"x" * MAX_AUTH_BYTES + b'"}}',
            "login_failed",
        ),
        ("not json", b"this is not json at all\n", "invalid_login"),
        ("a json array", b'["tokens"]\n', "invalid_login"),
        ("an empty object", b"{}\n", "invalid_login"),
        ("nothing", b"", "invalid_login"),
    ],
)
def test_credential_login_refuses_oversized_or_invalid_output(
    tmp_path: Path, sandbox_binary: Path, name: str, body: bytes, refusal: str
) -> None:
    """What the login hands back is a `romper-run` process's own bytes, so
    anything but one small JSON object with something in it is refused and
    nothing is stored."""
    root, log = _login_root(tmp_path / name.replace(" ", "-"), sandbox_binary)
    (log / LOGIN_BODY_MARKER).write_bytes(body)

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == refusal, _output(result)
    assert not _credential_path(root).exists()
    assert _audit_records(root) == []
    # The login itself ran: this is the refusal of what it wrote, not of the
    # chain that ran it.
    assert _reports(log)[0]["command"] == ["login", "--device-auth"]


def test_credential_login_refuses_a_login_that_failed(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """A login the operator never finished stores nothing, and says what the
    agent's own exit was."""
    root, log = _login_root(tmp_path, sandbox_binary)
    (log / LOGIN_FAIL_MARKER).write_text("", encoding="utf-8")

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "login_failed", _output(result)
    assert not _credential_path(root).exists()


def test_credential_login_refuses_a_login_that_wrote_no_account_file(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """An agent that exits 0 having written nothing is a login that failed:
    the wrapper has nothing to hand out and says so."""
    root, log = _login_root(tmp_path, sandbox_binary)
    (log / LOGIN_NO_FILE_MARKER).write_text("", encoding="utf-8")

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "login_failed", _output(result)
    assert not _credential_path(root).exists()


def test_login_never_gets_the_terminal(tmp_path: Path, sandbox_binary: Path) -> None:
    """A login shows the operator its URL and cannot touch their terminal: it
    has no terminal of its own, and the bytes it prints reach the operator with
    everything but printable ASCII, tab and newline removed."""
    root, log = _login_root(tmp_path, sandbox_binary)
    (log / LOGIN_ESCAPE_MARKER).write_text("", encoding="utf-8")

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    world = _reports(log)[0]
    assert world["isatty"] == [False, False, False]
    assert world["dev_tty"] == "ENXIO"
    # The line it needs to show arrived whole.
    assert f"Open {DEVICE_URL} and enter the code {DEVICE_CODE}" in result.stderr
    # The escape sequence and the NUL byte did not.
    assert "\x1b" not in result.stderr and "\x00" not in result.stderr
    assert "[31mred[0mred" not in result.stderr
    assert "[31mred" in result.stderr, "the printable part is kept"


def test_killed_login_leaves_no_process(tmp_path: Path, sandbox_binary: Path) -> None:
    """A login that is killed outright leaves nothing: no process of the
    chain, no helper beside it, and no file on the host."""
    root, log = _login_root(tmp_path, sandbox_binary)
    (log / LOGIN_HOLD_MARKER).write_text("", encoding="utf-8")
    before = _tree(root)

    login = subprocess.Popen(
        _host_command(root, "credential", "login", "codex", no_uid_switch=True),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        umask=LAX_UMASK,
    )
    try:
        _wait_for(log / HELD_MARKER)
        helper = _helper_pid(log)
        assert helper is not None, "no helper was started beside the login"
        chain = _descendants(login.pid)
        assert helper in chain, chain
        # The agent itself, inside the sandbox's own pid namespace, is in the
        # chain too: it is the deepest process under the login.
        assert len(chain) >= 3, chain

        os.kill(login.pid, signal.SIGKILL)
        login.wait(timeout=CLI_TIMEOUT_SECONDS)
        assert _wait_until_gone([*chain, login.pid]) == []
    finally:
        login.kill()

    # The hold was never released, so the login never wrote its account file,
    # and nothing of it reached the host.
    assert not (log / RELEASE_MARKER).exists()
    assert not _secrets_dir(root).exists()
    assert _tree(root) == before


def test_clear_during_login_wins(tmp_path: Path, sandbox_binary: Path) -> None:
    """A `clear` made while the operator is signing in wins: the login refuses
    `credential_changed` and stores nothing, so the last thing the operator
    asked for is what the host holds."""
    root, log = _login_root(tmp_path, sandbox_binary)
    stored = _run_credential(root, "set", "codex", stdin=f"{SYNTHETIC_KEY}\n")
    assert stored.returncode == 0, _output(stored)
    (log / LOGIN_HOLD_MARKER).write_text("", encoding="utf-8")

    login = subprocess.Popen(
        _host_command(
            root, "credential", "login", "codex", "--json", no_uid_switch=True
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        umask=LAX_UMASK,
    )
    try:
        _wait_for(log / HELD_MARKER)
        cleared = _run_credential(root, "clear", "codex")
        assert cleared.returncode == 0, _output(cleared)
        (log / RELEASE_MARKER).write_text("", encoding="utf-8")
        out, err = login.communicate(timeout=CLI_TIMEOUT_SECONDS)
    finally:
        login.kill()

    assert login.returncode == 1, f"{out}\n{err}"
    assert json.loads(out)["error"] == "credential_changed", f"{out}\n{err}"
    # The cleared credential is what the host holds, and the login's own
    # account file reached nothing.
    assert _stored(root) == {"kind": "none", "generation": 2}
    status = _run_credential(root, "status", "codex", "--json")
    assert json.loads(status.stdout) == {"agent": "codex", "credential": "absent"}


def test_credential_set_and_login_replace_each_other(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """One file holds one credential: a key and a login replace each other,
    each time as the next generation, with nothing left of the one before."""
    root, log = _login_root(tmp_path, sandbox_binary)

    signed_in = _run_login(root, "--json", no_uid_switch=True)
    assert signed_in.returncode == 0, _output(signed_in)
    assert _stored(root)["kind"] == "account"
    assert _stored(root)["generation"] == 1

    typed = _run_credential(root, "set", "codex", "--json", stdin=f"{SYNTHETIC_KEY}\n")
    assert typed.returncode == 0, _output(typed)
    assert _stored(root) == {
        "kind": "api_key",
        "key": SYNTHETIC_KEY,
        "generation": 2,
    }

    (log / REPORT_FILE).unlink()
    again = _run_login(root, "--json", no_uid_switch=True)
    assert again.returncode == 0, _output(again)
    assert _stored(root) == {
        "kind": "account",
        "auth": SYNTHETIC_AUTH,
        "generation": 3,
    }
    # One file throughout, with no temporary copy left behind.
    assert sorted(path.name for path in _secrets_dir(root).iterdir()) == ["codex.json"]
    assert SYNTHETIC_KEY not in _credential_path(root).read_text("utf-8")


def _forget_the_login(log: Path) -> None:
    """Clear what the login left in the probe log, so what a handshake after it
    did is read on its own: its report, the helper that carried it, and the
    argv romper built for it."""
    (log / REPORT_FILE).unlink()
    (log / HELPER_PID_FILE).unlink()
    for path in log.glob("argv-*.txt"):
        path.unlink()


def test_an_account_handshake_runs_inside_the_workers_way_out(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """An account handshake gets the worker's way out, the way a login does.

    The agent reads a stored account login through the provider: with no
    network at all its `account/read` request answers `workspace routing
    discovery timed out` and the handshake fails (measured on HOST at C15's
    Tier 2A). So the probe for the account kind runs inside the worker's egress
    helper and reads the resolvers romper rendered for it, and nothing of that
    way out outlives it.
    """
    root, log = _login_root(tmp_path, sandbox_binary)
    signed_in = _run_login(root, "--json", no_uid_switch=True)
    assert signed_in.returncode == 0, _output(signed_in)
    _forget_the_login(log)

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert report["credential"] == "account"
    # The handshake passed: the adapter is the only reason left.
    assert report["reasons"] == [], _output(result)
    helper = _helper_pid(log)
    assert helper is not None, "the probe started no egress helper"
    argv = _probe_argv(log)
    # The resolver file rendered in memory, under an /etc of the sandbox's own.
    assert "--ro-bind-data" in argv
    assert "/etc/resolv.conf" in argv
    # And still no run directory of its own.
    assert "--bind-fd" not in argv
    assert _wait_until_gone([helper]) == [], "the helper outlived the probe"


def test_an_api_key_handshake_gets_no_way_out(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The control: an API key reaches the agent over its stdin, and the
    account it names needs no provider, so that handshake keeps the empty
    network namespace it was designed with and starts no helper at all."""
    root, log = _login_root(tmp_path, sandbox_binary)
    stored = _run_credential(root, "set", "codex", stdin=f"{SYNTHETIC_KEY}\n")
    assert stored.returncode == 0, _output(stored)

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert report["credential"] == "api_key"
    assert report["reasons"] == [], _output(result)
    assert _helper_pid(log) is None, "an API key handshake started a helper"
    argv = _probe_argv(log)
    assert "--ro-bind-data" not in argv
    assert _reports(log)[0]["interfaces"] == ["lo"]


def test_account_probe_skips_login_start(tmp_path: Path, sandbox_binary: Path) -> None:
    """With an account login stored, the readiness handshake hands the login
    over as a file in the probe's own Codex home and asks only which account it
    names: there is no key to send, so no login request is sent."""
    root, log = _login_root(tmp_path, sandbox_binary)
    signed_in = _run_login(root, "--json", no_uid_switch=True)
    assert signed_in.returncode == 0, _output(signed_in)
    (log / REPORT_FILE).unlink()

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert report["credential"] == "account"
    # The handshake passed: the adapter is the only reason left.
    assert report["reasons"] == [], _output(result)

    world = _reports(log)[0]
    assert [frame["method"] for frame in world["frames"]] == [
        "initialize",
        "initialized",
        "account/read",
    ]
    # The stored login reached it as a file, which it read from its own home.
    assert world["settings"]["cli_auth_credentials_store"] == "file"
    assert world["codex_home_entries"] == ["auth.json", "sessions"]
    assert world["auth"]["sha256"] == _auth_digest(SYNTHETIC_AUTH)
    assert "SYNTHETIC-REFRESH-TOKEN" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("marker", "missing"),
    [(READ_NO_TYPE_MARKER, "account.type"), (READ_NO_ID_MARKER, "chatgptAccountId")],
)
def test_account_probe_refuses_a_read_without_a_field_the_login_names(
    tmp_path: Path, sandbox_binary: Path, marker: str, missing: str
) -> None:
    """A stored account login is usable only if the agent reads it back as an
    account it can name and route to, so an `account/read` that leaves out
    either field a real reply carries fails the handshake instead of reading
    as ready (measured on HOST, C18 Tier 2A)."""
    root, log = _login_root(tmp_path, sandbox_binary)
    signed_in = _run_login(root, "--json", no_uid_switch=True)
    assert signed_in.returncode == 0, _output(signed_in)
    (log / REPORT_FILE).unlink()
    (log / marker).write_text("", encoding="utf-8")

    result = _run_agents(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    report = _report(result)
    assert report["credential"] == "account"
    assert report["reasons"] == ["handshake_failed"], _output(result)
    assert [frame["method"] for frame in _reports(log)[0]["frames"]][-1] == (
        "account/read"
    )
    # The report prints reason codes only, so neither the field the reply left
    # out nor any word of the reply reaches a terminal.
    plain = _run_agents(root, no_uid_switch=True).stdout
    assert "  handshake_failed" in plain.splitlines(), plain
    assert missing not in plain, plain


def test_a_login_signs_in_whatever_worker_the_runs_use(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """A login is about the credential, not about which worker a run uses: an
    operator signs the account in before they switch a run to that agent, so a
    root whose runs still use the bundled fixture signs in all the same."""
    root, log = _login_root(tmp_path, sandbox_binary, worker="fixture")

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    assert _payload(result) == {"agent": "codex", "credential": "account"}
    assert _stored(root)["kind"] == "account"
    assert _reports(log)[0]["command"] == ["login", "--device-auth"]


def test_a_login_needs_the_installed_sandbox_copy(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """The control for the sandbox: the same root with no installed bubblewrap
    copy starts no login at all."""
    root, log = _login_root(tmp_path, sandbox_binary)
    root.joinpath(*LIBEXEC_PARTS, SANDBOX_COPY).unlink()

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "sandbox_unavailable", _output(result)
    assert _reports(log) == []
    assert not _secrets_dir(root).exists()


def test_a_login_needs_a_way_out_of_the_sandbox(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """A login has to reach the provider, so a root whose helper cannot be run
    refuses before it starts one."""
    root, log = _login_root(tmp_path, sandbox_binary)
    root.joinpath(*HOST_EGRESS_HELPER.parts[1:]).chmod(0o600)

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "egress_unavailable", _output(result)
    assert _reports(log) == []
    assert not _secrets_dir(root).exists()


def test_the_login_wrapper_is_the_only_thing_mounted_for_it(
    tmp_path: Path, sandbox_binary: Path
) -> None:
    """romper's own login wrapper is mounted read-only, like the fixture, and
    the probe log the stand-in reports into is the one writable mount of the
    host these tests add."""
    root, log = _login_root(tmp_path, sandbox_binary)

    result = _run_login(root, "--json", no_uid_switch=True)

    assert result.returncode == 0, _output(result)
    argv = _login_argv(log)
    wrapper = argv[argv.index("/opt/romper-login/codex_login.py") - 1]
    assert wrapper.endswith("_codex_login.py")
    assert argv[argv.index(wrapper) - 1] == "--ro-bind"
    # romper mounts nothing of the host writable: the one writable mount of
    # the host in these tests is the report directory the wrapper binds, which
    # is no part of the argv romper built.
    assert "--bind" not in argv
    assert PROBE_LOG_MOUNT in _wrapper_text(sandbox_binary, log)
    assert (log / REPORT_FILE).is_file()

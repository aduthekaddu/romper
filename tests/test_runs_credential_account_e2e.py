"""`romper run credential login codex`, and the account kind it stores.

A login runs the pinned Codex inside the run sandbox and keeps what it wrote,
so the owner can sign a run-only ChatGPT account in without an API key. The
value never reaches an argv, an environment or the operator's terminal: Codex
writes it into the sandbox's own tmpfs, a wrapper copies it to a pipe root
created, and root stores it under the same lock every other credential write
holds.

The cases here are the ones that need no bubblewrap: the fixture's own login
mode, and the two refusals that happen before any process starts. The login
through a real sandbox is in `tests/test_runs_credential_account_sandbox_e2e.py`,
which runs in the pid-namespace jail.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_runs_agents_e2e import (
    FAKE_CODEX,
    LOG_DIR_ENV,
    _agents_root,
    _agents_table,
    _reports,
)
from test_runs_credential_e2e import (
    CLI_TIMEOUT_SECONDS,
    LAX_UMASK,
    _audit_records,
    _credential_root,
    _host_command,
    _output,
    _payload,
    _secrets_dir,
)

from romper.runs import RunError, credentials

pytest_plugins = ["test_runs_core_e2e"]

# What the stand-in writes when a login succeeds, and what it prints while it
# waits. No vendor prefix and no real name: a synthetic value a scanner reads
# as nothing.
DEVICE_URL = "https://example.com/device"
DEVICE_CODE = "SYNTHETIC-DEVICE-CODE"
SYNTHETIC_AUTH = {
    "tokens": {
        "id_token": "SYNTHETIC-ID-TOKEN",
        "access_token": "SYNTHETIC-ACCESS-TOKEN",
        "refresh_token": "SYNTHETIC-REFRESH-TOKEN",
    },
    "last_refresh": "2026-12-11T00:00:00Z",
}
LOGIN_ARGS = ("login", "--device-auth")


def _run_login(
    root: Path, *args: str, no_uid_switch: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _host_command(
            root, "credential", "login", "codex", *args, no_uid_switch=no_uid_switch
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        umask=LAX_UMASK,
    )


def _fake_login(
    log_dir: Path, codex_home: Path, *args: str
) -> subprocess.CompletedProcess[str]:
    """Drive the stand-in binary the way the login wrapper does."""
    return subprocess.run(
        [str(FAKE_CODEX), *args],
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        env={
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
            "CODEX_HOME": str(codex_home),
            LOG_DIR_ENV: str(log_dir),
        },
    )


def test_fake_codex_signs_in_with_a_device_code(tmp_path: Path) -> None:
    """The prerequisite the login is read against: the stand-in's own login
    mode prints a device code and writes the account file Codex writes, in the
    Codex home it was given."""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    home = tmp_path / "codex-home"
    home.mkdir()

    result = _fake_login(
        log_dir,
        home,
        "-c",
        "check_for_update_on_startup=false",
        "-c",
        "cli_auth_credentials_store=file",
        *LOGIN_ARGS,
    )

    assert result.returncode == 0, _output(result)
    # The operator needs the URL and the code to finish the login.
    assert DEVICE_URL in result.stdout
    assert DEVICE_CODE in result.stdout
    # It wrote the account file, and nothing of it reached its own output.
    stored = json.loads((home / "auth.json").read_text("utf-8"))
    assert stored == SYNTHETIC_AUTH
    assert "SYNTHETIC-REFRESH-TOKEN" not in result.stdout + result.stderr
    world = _reports(log_dir)[0]
    assert world["settings"] == {
        "check_for_update_on_startup": "false",
        "cli_auth_credentials_store": "file",
    }
    assert world["command"] == list(LOGIN_ARGS)
    assert world["argv"][-2:] == list(LOGIN_ARGS)


def test_fake_codex_login_refuses_an_argv_the_login_would_not_send(
    tmp_path: Path,
) -> None:
    """The stand-in answers the login the launcher builds and nothing else, so
    a changed argv fails here rather than passing quietly."""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    home = tmp_path / "codex-home"
    home.mkdir()

    result = _fake_login(log_dir, home, "login")

    assert result.returncode != 0
    assert "unexpected arguments" in result.stdout + result.stderr
    assert not (home / "auth.json").exists()


def test_credential_login_refuses_a_root_that_can_start_no_sandbox(
    tmp_path: Path,
) -> None:
    """A login runs the pinned binary inside the run sandbox or not at all, so
    a root that can start none refuses and stores nothing."""
    root, _ = _agents_root(tmp_path / "root", _agents_table())

    result = _run_login(root, "--json")

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "sandbox_unavailable", _output(result)
    assert not _secrets_dir(root).exists()


def test_credential_login_refuses_a_binary_the_digest_does_not_name(
    tmp_path: Path,
) -> None:
    """The digest is checked before anything else a login needs, so a binary
    that is not the pinned one is refused on a root that could otherwise start
    no sandbox either: the refusal names the binary, not the sandbox."""
    root, _ = _agents_root(tmp_path / "root", _agents_table(binary_sha256="f" * 64))

    result = _run_login(root, "--json")

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "binary_mismatch", _output(result)
    assert not _secrets_dir(root).exists()
    # Nothing was recorded either: the login never got as far as asking.
    assert _audit_records(root) == []


def test_credential_login_tells_the_operator_to_use_a_separate_account(
    tmp_path: Path,
) -> None:
    """The help text says what the risk is: a worker that holds the account's
    refresh token can send it anywhere, so the account must be a separate one."""
    help_text = subprocess.run(
        _host_command(tmp_path, "credential", "--help"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        env={**os.environ, "COLUMNS": "200"},
    ).stdout
    assert "separate" in help_text
    assert "login" in help_text


# Storing a credential hardens the process that does it, which lowers its hard
# core limit for good, so the store is driven in a process of its own: a test
# runner left with that limit would change what every later test inherits.
STORE_BOUND_SCRIPT = """
import json
import os
import pwd
import sys
from pathlib import Path

from romper.runs import RunError, credentials
from romper.runs.layout import RunsLayout

shape = json.dumps({"tokens": {"refresh_token": ""}})
filler = credentials.MAX_AUTH_BYTES - len(shape)
raw = json.dumps({"tokens": {"refresh_token": "x" * filler}}).encode("utf-8")
assert len(raw) == credentials.MAX_AUTH_BYTES, "the file is inside the bound"
auth = credentials.parse_login_result(raw)
layout = RunsLayout.host(
    root=Path(sys.argv[1]),
    trusted_uid=os.geteuid(),
    run_user=pwd.getpwuid(os.getuid()).pw_name,
)
answer = {}
try:
    credentials.set_account(layout, "codex", auth, expect_generation=0)
    answer["refused"] = None
except RunError as error:
    answer["refused"] = error.code
answer["kind"] = credentials.read_credential(layout, "codex").status
answer["cleared"] = credentials.clear_credential(layout, "codex").generation
print(json.dumps(answer))
"""


def test_an_account_file_the_store_could_not_read_back_is_refused(
    tmp_path: Path,
) -> None:
    """What a login hands back is bounded by what a stored credential may be,
    not only by what arrives.

    A stored record carries the kind and the generation beside the account
    file, so a file that is inside the arrival bound can still make a record
    past the stored bound. The reader refuses such a record by its size, and
    `set`, `clear` and `login` all read the current record before they write,
    so storing one would leave a store no CLI command could fix. The write
    refuses it instead, and the store stays the store: it still reads, and a
    clear still gets through it.
    """
    root = _credential_root(tmp_path)

    done = subprocess.run(
        [sys.executable, "-c", STORE_BOUND_SCRIPT, str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
    )

    assert done.returncode == 0, _output(done)
    assert json.loads(done.stdout) == {
        "refused": "credential_too_large",
        "kind": "absent",
        "cleared": 1,
    }


@pytest.mark.parametrize(
    "raw",
    [b"[" * 15_000 + b"]" * 15_000, b'{"n":' + b"1" * 5000 + b"}"],
    ids=["nesting past the parser", "a number past the parser"],
)
def test_a_login_result_the_parser_cannot_read_is_refused(raw: bytes) -> None:
    """A login's bytes are a `romper-run` process's own, so no shape of them
    is a traceback: nesting the JSON parser cannot walk, or a number of more
    digits than it converts, inside the byte bound, is refused the way bad
    JSON is, and the operator is told nothing was stored (FC-4)."""
    assert len(raw) <= credentials.MAX_AUTH_BYTES, "the file is inside the bound"

    with pytest.raises(RunError) as refusal:
        credentials.parse_login_result(raw)

    assert refusal.value.code == "invalid_login"

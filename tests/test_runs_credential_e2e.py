"""The host's run credential: `romper run credential set|status|clear codex`.

The stored credential belongs to root alone, in `/etc/romper/secrets/runs/`,
so these tests drive the real CLI on a temporary root through
`tests/_runs_cli_credential_driver.py`, with this test user standing in for
root. Nothing here touches `/etc/romper`. The root gate itself is driven
without that bootstrap, against the installed CLI, in
`test_credential_requires_root_and_touches_no_host_path`.
"""

import fcntl
import json
import os
import pty
import stat
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

import pytest
from test_runs_core_e2e import _romper_executable
from test_runs_host_layout import _host_root, _mkdir

from romper.runs.adapters import AGENT_KEYS
from romper.runs.credentials import MAX_KEY_LENGTH, credential_file

CLI_TIMEOUT_SECONDS = 30
HARDEN_TIMEOUT_SECONDS = 20
# The mask a host's units and sudo leave to a command.
LAX_UMASK = 0o022
LIB = Path(__file__).resolve().parent.parent / "remote" / "lib.sh"
DRIVER = Path(__file__).resolve().with_name("_runs_cli_credential_driver.py")
SECRETS_PARTS = ("etc", "romper", "secrets")
RUNS_SECRETS_DIR = "runs"
LOGS_PARTS = ("var", "log", "romper")
AUDIT_FILE = "runs-audit.jsonl"
CREDENTIAL_FILE = "codex.json"
# No vendor prefix, so no secret scanner reads it as a real key.
SYNTHETIC_KEY = "SYNTHETIC-RUN-CREDENTIAL-0123456789"
OTHER_KEY = "SYNTHETIC-RUN-CREDENTIAL-second-value"
# What a terminal puts around a paste when a program asked it to.
PASTE_BEGINS, PASTE_ENDS = "\x1b[200~", "\x1b[201~"
# Every path a refused host command could reach outside a temporary root.
HOST_PATHS = (
    Path("/etc/romper"),
    Path("/etc/romper/secrets"),
    Path("/etc/romper/secrets/runs"),
    Path("/etc/romper/secrets/runs/codex.json"),
    Path("/var/log/romper/runs-audit.jsonl"),
)


def _credential_root(tmp_path: Path) -> Path:
    """A root laid out the way setup leaves a host: the runs directory the
    layout checks, the private secrets directory the installer creates, and
    the private log directory the audit log lives in."""
    root = _host_root(tmp_path)
    secrets = root
    for part in SECRETS_PARTS:
        secrets = _mkdir(secrets, 0o755) / part
    _mkdir(secrets, 0o700)
    logs = root
    for part in LOGS_PARTS:
        logs = _mkdir(logs, 0o755) / part
    _mkdir(logs, 0o700)
    return root


def _secrets_dir(root: Path) -> Path:
    return root.joinpath(*SECRETS_PARTS, RUNS_SECRETS_DIR)


def _credential_path(root: Path) -> Path:
    return _secrets_dir(root) / CREDENTIAL_FILE


def _audit_records(root: Path) -> list[dict[str, object]]:
    path = root.joinpath(*LOGS_PARTS, AUDIT_FILE)
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def _audit_bytes(root: Path) -> bytes:
    path = root.joinpath(*LOGS_PARTS, AUDIT_FILE)
    return path.read_bytes() if path.is_file() else b""


def _host_command(
    root: Path,
    *args: str,
    swap_to: Path | None = None,
    observer: Path | None = None,
    no_uid_switch: bool = False,
    fail_the_sync: bool = False,
) -> list[str]:
    """One host run command on a temporary root, through the bootstrap that
    stands in for root. `args` is what follows `romper run`."""
    assert DRIVER.is_file() and not DRIVER.is_symlink()
    return [
        sys.executable,
        "-P",
        str(DRIVER),
        "--root",
        str(root),
        "--romper-bin",
        str(_romper_executable()),
        *(["--swap-to", str(swap_to)] if swap_to is not None else []),
        *(["--observer", str(observer)] if observer is not None else []),
        *(["--no-uid-switch"] if no_uid_switch else []),
        *(["--fail-the-sync"] if fail_the_sync else []),
        "--",
        "run",
        *args,
    ]


def _credential_command(
    root: Path,
    *args: str,
    swap_to: Path | None = None,
    observer: Path | None = None,
    fail_the_sync: bool = False,
) -> list[str]:
    return _host_command(
        root,
        "credential",
        *args,
        swap_to=swap_to,
        observer=observer,
        fail_the_sync=fail_the_sync,
    )


def _run_credential(
    root: Path,
    *args: str,
    stdin: str = "",
    swap_to: Path | None = None,
    observer: Path | None = None,
    fail_the_sync: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _credential_command(
            root,
            *args,
            swap_to=swap_to,
            observer=observer,
            fail_the_sync=fail_the_sync,
        ),
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        # A host's units and sudo leave a umask of 022, so the command's own
        # mode is what has to make the file private, not the mask it inherits.
        umask=LAX_UMASK,
    )


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return f"rc={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def _payload(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"command printed no JSON: {_output(result)}") from None


def _stored(root: Path) -> dict[str, object]:
    return json.loads(_credential_path(root).read_text("utf-8"))


def _entries(path: Path) -> list[str]:
    return sorted(entry.name for entry in path.iterdir())


def test_credential_set_stores_one_private_file_and_never_prints_it(
    tmp_path: Path,
) -> None:
    root = _credential_root(tmp_path)

    result = _run_credential(root, "set", "codex", "--json", stdin=f"{SYNTHETIC_KEY}\n")

    assert result.returncode == 0, _output(result)
    assert _payload(result) == {"agent": "codex", "credential": "api_key"}
    assert SYNTHETIC_KEY not in result.stdout
    assert SYNTHETIC_KEY not in result.stderr
    # One file, no temporary copy left behind, and only its owner may read it.
    assert _entries(_secrets_dir(root)) == [CREDENTIAL_FILE]
    info = _credential_path(root).lstat()
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert info.st_nlink == 1
    assert info.st_uid == os.getuid()
    assert stat.S_IMODE(_secrets_dir(root).lstat().st_mode) == 0o700
    assert _stored(root) == {
        "kind": "api_key",
        "key": SYNTHETIC_KEY,
        "generation": 1,
    }
    # The audit names the action and the kind, and holds no part of the value.
    records = _audit_records(root)
    assert [record["action"] for record in records] == ["credential_set"]
    assert records[0]["agent"] == "codex"
    assert records[0]["kind"] == "api_key"
    assert "key" not in records[0]
    assert "sha256" not in json.dumps(records[0])
    assert SYNTHETIC_KEY.encode("utf-8") not in _audit_bytes(root)


def test_credential_status_and_clear(tmp_path: Path) -> None:
    root = _credential_root(tmp_path)

    absent = _run_credential(root, "status", "codex", "--json")
    assert absent.returncode == 0, _output(absent)
    assert _payload(absent) == {"agent": "codex", "credential": "absent"}
    # A status of nothing stores nothing.
    assert not _secrets_dir(root).exists()
    assert _audit_records(root) == []

    stored = _run_credential(root, "set", "codex", stdin=f"{SYNTHETIC_KEY}\n")
    assert stored.returncode == 0, _output(stored)
    assert stored.stdout == "codex api_key\n"
    assert SYNTHETIC_KEY not in stored.stdout + stored.stderr

    present = _run_credential(root, "status", "codex", "--json")
    assert _payload(present) == {"agent": "codex", "credential": "api_key"}

    cleared = _run_credential(root, "clear", "codex", "--json")
    assert cleared.returncode == 0, _output(cleared)
    assert _payload(cleared) == {"agent": "codex", "credential": "absent"}
    assert _stored(root)["kind"] == "none"
    assert "key" not in _stored(root)
    assert SYNTHETIC_KEY.encode("utf-8") not in _credential_path(root).read_bytes()

    after = _run_credential(root, "status", "codex", "--json")
    assert _payload(after) == {"agent": "codex", "credential": "absent"}
    assert [record["action"] for record in _audit_records(root)] == [
        "credential_set",
        "credential_clear",
    ]


def test_set_and_clear_bump_the_generation(tmp_path: Path) -> None:
    root = _credential_root(tmp_path)
    generations = []

    for stdin in (f"{SYNTHETIC_KEY}\n", f"{OTHER_KEY}\n"):
        result = _run_credential(root, "set", "codex", "--json", stdin=stdin)
        assert result.returncode == 0, _output(result)
        generations.append((_stored(root)["kind"], _stored(root)["generation"]))
    for _ in range(2):
        result = _run_credential(root, "clear", "codex", "--json")
        assert result.returncode == 0, _output(result)
        generations.append((_stored(root)["kind"], _stored(root)["generation"]))

    assert generations == [
        ("api_key", 1),
        ("api_key", 2),
        ("none", 3),
        ("none", 4),
    ]
    assert _stored(root) == {"kind": "none", "generation": 4}


def test_credential_set_refuses_a_value_that_is_not_one_printable_line(
    tmp_path: Path,
) -> None:
    root = _credential_root(tmp_path)

    for stdin in ("\n", "with space\n", "tab\there\n", "\x01control\n", ""):
        result = _run_credential(root, "set", "codex", "--json", stdin=stdin)
        assert result.returncode == 1, _output(result)
        assert _payload(result)["error"] == "invalid_credential"
        assert not _credential_path(root).exists()

    good = _run_credential(root, "set", "codex", "--json", stdin=f"{SYNTHETIC_KEY}\n")
    assert good.returncode == 0, _output(good)
    assert _stored(root)["kind"] == "api_key"


@pytest.mark.parametrize("fault", ["linked_runs", "open_runs", "open_secrets"])
def test_credential_refuses_a_linked_or_open_secrets_dir(
    tmp_path: Path, fault: str
) -> None:
    root = _credential_root(tmp_path)
    elsewhere = _mkdir(tmp_path / "elsewhere", 0o700)
    if fault == "linked_runs":
        os.symlink(elsewhere, _secrets_dir(root))
    elif fault == "open_runs":
        _mkdir(_secrets_dir(root), 0o750)
    else:
        root.joinpath(*SECRETS_PARTS).chmod(0o755)

    for action in ("set", "status", "clear"):
        result = _run_credential(
            root, action, "codex", "--json", stdin=f"{SYNTHETIC_KEY}\n"
        )
        assert result.returncode == 1, _output(result)
        assert _payload(result)["error"] == "credential_store_unsafe", _output(result)
    assert _entries(elsewhere) == []
    assert not _credential_path(root).exists()


def test_a_credential_outlives_its_agents_table_and_can_still_be_cleared(
    tmp_path: Path,
) -> None:
    """An operator who takes an agent out of the settings can still see and
    clear the credential the host keeps for it. Both commands asked the
    settings first and refused, which left a stored login that no command
    could remove (3E-U-2). A new one still needs the table, because only the
    table says how that agent is given it."""
    root = _credential_root(tmp_path)
    settings = root / "etc" / "romper" / "romper.toml"
    settings.write_text('[runs.agents.claude]\nworker = "claude"\n', "utf-8")
    settings.chmod(0o600)
    login = json.dumps({"token": SYNTHETIC_KEY})
    stored = _run_credential(root, "set", "claude", "--json", stdin=f"{login}\n")
    assert _payload(stored) == {"agent": "claude", "credential": "account"}

    settings.write_text("[runs]\n", "utf-8")

    refused = _run_credential(root, "set", "claude", "--json", stdin=f"{login}\n")
    assert _payload(refused)["error"] == "unknown_agent"
    kept = _run_credential(root, "status", "claude", "--json")
    assert _payload(kept) == {"agent": "claude", "credential": "account"}
    cleared = _run_credential(root, "clear", "claude", "--json")
    assert _payload(cleared) == {"agent": "claude", "credential": "absent"}
    [path] = _secrets_dir(root).glob("claude*")
    assert SYNTHETIC_KEY not in path.read_text("utf-8")
    after = _run_credential(root, "status", "claude", "--json")
    assert _payload(after) == {"agent": "claude", "credential": "absent"}


def _type_credential(
    root: Path,
    *args: str,
    typed: str,
    end: str = "\n",
    later: str = "",
    pause: float = 0.05,
) -> tuple[subprocess.CompletedProcess[str], bytes, bool]:
    """The command at a terminal, with this line typed once its prompt shows,
    and the rest of a paste a moment later. Answers its result, what the
    terminal echoed, and whether the terminal was left as it was found."""
    master, slave = pty.openpty()
    try:
        found = termios.tcgetattr(slave)
        with subprocess.Popen(
            _credential_command(root, *args),
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            # Whatever the command does, the test ends.
            watchdog = threading.Timer(CLI_TIMEOUT_SECONDS, proc.kill)
            watchdog.start()
            assert proc.stderr is not None
            shown = ""
            while not shown.endswith("(not shown): "):
                char = proc.stderr.read(1)
                assert char, f"the command ended before its prompt: {shown}"
                shown += char
            os.set_blocking(master, False)
            for wait, text in ((0, f"{typed}{end}"), (pause, later)):
                time.sleep(wait if text else 0)
                rest = memoryview(text.encode())
                while rest:
                    try:
                        rest = rest[os.write(master, rest[:512]) :]
                    except BlockingIOError:
                        assert proc.poll() is None, "nobody reads the rest"
                        time.sleep(0.01)
            stdout, stderr = proc.communicate()
            watchdog.cancel()
        restored = termios.tcgetattr(slave) == found
        unread = fcntl.ioctl(slave, termios.FIONREAD, bytes(4))
        assert unread == bytes(4), "a part of the paste was left for the shell"
        try:
            echoed = os.read(master, 65536)
        except BlockingIOError:
            echoed = b""
    finally:
        os.close(master)
        os.close(slave)
    result = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    return result, echoed, restored


def test_an_api_key_as_long_as_the_limit_is_stored_whole(tmp_path: Path) -> None:
    """The limit is 4,096 characters, and the terminal kept 4,095 of them and
    dropped the last without a word (3E-TT-3)."""
    root = _credential_root(tmp_path)
    key = SYNTHETIC_KEY.ljust(MAX_KEY_LENGTH, "x")

    stored, echoed, restored = _type_credential(
        root, "set", "codex", "--json", typed=key
    )

    assert _payload(stored) == {"agent": "codex", "credential": "api_key"}
    [path] = _secrets_dir(root).glob("codex*")
    assert json.loads(path.read_text("utf-8"))["key"] == key
    assert SYNTHETIC_KEY.encode() not in echoed
    assert restored


def test_an_api_key_past_the_limit_is_refused_and_not_cut(tmp_path: Path) -> None:
    root = _credential_root(tmp_path)

    refused, _echoed, restored = _type_credential(
        root, "set", "codex", "--json", typed="x" * (MAX_KEY_LENGTH + 1)
    )

    assert _payload(refused)["error"] == "invalid_credential"
    assert not list(_secrets_dir(root).glob("codex*"))
    assert restored


def test_a_prompt_that_cannot_be_shown_leaves_the_terminal_as_it_was(
    tmp_path: Path,
) -> None:
    """The terminal was made quiet before the prompt was written, and a prompt
    that could not be written left it so (3E-TT-2)."""
    root = _credential_root(tmp_path)
    master, slave = pty.openpty()
    try:
        found = termios.tcgetattr(slave)
        with open("/dev/full", "w") as full:
            result = subprocess.run(
                _credential_command(root, "set", "codex"),
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=full,
                timeout=CLI_TIMEOUT_SECONDS,
                check=False,
            )
        assert result.returncode != 0
        assert termios.tcgetattr(slave) == found
    finally:
        os.close(master)
        os.close(slave)


def _claude_account_root(tmp_path: Path) -> Path:
    """A host whose Claude worker takes an account file at the prompt."""
    root = _credential_root(tmp_path)
    settings = root / "etc" / "romper" / "romper.toml"
    settings.write_text('[runs.agents.claude]\nworker = "claude"\n', "utf-8")
    settings.chmod(0o600)
    return root


@pytest.mark.parametrize("size", [100, 20_000])
def test_an_account_of_any_size_can_be_typed_at_the_prompt(
    tmp_path: Path, size: int
) -> None:
    """A terminal that lets a line be edited keeps 4,095 characters of it and
    drops the rest without a word. Some sign-in files are longer, so the prompt
    that asks for one refused every one of them as no JSON (3E-CC-1)."""
    root = _claude_account_root(tmp_path)
    login = {"token": SYNTHETIC_KEY, "padding": "x" * size}

    stored, echoed, restored = _type_credential(
        root, "set", "claude", "--json", typed=json.dumps(login)
    )

    assert _payload(stored) == {"agent": "claude", "credential": "account"}
    [path] = _secrets_dir(root).glob("claude*")
    assert json.loads(path.read_text("utf-8"))["auth"] == login
    assert SYNTHETIC_KEY.encode() not in echoed
    assert restored


@pytest.mark.parametrize(
    "typed",
    [
        pytest.param('{"token": "rightx\x7f"}', id="backspace"),
        pytest.param('\x7f{"token": "right"}', id="backspace-with-nothing-typed"),
        pytest.param('{"token": "wro\x15{"token": "right"}', id="ctrl-u"),
        pytest.param('{"token": "not_this\x17right"}', id="ctrl-w"),
    ],
)
def test_an_account_can_be_corrected_as_it_is_typed(tmp_path: Path, typed: str) -> None:
    """The prompt that takes a line of any size turns the terminal's own editing
    off. Backspace then went into the file as a character, inside a quoted value
    without a refusal, so the stored sign-in was wrong (3E-TT-1)."""
    root = _claude_account_root(tmp_path)

    stored, _echoed, restored = _type_credential(
        root, "set", "claude", "--json", typed=typed
    )

    assert _payload(stored) == {"agent": "claude", "credential": "account"}
    [path] = _secrets_dir(root).glob("claude*")
    assert json.loads(path.read_text("utf-8"))["auth"] == {"token": "right"}
    assert restored


@pytest.mark.parametrize("before", ["", "\n  \n"])
def test_an_account_pasted_on_several_lines_is_read_to_its_end(
    tmp_path: Path, before: str
) -> None:
    """The prompt ended at the first line. The rest of a sign-in file laid out
    on several, its tokens with it, went to the shell and the screen (3E-TT-5)."""
    root = _claude_account_root(tmp_path)
    oauth = {"token": SYNTHETIC_KEY, "padding": "x" * 5000}
    login = {"note": '}] is "closed\\', "oauth": oauth, "scopes": ["a"]}

    first, mark, rest = json.dumps(login, indent=2).partition('"oauth"')

    stored, echoed, restored = _type_credential(
        root,
        *("set", "claude", "--json"),
        typed=before + first,
        end="",
        later=f"{mark}{rest}\n",
        pause=1.0,
    )

    assert SYNTHETIC_KEY.encode() not in echoed
    assert _payload(stored) == {"agent": "claude", "credential": "account"}
    [path] = _secrets_dir(root).glob("claude*")
    assert json.loads(path.read_text("utf-8"))["auth"] == login
    assert restored


def test_an_account_piped_on_several_lines_is_read_to_its_end(tmp_path: Path) -> None:
    root = _claude_account_root(tmp_path)
    login = {"token": SYNTHETIC_KEY}

    stored = _run_credential(
        root, "set", "claude", "--json", stdin=json.dumps(login, indent=2)
    )

    assert _payload(stored) == {"agent": "claude", "credential": "account"}
    [path] = _secrets_dir(root).glob("claude*")
    assert json.loads(path.read_text("utf-8"))["auth"] == login


def test_a_pipe_that_never_ends_is_refused(tmp_path: Path) -> None:
    """Every line that is no account was kept while the next was awaited, so an
    endless pipe filled the memory (3E-TT-12)."""
    root = _claude_account_root(tmp_path)

    with subprocess.Popen(["yes"], stdout=subprocess.PIPE) as endless:
        try:
            refused = subprocess.run(
                _credential_command(root, "set", "claude", "--json"),
                stdin=endless.stdout,
                capture_output=True,
                text=True,
                timeout=CLI_TIMEOUT_SECONDS,
                check=False,
            )
        finally:
            endless.kill()

    assert _payload(refused)["error"] == "invalid_credential"


@pytest.mark.parametrize(
    ("agent", "pause", "end"),
    [
        # An account has no other end than a whole object and the end key.
        pytest.param("claude", 1.5, "\x04", id="account"),
        pytest.param("codex", 0.05, "", id="key"),
    ],
)
def test_the_rest_of_a_refused_paste_never_reaches_the_shell(
    tmp_path: Path, agent: str, pause: float, end: str
) -> None:
    """A paste the prompt refuses at its first line, here one that lost its
    opening brace, went on arriving after echo was back (3E-TT-8)."""
    root = _claude_account_root(tmp_path)

    refused, echoed, restored = _type_credential(
        root,
        *("set", agent, "--json"),
        typed='"name": "example",',
        later=f'"token": "{SYNTHETIC_KEY}"\n}}\n{end}',
        pause=pause,
    )

    assert _payload(refused)["error"] == "invalid_credential"
    assert SYNTHETIC_KEY.encode() not in echoed
    assert restored


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_paste_the_terminal_marks_is_read_to_its_end_however_long_it_stalls(
    tmp_path: Path, agent: str
) -> None:
    """No quiet moment is long enough for every connection. A terminal that is
    asked to marks where a paste begins and ends (3E-TT-8)."""
    root = _claude_account_root(tmp_path)

    refused, echoed, restored = _type_credential(
        root,
        *("set", agent, "--json"),
        typed=f'{PASTE_BEGINS}"name": "example",',
        later=f'"token": "{SYNTHETIC_KEY}"\n}}\n{PASTE_ENDS}\x04',
        pause=1.5,
    )

    assert _payload(refused)["error"] == "invalid_credential"
    assert SYNTHETIC_KEY.encode() not in echoed
    assert restored


def test_a_marked_paste_is_stored_without_its_marks(tmp_path: Path) -> None:
    root = _claude_account_root(tmp_path)
    login = {"token": SYNTHETIC_KEY}
    pasted = json.dumps(login, indent=2)

    stored, _echoed, restored = _type_credential(
        root, "set", "claude", "--json", typed=f"{PASTE_BEGINS}{pasted}{PASTE_ENDS}"
    )

    assert _payload(stored) == {"agent": "claude", "credential": "account"}
    [path] = _secrets_dir(root).glob("claude*")
    assert json.loads(path.read_text("utf-8"))["auth"] == login
    assert restored


@pytest.mark.parametrize(
    ("typed", "later"),
    [
        pytest.param("first-part\nsecond-part", "", id="at-once"),
        pytest.param("first-part", "second-part\n", id="late"),
        pytest.param(
            f"{PASTE_BEGINS}first-part\nsecond-part{PASTE_ENDS}", "", id="marked"
        ),
    ],
)
def test_a_key_pasted_on_two_lines_is_refused_whole(
    tmp_path: Path, typed: str, later: str
) -> None:
    """Its first line took the place of the stored key (3E-TT-10)."""
    root = _credential_root(tmp_path)

    refused, _echoed, _restored = _type_credential(
        root, "set", "codex", "--json", typed=typed, later=later
    )

    assert _payload(refused)["error"] == "invalid_credential"
    assert not list(_secrets_dir(root).glob("codex*"))


@pytest.mark.parametrize(
    "typed",
    ["", '{"token": "unfinished",\n', '{"token": "right",}\n', "no object\n", "{}\n"],
)
def test_ctrl_d_ends_the_account_prompt(tmp_path: Path, typed: str) -> None:
    """With the terminal's own editing off, Ctrl-D was one more character and
    the prompt went on waiting (3E-TT-1)."""
    root = _claude_account_root(tmp_path)

    refused, _echoed, restored = _type_credential(
        root, "set", "claude", "--json", typed=typed, end="\x04"
    )

    assert _payload(refused)["error"] == "invalid_credential"
    assert not list(_secrets_dir(root).glob("claude*"))
    assert restored


def test_a_command_typed_after_ctrl_d_is_not_the_credential(tmp_path: Path) -> None:
    """What followed the end of the input was taken for the rest of a paste, so
    the operator's next command took the place of the stored key (3E-TT-11)."""
    root = _credential_root(tmp_path)

    refused, _echoed, restored = _type_credential(
        root, "set", "codex", "--json", typed="", end="\x04", later="ls\n"
    )

    assert _payload(refused)["error"] == "invalid_credential"
    assert not list(_secrets_dir(root).glob("codex*"))
    assert restored


def test_ctrl_d_inside_a_key_does_not_store_the_part_before_it(tmp_path: Path) -> None:
    """Ctrl-D ends an empty line only. It ended any line, so a part of an API
    key took the place of the stored one (3E-TT-4)."""
    root = _credential_root(tmp_path)

    stored, _echoed, _restored = _type_credential(
        root,
        *("set", "codex", "--json"),
        typed=f"{OTHER_KEY[:9]}\x04",
        end="",
        later=f"{OTHER_KEY[9:]}\n",
        pause=1.0,
    )

    assert _payload(stored) == {"agent": "codex", "credential": "api_key"}
    [path] = _secrets_dir(root).glob("codex*")
    assert json.loads(path.read_text("utf-8"))["key"] == OTHER_KEY


def test_credential_refuses_an_unknown_agent(tmp_path: Path) -> None:
    root = _credential_root(tmp_path)

    for action in ("set", "status", "clear"):
        result = _run_credential(
            root, action, "claude", "--json", stdin=f"{SYNTHETIC_KEY}\n"
        )
        assert result.returncode == 1, _output(result)
        assert _payload(result)["error"] == "unknown_agent", _output(result)
    assert not _secrets_dir(root).exists()
    assert _audit_records(root) == []

    known = _run_credential(root, "status", "codex", "--json")
    assert known.returncode == 0, _output(known)


def _core_limits(pid: int) -> tuple[str, str] | None:
    try:
        text = Path(f"/proc/{pid}/limits").read_text("utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("Max core file size"):
            fields = line.split()
            return (fields[4], fields[5])
    return None


def test_credential_commands_are_not_dumpable(tmp_path: Path) -> None:
    root = _credential_root(tmp_path)
    proc = subprocess.Popen(
        _credential_command(root, "set", "codex", "--json"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        umask=LAX_UMASK,
    )
    try:
        # The command hardens itself before it asks for the value, so a dump
        # of the process that holds the value is impossible from the start.
        deadline = time.monotonic() + HARDEN_TIMEOUT_SECONDS
        while _core_limits(proc.pid) not in (("0", "0"), None):
            assert time.monotonic() < deadline, _core_limits(proc.pid)
            time.sleep(0.05)
        assert _core_limits(proc.pid) == ("0", "0")
        with pytest.raises(PermissionError):
            Path(f"/proc/{proc.pid}/environ").read_bytes()
        stdout, stderr = proc.communicate(
            f"{SYNTHETIC_KEY}\n", timeout=CLI_TIMEOUT_SECONDS
        )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=CLI_TIMEOUT_SECONDS)

    assert proc.returncode == 0, f"stdout:\n{stdout}\nstderr:\n{stderr}"
    assert json.loads(stdout) == {"agent": "codex", "credential": "api_key"}
    assert _stored(root)["kind"] == "api_key"
    # The control: this test user can read its own ordinary child's environ.
    # That file is empty between fork and exec, so wait for the child to
    # arrive instead of reading it once.
    plain = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        environ = Path(f"/proc/{plain.pid}/environ")
        deadline = time.monotonic() + HARDEN_TIMEOUT_SECONDS
        while not environ.read_bytes():
            assert time.monotonic() < deadline, "the control child never started"
            time.sleep(0.05)
    finally:
        plain.kill()
        plain.wait(timeout=CLI_TIMEOUT_SECONDS)


@pytest.mark.parametrize("action", ["set", "clear"])
def test_credential_writes_go_through_the_directory_fd(
    tmp_path: Path, action: str
) -> None:
    root = _credential_root(tmp_path)
    decoy = _mkdir(tmp_path / "decoy", 0o700)
    observer = tmp_path / "observer.jsonl"
    seeded = _run_credential(root, "set", "codex", "--json", stdin=f"{SYNTHETIC_KEY}\n")
    assert seeded.returncode == 0, _output(seeded)
    before = _credential_path(root).read_bytes()

    result = _run_credential(
        root,
        action,
        "codex",
        "--json",
        stdin=f"{OTHER_KEY}\n",
        swap_to=decoy,
        observer=observer,
    )

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "credential_store_unsafe", _output(result)
    assert [line["fault"] for line in _observer_lines(observer)] == ["swap_secrets_dir"]
    # Nothing was written or removed outside the directory that was opened.
    assert _entries(decoy) == []
    moved = _secrets_dir(root).with_name(f"{RUNS_SECRETS_DIR}.moved")
    assert _entries(moved) == [CREDENTIAL_FILE]
    assert (moved / CREDENTIAL_FILE).read_bytes() == before


def _observer_lines(observer: Path) -> list[dict[str, object]]:
    assert observer.is_file() and not observer.is_symlink(), (
        f"the test driver wrote no observer line to {observer}"
    )
    return [json.loads(line) for line in observer.read_text("utf-8").splitlines()]


def _state(path: Path) -> object:
    """What this test user can see of a host path. Only what the credential
    commands would change: this machine's own romper writes under /etc/romper
    and /var/log/romper while it serves its runs, so a timestamp there says
    nothing about the command under test."""
    try:
        info = path.lstat()
    except OSError as error:
        return f"absent ({error.errno})"
    return (info.st_mode, info.st_uid, info.st_gid)


def test_credential_requires_root_and_touches_no_host_path(tmp_path: Path) -> None:
    """The installed CLI, with no temporary root: a credential command without
    root is refused before any path is opened."""
    before = {str(path): _state(path) for path in HOST_PATHS}
    home = _mkdir(tmp_path / "home", 0o700)

    for action in ("set", "status", "clear"):
        result = subprocess.run(
            [str(_romper_executable()), "run", "credential", action, "codex", "--json"],
            input=f"{SYNTHETIC_KEY}\n",
            cwd=home,
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if key not in ("HOME", "TMPDIR")
                },
                "HOME": str(home),
                "TMPDIR": str(home),
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=CLI_TIMEOUT_SECONDS,
        )
        assert result.returncode == 1, _output(result)
        assert _payload(result)["error"] == "requires_root", _output(result)
    # A credential has no local-root mode at all, so the flag does not exist.
    refused = subprocess.run(
        [
            str(_romper_executable()),
            "run",
            "credential",
            "status",
            "codex",
            "--local-root",
            str(home),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
    )
    assert refused.returncode == 2, _output(refused)
    assert {str(path): _state(path) for path in HOST_PATHS} == before
    assert sorted(path.name for path in home.iterdir()) == []


def _lib_sh(tmp_path: Path, script: str) -> subprocess.CompletedProcess[str]:
    program = (
        f"set -euo pipefail\nsource {LIB}\n"
        f"ETC={tmp_path}/etc\nOWNED={tmp_path}/owned\n{script}"
    )
    return subprocess.run(
        ["bash", "-c", program],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
    )


@pytest.mark.parametrize(
    "unknown",
    [
        None,
        "secrets/runs/notes",
        # No agent can have one of these names, and no copy the last two.
        "secrets/runs/Backup Copy.json",
        "secrets/runs/.hidden.json",
        "secrets/runs/backup..old.json",
        f"secrets/runs/{'a' * 65}.json",
        "secrets/runs/.notes.tmp",
        "secrets/runs/.0123456789ABCDEF.tmp",
    ],
)
def test_uninstall_removes_every_run_credential(
    tmp_path: Path, unknown: str | None
) -> None:
    """The store holds one file per agent, a command an operator named
    included, and a crash can leave the copy it was writing. The uninstall
    that deletes romper's secrets leaves none of them, and still leaves a file
    the store never writes."""
    etc = tmp_path / "etc"
    store = etc / "secrets" / RUNS_SECRETS_DIR
    store.mkdir(parents=True)
    agents = [*AGENT_KEYS, "my-agent"]
    held = [store / credential_file(agent) for agent in agents]
    held.append(store / ".0123456789abcdef.tmp")
    for credential in held:
        credential.write_text('{"kind": "none", "generation": 1}\n', encoding="utf-8")
    if unknown:
        (etc / unknown).write_text("keep\n", encoding="utf-8")

    result = _lib_sh(tmp_path, 'own "$ETC" && cleanup_etc')

    assert result.returncode == 0, result.stderr
    assert [path.name for path in held if path.exists()] == []
    if unknown:
        assert (etc / unknown).read_text("utf-8") == "keep\n"
        assert str(etc / unknown) in result.stdout
    else:
        assert not (etc / "secrets").exists()
        assert not etc.exists()


def test_a_failed_write_leaves_no_copy_of_the_credential(tmp_path: Path) -> None:
    """A write that fails once the value is on disk leaves nothing of it: the
    temporary file it was writing is removed on the way out, so no copy of a
    credential survives under a name nothing publishes."""
    root = _credential_root(tmp_path)

    result = _run_credential(
        root, "set", "codex", stdin=f"{SYNTHETIC_KEY}\n", fail_the_sync=True
    )

    assert result.returncode == 1, _output(result)
    assert SYNTHETIC_KEY not in result.stdout + result.stderr
    assert _entries(_secrets_dir(root)) == []
    for path in _secrets_dir(root).rglob("*"):
        assert SYNTHETIC_KEY.encode("utf-8") not in path.read_bytes(), path


def test_clear_removes_a_temporary_credential_an_earlier_write_left(
    tmp_path: Path,
) -> None:
    """A temporary file an earlier write left holds a credential nothing can
    reach but still holds it. Every write takes the directory's own lock, so no
    other write can be in flight: a `set` or a `clear` sweeps what is there."""
    root = _credential_root(tmp_path)
    secrets = _secrets_dir(root)
    secrets.mkdir(mode=0o700)
    stale = secrets / ".0123456789abcdef.tmp"
    stale.write_text(
        json.dumps({"kind": "api_key", "key": SYNTHETIC_KEY, "generation": 1}),
        encoding="utf-8",
    )
    stale.chmod(0o600)

    cleared = _run_credential(root, "clear", "codex", "--json")

    assert cleared.returncode == 0, _output(cleared)
    assert _entries(secrets) == [CREDENTIAL_FILE]
    assert _stored(root) == {"kind": "none", "generation": 1}


def test_status_refuses_a_stored_credential_whose_kind_is_not_a_name(
    tmp_path: Path,
) -> None:
    """A stored file root wrote is still parsed where it is read: a kind that
    is not a name at all is refused as unreadable, not as a traceback."""
    root = _credential_root(tmp_path)
    secrets = _secrets_dir(root)
    secrets.mkdir(mode=0o700)
    path = _credential_path(root)
    path.write_text(
        json.dumps({"kind": [], "auth": {}, "generation": 1}) + "\n", encoding="utf-8"
    )
    path.chmod(0o600)

    result = _run_credential(root, "status", "codex", "--json")

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "credential_unreadable", _output(result)
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    "body",
    [b"[" * 15_000 + b"]" * 15_000, b'{"generation":' + b"1" * 5000 + b"}"],
    ids=["nesting past the parser", "a number past the parser"],
)
def test_status_refuses_a_stored_credential_the_parser_cannot_read(
    tmp_path: Path, body: bytes
) -> None:
    """The same rule for a shape the parser builds no value from: nesting it
    cannot walk, or a number of more digits than it converts, inside the
    stored bound, is refused as unreadable, so `status` and `clear` answer
    instead of ending in a traceback (FC-4)."""
    root = _credential_root(tmp_path)
    secrets = _secrets_dir(root)
    secrets.mkdir(mode=0o700)
    path = _credential_path(root)
    path.write_bytes(body + b"\n")
    path.chmod(0o600)

    result = _run_credential(root, "status", "codex", "--json")

    assert result.returncode == 1, _output(result)
    assert _payload(result)["error"] == "credential_unreadable", _output(result)
    assert "Traceback" not in result.stderr

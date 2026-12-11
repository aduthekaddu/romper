"""`romper run agents`: whether a real Codex worker could run here, and why not.

The readiness report is the host's own answer, so these tests drive the real
CLI in host mode on a temporary root, through
`tests/_runs_cli_credential_driver.py`, with this test user standing in for
root. Nothing here touches `/etc/romper` or `/var/lib/romper`.

Nothing in this file runs a handshake: a root with no sandbox copy cannot
start one, so every report here carries `sandbox_unavailable` and names the
prerequisites that are missing beside it. The handshake itself, which needs
real bubblewrap, is in `tests/test_runs_agents_sandbox_e2e.py`.

The first test drives the pinned stand-in binary `tests/fixtures/fake_codex`
on its own, with no romper in the way, so a later report that reads its answers
back is read against a fixture whose own behaviour is pinned here.
"""

import hashlib
import json
import subprocess
from pathlib import Path

from test_runs_credential_e2e import CLI_TIMEOUT_SECONDS, SYNTHETIC_KEY, _output

FAKE_CODEX = Path(__file__).resolve().parent / "fixtures" / "fake_codex"
LOG_DIR_ENV = "ROMPER_FAKE_CODEX_LOG"
REPORT_FILE = "fake-codex.jsonl"
EPHEMERAL_ARGV = (
    "-c",
    "check_for_update_on_startup=false",
    "-c",
    'cli_auth_credentials_store="ephemeral"',
    "app-server",
)


def _fake_codex(
    log_dir: Path, *args: str, frames: list[dict], env: dict[str, str] | None = None
) -> tuple[list[dict], subprocess.CompletedProcess[str]]:
    """Drive the stand-in binary the way the readiness probe does, and return
    the frames it answered with."""
    text = "".join(json.dumps(frame) + "\n" for frame in frames)
    result = subprocess.run(
        [str(FAKE_CODEX), *args],
        input=text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        env={
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
            LOG_DIR_ENV: str(log_dir),
            **(env or {}),
        },
    )
    replies = [json.loads(line) for line in result.stdout.splitlines() if line]
    return replies, result


def _reports(log_dir: Path) -> list[dict]:
    path = log_dir / REPORT_FILE
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def test_fake_codex_answers_the_handshake_and_reports_what_it_saw(
    tmp_path: Path,
) -> None:
    """The pinned stand-in answers the three handshake requests, records the
    key as a digest and never as itself, and reports the argv and the world the
    sandbox gave it."""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    replies, result = _fake_codex(
        log_dir,
        *EPHEMERAL_ARGV,
        frames=[
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "romper", "version": "0.1.0"}},
            },
            {"jsonrpc": "2.0", "method": "initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/login/start",
                "params": {"type": "apiKey", "apiKey": SYNTHETIC_KEY},
            },
            {"jsonrpc": "2.0", "id": 3, "method": "account/read", "params": {}},
        ],
        env={"CODEX_HOME": str(tmp_path / "home")},
    )
    assert result.returncode == 0, _output(result)
    assert [reply["id"] for reply in replies] == [1, 2, 3], _output(result)
    assert set(replies[0]["result"]) == {
        "codexHome",
        "platformFamily",
        "platformOs",
        "userAgent",
    }
    assert replies[1]["result"] == {}
    assert replies[2]["result"] == {
        "account": {"type": "apiKey"},
        "requiresOpenaiAuth": True,
    }

    report = _reports(log_dir)
    assert len(report) == 1, report
    assert report[0]["settings"] == {
        "check_for_update_on_startup": "false",
        "cli_auth_credentials_store": '"ephemeral"',
    }
    assert report[0]["argv"][1:] == list(EPHEMERAL_ARGV)
    assert report[0]["env"]["CODEX_HOME"] == str(tmp_path / "home")
    assert report[0]["held"] is False
    login = [frame for frame in report[0]["frames"] if frame["method"].startswith("ac")]
    assert [frame["method"] for frame in login] == [
        "account/login/start",
        "account/read",
    ]
    assert login[0]["login_type"] == "apiKey"
    assert login[0]["key_length"] == len(SYNTHETIC_KEY)
    assert (
        login[0]["key_sha256"]
        == hashlib.sha256(SYNTHETIC_KEY.encode("utf-8")).hexdigest()
    )
    # The key itself reaches no line of the report.
    assert SYNTHETIC_KEY not in (log_dir / REPORT_FILE).read_text("utf-8")


def test_fake_codex_refuses_an_argv_the_handshake_would_not_send(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    _, result = _fake_codex(log_dir, "login", frames=[])
    assert result.returncode != 0, _output(result)
    assert "unexpected arguments" in result.stderr
    assert _reports(log_dir) == []


def test_fake_codex_can_be_asked_to_refuse_the_account_read(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    (log_dir / "fail-account-read").write_text("", encoding="utf-8")
    replies, result = _fake_codex(
        log_dir,
        *EPHEMERAL_ARGV,
        frames=[{"jsonrpc": "2.0", "id": 3, "method": "account/read", "params": {}}],
    )
    assert result.returncode == 0, _output(result)
    assert replies[0]["error"]["code"] == -32600
    assert "result" not in replies[0]
    assert len(_reports(log_dir)) == 1

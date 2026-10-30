import io
import json
from decimal import Decimal

import pytest

from romper.cli import main
from romper.usage.quota import CLAUDE_CAPTURE
from romper.usage.store import Ledger


def test_usage_cli_refresh_show_and_plan_use_real_ledger(tmp_path, capsys):
    home = tmp_path / "agent-home"
    transcript = home / ".claude/projects/example/session.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-10-29T10:30:00Z",
                "requestId": "cli-request",
                "message": {
                    "id": "cli-message",
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                },
            }
        )
        + "\n"
    )
    database = tmp_path / "usage.sqlite3"
    refresh = ["usage", "refresh", "--home", str(home), "--database", str(database)]
    assert main(refresh) == 0
    assert "Added 1" in capsys.readouterr().out
    assert main(refresh) == 0
    assert "unchanged 1" in capsys.readouterr().out
    assert (
        main(
            [
                "usage",
                "plan",
                "claude",
                "20",
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "usage",
                "show",
                "--database",
                str(database),
                "--start",
                "2026-10-29",
                "--end",
                "2026-10-30",
                "--agent",
                "claude",
                "--json",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["totals"]["input"] == 100
    assert report["totals"]["output"] == 20
    assert report["value"][0]["monthly_usd"] == "20"


@pytest.mark.parametrize(
    "default,readable", [(True, False), (True, True), (False, True)]
)
def test_usage_show_requests_privilege_only_for_unreadable_default(
    tmp_path, monkeypatch, capsys, default, readable
):
    from romper.commands import usage

    database = tmp_path / "usage.sqlite3"
    Ledger(database).set_plan("claude", Decimal(20))
    monkeypatch.setattr(
        usage, "DATABASE", database if default else tmp_path / "default"
    )
    monkeypatch.setattr(usage.os, "access", lambda path, mode: readable)
    elevations = []

    def become_root():
        elevations.append(True)
        database.chmod(0o640)

    monkeypatch.setattr(usage.services, "become_root", become_root)
    if not readable:
        database.chmod(0)
    try:
        arguments = ["usage", "show", "--agent", "claude", "--json"]
        if not default:
            arguments += ["--database", str(database)]
        assert main(arguments) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["value"][0]["monthly_usd"] == "20"
        assert elevations == ([True] if default and not readable else [])
    finally:
        database.chmod(0o640)


def test_statusline_stores_only_normalized_quota_fields(tmp_path, monkeypatch, capsys):
    marker = "synthetic-private-text"
    payload = json.dumps(
        {
            "cwd": "/private/example",
            "transcript_path": "/private/example.jsonl",
            "private_text": marker,
            "rate_limits": {
                "five_hour": {"used_percentage": 25, "resets_at": 1900000000},
            },
        }
    ).encode()
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(payload)))
    assert main(["usage", "statusline", "--home", str(tmp_path)]) == 0
    saved = (tmp_path / CLAUDE_CAPTURE).read_text()
    assert marker not in saved
    assert "/private" not in saved
    assert "25" in saved
    assert (tmp_path / CLAUDE_CAPTURE).stat().st_mode & 0o777 == 0o600
    assert capsys.readouterr().out == ""


def test_sync_refuses_noninteractive_secret_entry_before_collecting(
    tmp_path, monkeypatch, capsys
):
    from romper.commands import sync

    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    def fail_collect(*args, **kwargs):
        raise AssertionError("source collection must follow private secret entry")

    monkeypatch.setattr(sync, "collect", fail_collect)
    assert main(["sync", "https://proof.ts.net:8443", "--home", str(tmp_path)]) == 1
    assert "private terminal" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []

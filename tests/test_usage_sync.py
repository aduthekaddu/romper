import hashlib
import http.client
import io
import json
import threading
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

from romper.mcp.audit import Audit
from romper.mcp.server import create_app
from romper.mcp.tokens import Tokens
from romper.sync import MAX_BYTES, SyncError, decode_batch, encode_batch, sync_url
from romper.usage.model import (
    MAX_COUNT,
    Batch,
    Counts,
    Coverage,
    Quota,
    QuotaWindow,
    Record,
)
from romper.usage.store import Ledger


class Bearer(str):
    def __repr__(self):
        return "<ephemeral bearer>"


def batch(*, input_tokens=7):
    now = datetime.now(UTC)
    return Batch(
        (
            Record(
                "codex",
                hashlib.sha256(b"usage-sync-proof").hexdigest(),
                "gpt-5.4",
                now.replace(minute=0, second=0, microsecond=0),
                Counts(input_tokens, 3, 2, 0),
                now,
            ),
        ),
        (Coverage("codex", "complete", "", now),),
        (
            Quota(
                "codex",
                "known",
                "codex-session",
                now,
                (QuotaWindow("primary", 27.5, now + timedelta(hours=2)),),
            ),
        ),
        now,
    )


@pytest.fixture
def private(tmp_path):
    tokens = Tokens(tmp_path / "tokens")
    desktop_bearer = Bearer(tokens.add("desktop"))
    usage_bearer = Bearer(tokens.add("mac", scope="usage-sync"))
    ledger = Ledger(tmp_path / "usage.sqlite3")
    ledger.ingest("host", batch(input_tokens=11))
    app = create_app(tokens, Audit(tmp_path / "audit.jsonl"), object(), ledger=ledger)
    with TestClient(app) as client:
        client.headers["host"] = "127.0.0.1:8782"
        yield client, tokens, ledger, desktop_bearer, usage_bearer


def post(client, bearer, payload=None, **headers):
    return client.post(
        "/usage-sync",
        content=encode_batch(batch()) if payload is None else payload,
        headers={
            "authorization": f"Bearer {bearer}",
            "content-type": "application/json",
            **headers,
        },
    )


def test_tokens_keep_legacy_mcp_scope_and_usage_scope_separate(tmp_path):
    tokens = Tokens(tmp_path / "tokens")
    old = Bearer(tokens.add("legacy"))
    usage = Bearer(tokens.add("mac", scope="usage-sync"))
    assert tokens.authenticate(old) == "legacy"
    assert tokens.authenticate(old, scope="usage-sync") is None
    assert tokens.authenticate(usage) is None
    assert tokens.authenticate(usage, scope="usage-sync") == "mac"
    saved = (tokens.directory / "mac.sha256").read_text()
    assert usage not in saved
    assert json.loads(saved)["scope"] == "usage-sync"
    tokens.revoke("mac")
    assert tokens.authenticate(usage, scope="usage-sync") is None


def test_sync_uses_token_machine_and_repeat_does_not_double_counts(private):
    client, _, ledger, _, usage = private
    first = post(client, usage)
    assert first.status_code == 200
    assert first.json()["totals"]["input"] == 18
    assert post(client, usage).status_code == 200
    report = ledger.report()
    assert report["totals"]["input"] == 18
    assert {row["machine"] for row in report["buckets"]} == {"host", "sync-mac"}


def test_cross_scope_tokens_and_revocation_refuse_next_request(private):
    client, tokens, _, desktop, usage = private
    assert post(client, desktop).status_code == 401
    assert (
        client.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {usage}"}
        ).status_code
        == 401
    )
    tokens.revoke("mac")
    assert post(client, usage).status_code == 401


def test_sync_rejects_machine_selection_before_changing_ledger(private):
    client, _, ledger, _, usage = private
    payload = json.loads(encode_batch(batch()))
    payload["machine"] = "host"
    assert post(client, usage, json.dumps(payload).encode()).status_code == 400
    assert ledger.report()["totals"]["input"] == 11


@pytest.mark.parametrize(
    ("header", "value", "status"),
    [
        ("host", "foreign.example.com", 421),
        ("host", "localhost:9999", 421),
        ("origin", "https://foreign.example.com", 403),
        ("content-type", "text/plain", 415),
        ("content-length", str(MAX_BYTES + 1), 413),
    ],
)
def test_sync_validates_request_boundary_before_writes(private, header, value, status):
    client, _, ledger, _, usage = private
    assert post(client, usage, **{header: value}).status_code == status
    assert ledger.report()["totals"]["input"] == 11


def test_unix_proxy_host_and_configured_origin_are_accepted(private):
    client, _, _, _, usage = private
    assert (
        post(
            client, usage, host="localhost", origin="https://TAILNET_HOST:8443"
        ).status_code
        == 200
    )


def test_duplicate_authorization_headers_fail(private):
    client, _, _, _, usage = private
    response = client.post(
        "/usage-sync",
        content=encode_batch(batch()),
        headers=[
            ("Authorization", f"Bearer {usage}"),
            ("Authorization", f"Bearer {usage}"),
            ("Content-Type", "application/json"),
        ],
    )
    assert response.status_code == 401


def test_wire_round_trip_contains_only_normalized_usage():
    original = batch()
    encoded = encode_batch(original)
    assert asdict(decode_batch(encoded)) == asdict(original)
    assert b"machine" not in encoded
    assert b"prompt" not in encoded
    assert b"path" not in encoded


def test_wire_round_trip_accepts_coverage_and_quota_for_all_agents():
    agents = (
        "claude",
        "codex",
        "opencode",
        "grok",
        "hermes",
        "cursor",
        "agy",
        "cursor-agent",
    )
    now = datetime.now(UTC)
    original = Batch(
        (),
        tuple(Coverage(agent, "unknown", "", now) for agent in agents),
        tuple(Quota(agent, "unknown", "unknown", now) for agent in agents),
        now,
    )
    assert decode_batch(encode_batch(original)) == original


@pytest.mark.parametrize("input_tokens", [10**12 + 1, MAX_COUNT])
def test_wire_accepts_counts_from_local_parser(tmp_path, input_tokens):
    from romper.usage.parsers import codex

    now = datetime.now(UTC)
    source = tmp_path / ".codex/sessions/usage.jsonl"
    source.parent.mkdir(parents=True)
    counters = {"input_tokens": input_tokens, "output_tokens": 0}
    rows = [
        {"type": "session_meta", "payload": {"id": "proof", "model": "gpt-5.4"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": counters, "last_token_usage": counters},
            },
        },
    ]
    source.write_text(
        "".join(json.dumps(row | {"timestamp": now.isoformat()}) + "\n" for row in rows)
    )
    records, coverage, _ = codex.scan(tmp_path, now)
    assert coverage.status == "complete"
    original = Batch(tuple(records), (coverage,), (), now)
    decoded = decode_batch(encode_batch(original))
    assert decoded == original
    assert decoded.records[0].counts.input == input_tokens


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("input", True),
        ("input", MAX_COUNT + 1),
        ("output", -1),
        ("cache_read", 1.5),
        ("cache_write", "10"),
    ],
)
def test_wire_rejects_invalid_token_counts(field, value):
    payload = json.loads(encode_batch(batch()))
    payload["records"][0]["counts"][field] = value
    with pytest.raises(SyncError):
        decode_batch(json.dumps(payload).encode())


def test_wire_rejects_duplicate_fields_and_non_utc_time():
    with pytest.raises(SyncError):
        decode_batch(b'{"schema":1,"schema":1}')
    payload = json.loads(encode_batch(batch()))
    payload["collected_at"] = "2026-10-29T10:00:00+01:00"
    with pytest.raises(SyncError):
        decode_batch(json.dumps(payload).encode())


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://proof.ts.net:8443",
        "https://example.com:8443",
        "https://ts.net",
        "https://proof.ts.net/usage-sync",
        "https://user" + "@proof.ts.net:8443",
        "https://proof.ts.net:8443?token=value",
        "https://proof.ts.net:8443#secret",
        "https://proof.ts.net:99999",
        "https://proof.ts.net:8443/../",
    ],
)
def test_manual_sync_only_accepts_tailnet_https_roots(endpoint):
    with pytest.raises(SyncError):
        sync_url(endpoint)


def test_manual_sync_appends_only_fixed_private_path():
    assert (
        sync_url("https://proof.ts.net:8443/") == "https://proof.ts.net:8443/usage-sync"
    )


def test_sync_cli_handles_malformed_http_status(tmp_path, monkeypatch, capsys):
    from romper.cli import main
    from romper.commands import sync

    class ResponseSocket:
        def makefile(self, *args, **kwargs):
            return io.BytesIO(b"NOT-HTTP\r\n\r\n")

        def sendall(self, data):
            pass

        def close(self):
            pass

    def connect(connection):
        connection.sock = ResponseSocket()

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    monkeypatch.setattr("urllib.request.getproxies", dict)
    monkeypatch.setattr(sync.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        sync.getpass, "getpass", lambda prompt: Bearer("synthetic-bearer")
    )
    monkeypatch.setattr(sync, "collect", lambda home: batch())
    assert main(["sync", "https://proof.ts.net:8443", "--home", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "romper: sync failed" in output.err
    assert "Traceback" not in output.err


def test_transport_does_not_forward_bearer_through_redirect(monkeypatch):
    from romper import sync

    visits = []

    class Target(BaseHTTPRequestHandler):
        def do_POST(self):
            visits.append("target")
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            visits.append("source")
            self.send_response(307)
            self.send_header(
                "Location", f"http://127.0.0.1:{target.server_port}/foreign"
            )
            self.end_headers()

        def log_message(self, *args):
            pass

    source = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threads = [
        threading.Thread(target=server.serve_forever) for server in (source, target)
    ]
    for thread in threads:
        thread.start()
    monkeypatch.setattr(
        sync,
        "sync_url",
        lambda endpoint: f"http://127.0.0.1:{source.server_port}/usage-sync",
    )
    try:
        with pytest.raises(SyncError):
            sync.synchronize(
                "https://proof.ts.net:8443", Bearer("synthetic-bearer"), batch()
            )
        assert visits == ["source"]
    finally:
        for server in (source, target):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)

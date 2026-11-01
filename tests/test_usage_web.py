import hashlib
import json
from datetime import UTC, datetime

import pytest
from starlette.testclient import TestClient

from romper.usage.model import Batch, Counts, Coverage, Record
from romper.usage.store import Ledger
from romper.web.server import create_app


@pytest.fixture
def public(tmp_path, monkeypatch):
    monkeypatch.setenv("ROMPER_HOSTNAME", "romper.example.com")
    database = tmp_path / "usage.sqlite3"
    now = datetime.now(UTC)
    ledger = Ledger(database)
    ledger.ingest(
        "host",
        Batch(
            (
                Record(
                    "claude",
                    hashlib.sha256(b"web-usage-proof").hexdigest(),
                    "claude-sonnet-4-6",
                    now,
                    Counts(100, 20, 30, 40),
                    now,
                ),
            ),
            (Coverage("claude", "complete", "", now),),
            (),
            now,
        ),
    )
    with TestClient(create_app(database), base_url="http://localhost") as client:
        yield client, database


def test_public_app_serves_usage_page_and_read_only_report(public):
    client, database = public
    before = database.read_bytes()
    mode = database.stat().st_mode
    response = client.get("/romper/usage")
    assert response.status_code == 200
    assert "Usage" in response.text
    assert " style=" not in response.text
    assert "{{NONCE}}" not in response.text
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert client.head("/romper/usage").status_code == 200
    report = client.get("/romper/api/usage?agent=claude&period=hour")
    assert report.status_code == 200
    assert report.json()["totals"]["input"] == 100
    assert report.json()["buckets"][0]["cache_write"] == 40
    assert database.read_bytes() == before
    assert database.stat().st_mode == mode


def test_browser_app_exposes_no_mutation_routes(public):
    client, database = public
    before = database.read_bytes()
    assert client.post("/romper/api/usage", json={}).status_code == 405
    assert client.post("/usage-sync", json={}).status_code == 404
    assert client.post("/romper/usage-sync", json={}).status_code == 404
    assert client.post("/mcp", json={}).status_code == 404
    assert database.read_bytes() == before


@pytest.mark.parametrize(
    "query",
    [
        "period=year",
        "start=invalid",
        "start=0001-01-01T00:00:00%2B01:00",
        "end=9999-12-31T23:59:59-01:00",
        "period=hour&period=day",
        "unexpected=value",
    ],
)
def test_public_report_rejects_invalid_or_duplicate_filters(public, query):
    client, _ = public
    response = client.get("/romper/api/usage?" + query)
    assert response.status_code == 400
    assert response.json() == {"error": "invalid usage filters"}


def test_reading_uninstalled_ledger_creates_nothing(tmp_path):
    database = tmp_path / "missing/usage.sqlite3"
    with TestClient(create_app(database), base_url="http://localhost") as client:
        response = client.get("/romper/api/usage")
    assert response.status_code == 503
    assert not database.parent.exists()


def test_public_index_redirects_within_access_path(public):
    client, _ = public
    for path in ("/romper", "/romper/"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "/romper/usage"


@pytest.mark.parametrize(
    "path", ["/romper", "/romper/", "/romper/usage", "/romper/api/usage"]
)
@pytest.mark.parametrize("hostname", ["attacker.example.com", "localhost.example.com"])
def test_public_routes_reject_rebinding_hosts(public, path, hostname):
    client, _ = public
    response = client.get(path, headers={"Host": hostname}, follow_redirects=False)
    assert response.status_code == 400
    assert "buckets" not in response.text
    assert "Usage" not in response.text


@pytest.mark.parametrize(
    "hostname", ["localhost:8783", "127.0.0.1:18783", "romper.example.com"]
)
def test_public_routes_accept_configured_and_loopback_hosts(public, hostname):
    client, _ = public
    assert client.get("/romper/usage", headers={"Host": hostname}).status_code == 200
    response = client.get("/romper/api/usage", headers={"Host": hostname})
    assert response.status_code == 200
    assert response.json()["totals"]["input"] == 100


def test_report_models_remain_json_data(public):
    client, database = public
    now = datetime.now(UTC)
    Ledger(database).ingest(
        "sync-mac",
        Batch(
            (
                Record(
                    "codex",
                    hashlib.sha256(b"untrusted-model").hexdigest(),
                    '<img src=x onerror="alert(1)">',
                    now,
                    Counts(1),
                    now,
                ),
            ),
            (),
            (),
            now,
        ),
    )
    response = client.get("/romper/api/usage")
    assert any(
        row["model"].startswith("<img")
        for row in json.loads(response.content)["buckets"]
    )
    assert '<img src=x onerror="alert(1)">' not in client.get("/romper/usage").text

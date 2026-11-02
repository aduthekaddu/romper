from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from romper.desktop import DesktopError
from romper.wall import Wall
from romper.web.server import create_app

START = datetime(2026, 11, 15, 12, tzinfo=UTC)


class Fake:
    def __init__(self):
        self.now = START
        self.captures = 0
        self.broken = False
        self.duration = timedelta(0)

    def capture(self) -> bytes:
        if self.broken:
            raise DesktopError("the desktop is not running")
        self.now += self.duration
        self.captures += 1
        return b"\x89PNG" + bytes([self.captures])

    def wall(self) -> Wall:
        return Wall(
            readers={"health": lambda: {"cpu_percent": 3.5}, "usage": lambda: None},
            capture=self.capture,
            clock=lambda: self.now,
        )


@pytest.fixture
def fake():
    return Fake()


@pytest.fixture
def client(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("ROMPER_HOSTNAME", "romper.example.com")
    app = create_app(tmp_path / "usage.sqlite3", wall=fake.wall())
    with TestClient(app, base_url="http://localhost") as client:
        yield client


def test_wall_page_is_the_romper_index(client):
    response = client.get("/romper/", follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'id="wall"' in response.text
    assert "{{NONCE}}" not in response.text
    assert response.headers["cache-control"] == "no-store"
    policy = response.headers["content-security-policy"]
    assert "img-src blob:" in policy
    assert "frame-ancestors 'none'" in policy
    nonce = policy.split("'nonce-", 1)[1].split("'", 1)[0]
    assert f'nonce="{nonce}"' in response.text


def test_bare_romper_path_redirects_to_the_wall(client):
    response = client.get("/romper", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/romper/"


def test_wall_api_returns_the_snapshot_uncached(client):
    response = client.get("/romper/api/wall")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["generated_at"] == "2026-11-15T12:00:00Z"
    [machine] = body["machines"]
    assert machine["id"] == "host"
    assert machine["health"] == {"cpu_percent": 3.5}
    assert machine["usage"] is None


def test_thumbnail_is_a_png_with_its_capture_time(client, fake):
    response = client.get("/romper/api/wall/machines/host/thumbnail")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-romper-captured-at"] == "2026-11-15T12:00:00Z"
    assert response.content == b"\x89PNG\x01"


def test_thumbnail_for_an_unknown_machine_is_not_found(client, fake):
    response = client.get("/romper/api/wall/machines/other/thumbnail")
    assert response.status_code == 404
    assert fake.captures == 0


def test_thumbnail_reports_a_stopped_desktop(client, fake):
    fake.broken = True
    response = client.get("/romper/api/wall/machines/host/thumbnail")
    assert response.status_code == 503
    assert response.json() == {"error": "desktop unavailable"}
    assert "not running" not in response.text


def test_thumbnail_requests_within_two_seconds_share_one_capture(client, fake):
    first = client.get("/romper/api/wall/machines/host/thumbnail")
    fake.now = START + timedelta(seconds=1.9)
    second = client.get("/romper/api/wall/machines/host/thumbnail")
    assert fake.captures == 1
    assert second.content == first.content
    assert second.headers["x-romper-captured-at"] == "2026-11-15T12:00:00Z"
    fake.now = START + timedelta(seconds=2)
    third = client.get("/romper/api/wall/machines/host/thumbnail")
    assert fake.captures == 2
    assert third.headers["x-romper-captured-at"] == "2026-11-15T12:00:02Z"


def test_a_slow_capture_is_still_shared_by_the_next_request(client, fake):
    fake.duration = timedelta(seconds=3)
    first = client.get("/romper/api/wall/machines/host/thumbnail")
    second = client.get("/romper/api/wall/machines/host/thumbnail")
    assert fake.captures == 1
    assert second.headers["x-romper-captured-at"] == "2026-11-15T12:00:03Z"
    assert second.content == first.content


def test_nothing_is_captured_without_a_request(client, fake):
    client.get("/romper/")
    client.get("/romper/api/wall")
    assert fake.captures == 0


@pytest.mark.parametrize(
    "path",
    ["/romper/", "/romper/api/wall", "/romper/api/wall/machines/host/thumbnail"],
)
def test_wall_routes_reject_rebinding_hosts(client, fake, path):
    response = client.get(path, headers={"Host": "attacker.example.com"})
    assert response.status_code == 400
    assert fake.captures == 0

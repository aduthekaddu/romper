import base64
import hashlib
import json

import pytest

MARKER = "romper-audit-redaction-proof"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF1kAAAAASUVORK5CYII="
)


class Bearer(str):
    def __repr__(self):
        return "<ephemeral bearer>"


class Desktop:
    def __init__(self):
        self.calls = []

    def screenshot(self):
        self.calls.append(("screenshot", {}))
        return PNG

    def click(self, **arguments):
        self.calls.append(("click", arguments))

    def type(self, **arguments):
        self.calls.append(("type", arguments))

    def key(self, **arguments):
        self.calls.append(("key", arguments))

    def scroll(self, **arguments):
        self.calls.append(("scroll", arguments))

    def launch_app(self, **arguments):
        self.calls.append(("launch_app", arguments))
        return "1234"


@pytest.fixture
def endpoint(tmp_path):
    from starlette.testclient import TestClient

    from romper.mcp.audit import Audit
    from romper.mcp.server import create_app
    from romper.mcp.tokens import Tokens

    tokens = Tokens(tmp_path / "tokens")
    bearer = Bearer(tokens.add("proof-client"))
    audit = Audit(tmp_path / "audit.jsonl")
    desktop = Desktop()
    with TestClient(
        create_app(tokens, audit, desktop, tailnet_host="node.example.com")
    ) as client:
        client.headers.update(
            {"host": "127.0.0.1:8782", "accept": "application/json, text/event-stream"}
        )
        yield client, tokens, bearer, audit.path, desktop


def call(client, bearer, method="tools/list", params=None):
    headers = {"authorization": f"Bearer {bearer}"} if bearer is not None else {}
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=headers,
    )


def test_http_requires_bearer_and_revocation_applies_on_next_request(endpoint):
    client, tokens, bearer, _, _ = endpoint
    assert call(client, None).status_code == 401
    assert call(client, "incorrect").status_code == 401
    response = call(client, bearer)
    assert response.status_code == 200
    assert {t["name"] for t in response.json()["result"]["tools"]} == {
        "screenshot",
        "click",
        "type",
        "key",
        "scroll",
        "launch_app",
        "move",
        "double_click",
        "triple_click",
        "drag",
        "windows",
        "clipboard",
        "a11y_tree",
        "a11y_action",
        "exec",
        "display_create",
        "display_list",
        "display_stop",
        "record_start",
        "record_stop",
        "record_list",
    }
    tokens.revoke("proof-client")
    assert call(client, bearer).status_code == 401


def test_type_is_audited_with_length_and_digest_without_raw_text(endpoint):
    client, _, bearer, path, desktop = endpoint
    response = call(
        client, bearer, "tools/call", {"name": "type", "arguments": {"text": MARKER}}
    )
    assert response.status_code == 200
    assert not response.json()["result"].get("isError", False)
    assert desktop.calls == [("type", {"text": MARKER})]
    assert MARKER not in path.read_text()
    event = json.loads(path.read_text())
    assert event["token"] == "proof-client"
    assert event["tool"] == "type"
    assert event["arguments"]["text"] == {
        "length": len(MARKER),
        "sha256": hashlib.sha256(MARKER.encode()).hexdigest(),
    }
    assert path.stat().st_mode & 0o777 == 0o600


def test_screenshot_returns_png_image_content(endpoint):
    client, _, bearer, _, desktop = endpoint
    response = call(
        client, bearer, "tools/call", {"name": "screenshot", "arguments": {}}
    )
    content = response.json()["result"]["content"][0]
    assert content["type"] == "image"
    assert content["mimeType"] == "image/png"
    assert base64.b64decode(content["data"]) == PNG
    assert desktop.calls == [("screenshot", {})]


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("type", {"text": MARKER, "extra": MARKER}),
        ("type", {"text": [MARKER]}),
        ("key", {"keys": "--window"}),
        ("scroll", {"direction": "down", "amount": -1}),
        ("click", {"x": True, "y": 2}),
        ("shell", {"command": MARKER}),
    ],
)
def test_invalid_calls_are_audited_without_echoing_supplied_text(
    endpoint, name, arguments
):
    client, _, bearer, path, desktop = endpoint
    response = call(
        client, bearer, "tools/call", {"name": name, "arguments": arguments}
    )
    assert response.status_code == 200
    assert response.json()["result"]["isError"]
    assert desktop.calls == []
    assert MARKER not in path.read_text()
    assert MARKER not in response.text
    assert json.loads(path.read_text())["tool"] == name


def test_audit_failure_refuses_the_desktop_effect(endpoint, monkeypatch):
    from romper.mcp.audit import Audit

    client, _, bearer, _, desktop = endpoint

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Audit, "record", fail)
    response = call(
        client, bearer, "tools/call", {"name": "click", "arguments": {"x": 10, "y": 20}}
    )
    assert response.json()["result"]["isError"]
    assert desktop.calls == []


def test_host_and_origin_checks_allow_only_configured_names(endpoint):
    client, _, bearer, _, _ = endpoint
    client.headers["host"] = "node.example.com:8443"
    assert call(client, bearer).status_code == 200
    client.headers["origin"] = "https://node.example.com:8443"
    assert call(client, bearer).status_code == 200
    client.headers["origin"] = "https://foreign.example.com"
    assert call(client, bearer).status_code == 403
    del client.headers["origin"]
    client.headers["host"] = "foreign.example.com"
    assert call(client, bearer).status_code == 421


def test_tailscale_unix_proxy_accepts_exact_localhost_with_configured_origin(endpoint):
    client, _, bearer, _, _ = endpoint
    client.headers["host"] = "localhost"
    client.headers["origin"] = "https://node.example.com:8443"

    assert call(client, bearer).status_code == 200
    assert call(client, None).status_code == 401

    client.headers["origin"] = "https://foreign.example.com"
    assert call(client, bearer).status_code == 403
    client.headers["origin"] = "http://localhost:9999"
    assert call(client, bearer).status_code == 403


@pytest.mark.parametrize(
    "host", ["localhost:9999", "foreign.example.com", "node.example.com:9999"]
)
def test_unix_proxy_host_support_does_not_allow_other_hosts_or_ports(endpoint, host):
    client, _, bearer, _, _ = endpoint
    client.headers["host"] = host
    client.headers["origin"] = "https://node.example.com:8443"

    assert call(client, bearer).status_code == 421

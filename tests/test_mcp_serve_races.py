import copy
import json
import socketserver
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Thread

import pytest

from romper.mcp import serve

HOST = "node.example.com"


class Tailscale:
    def __init__(self):
        self.value = {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {f"{HOST}:443": {"Handlers": {"/": {"Text": "preexisting"}}}},
        }
        self.version = 0
        self.after_snapshot = None
        self.competing = None
        self.send_etag = True
        self.posts = 0
        self.fail_readback_after_post = False
        self.fail_next_readback = False

    def snapshot(self):
        value, etag = copy.deepcopy(self.value), str(self.version)
        callback, self.after_snapshot = self.after_snapshot, None
        if callback:
            callback()
        return value, etag

    def compete(self, port, handler):
        def change():
            self.value.setdefault("TCP", {})[str(port)] = {"HTTPS": True}
            self.value.setdefault("Web", {})[f"{HOST}:{port}"] = {
                "Handlers": {"/": handler}
            }
            self.version += 1
            self.competing = copy.deepcopy(self.value)

        self.after_snapshot = change

    def __call__(self, argv, **kwargs):
        if argv[1:] == ["status", "--json"]:
            value = {"BackendState": "Running", "Self": {"DNSName": HOST + "."}}
        elif argv[1:] == ["serve", "status", "--json"]:
            value, _ = self.snapshot()
        else:
            port = next(a.split("=", 1)[1] for a in argv if a.startswith("--https="))
            name = f"{HOST}:{port}"
            if argv[-1] == "off":
                self.value["TCP"].pop(port, None)
                self.value["Web"].pop(name, None)
            else:
                self.value.setdefault("TCP", {})[port] = {"HTTPS": True}
                self.value.setdefault("Web", {})[name] = {
                    "Handlers": {"/": {"Proxy": argv[-1]}}
                }
            self.version += 1
            value = {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")


@pytest.fixture
def publication(tmp_path, monkeypatch):
    state = Tailscale()

    class LocalAPI(BaseHTTPRequestHandler):
        def response(self, status, value=None, etag=None):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if etag is not None:
                self.send_header("Etag", etag)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if state.fail_next_readback:
                state.fail_next_readback = False
                return self.response(500)
            if (
                self.path != "/localapi/v0/serve-config"
                or self.headers["Host"] != "local-tailscaled.sock"
            ):
                return self.response(400)
            value, etag = state.snapshot()
            self.response(200, value or None, etag if state.send_etag else None)

        def do_POST(self):
            state.posts += 1
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers["If-Match"] != str(state.version):
                return self.response(412)
            state.value = json.loads(data)
            state.version += 1
            if state.fail_readback_after_post:
                state.fail_readback_after_post = False
                state.fail_next_readback = True
            self.response(200)

        def log_message(self, *args):
            pass

    with tempfile.TemporaryDirectory(prefix="rmcp-", dir="/tmp") as directory:
        socket_path = Path(directory) / "tailscaled.sock"
        monkeypatch.setattr(serve, "SOCKET", socket_path, raising=False)
        with socketserver.UnixStreamServer(str(socket_path), LocalAPI) as api:
            thread = Thread(target=api.serve_forever)
            thread.start()
            try:
                yield (
                    serve.McpServe(state_path=tmp_path / "serve.json", runner=state),
                    state,
                )
            finally:
                api.shutdown()
                thread.join()


@pytest.mark.parametrize(
    "port,handler",
    [
        pytest.param(8443, {"Text": "foreign"}, id="same-port"),
        pytest.param(8443, {"Proxy": serve.TARGET}, id="identical-unowned"),
        pytest.param(7777, {"Text": "foreign"}, id="other-port"),
    ],
)
def test_publish_conflict_preserves_foreign_config_and_ownership(
    publication, port, handler
):
    publisher, state = publication
    state.compete(port, handler)
    refused = False
    try:
        publisher.ensure(8443)
    except ValueError:
        refused = True

    assert state.value == state.competing
    assert not publisher.state_path.exists()
    assert refused
    if port == 8443:
        with pytest.raises(ValueError):
            publisher.ensure(8443)
        assert state.value == state.competing


def test_unpublish_conflict_preserves_foreign_replacement(publication):
    publisher, state = publication
    publisher.ensure(8443)
    state.compete(8443, {"Text": "foreign replacement"})
    refused = False
    try:
        publisher.remove()
    except ValueError:
        refused = True

    assert state.value == state.competing
    assert publisher.state_path.exists()
    assert refused


def test_publish_accepts_empty_localapi_configuration(publication):
    publisher, state = publication
    state.value = {}

    assert publisher.ensure(8443) == f"https://{HOST}:8443/mcp"
    assert state.posts == 1
    assert publisher.status()["published"] is True
    publisher.remove()
    assert state.value == {}


def test_publish_refuses_unversioned_localapi_before_mutation(publication):
    publisher, state = publication
    state.send_etag = False
    before = copy.deepcopy(state.value)

    with pytest.raises(serve.host.HostError):
        publisher.ensure(8443)

    assert state.posts == 0
    assert state.value == before
    assert not publisher.state_path.exists()


def test_publish_recovers_after_temporary_readback_failure(publication):
    publisher, state = publication
    before = copy.deepcopy(state.value)
    state.fail_readback_after_post = True

    with pytest.raises(serve.host.HostError):
        publisher.ensure(8443)

    assert publisher.state_path.exists()
    assert serve.matches(state.value, f"{HOST}:8443", 8443)
    assert publisher.ensure(8443) == f"https://{HOST}:8443/mcp"
    publisher.remove()
    assert state.value == before
    assert not publisher.state_path.exists()

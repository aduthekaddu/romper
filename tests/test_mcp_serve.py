import copy
import json
import subprocess

import pytest

HOST = "node.example.com"
TARGET = "unix:/run/romper-mcp/http.sock"


class Tailscale:
    def __init__(self, value=None):
        self.value = value or {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {
                f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9000"}}}
            },
        }
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[1:] == ["status", "--json"]:
            value = {"BackendState": "Running", "Self": {"DNSName": HOST + "."}}
        elif argv[1:] == ["serve", "status", "--json"]:
            value = self.value
        else:
            port = next(
                arg.split("=", 1)[1] for arg in argv if arg.startswith("--https=")
            )
            if argv[-1] == "off":
                self.value["TCP"].pop(port, None)
                self.value["Web"].pop(f"{HOST}:{port}", None)
            else:
                self.value.setdefault("TCP", {})[port] = {"HTTPS": True}
                self.value.setdefault("Web", {})[f"{HOST}:{port}"] = {
                    "Handlers": {"/": {"Proxy": argv[-1]}}
                }
            value = {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")


def make(tmp_path, fake):
    from romper.mcp.serve import McpServe

    return McpServe(state_path=tmp_path / "serve.json", runner=fake)


def test_publish_repeat_and_remove_preserve_all_foreign_entries(tmp_path):
    fake = Tailscale()
    before = copy.deepcopy(fake.value)
    serve = make(tmp_path, fake)
    assert serve.ensure(8443) == f"https://{HOST}:8443/mcp"
    assert fake.value["TCP"]["8443"] == {"HTTPS": True}
    assert fake.value["Web"][f"{HOST}:8443"]["Handlers"] == {"/": {"Proxy": TARGET}}
    count = len([c for c in fake.calls if "--bg" in c])
    serve.ensure(8443)
    assert len([c for c in fake.calls if "--bg" in c]) == count
    serve.remove()
    assert fake.value == before
    serve.remove()
    assert not any("reset" in c for c in fake.calls)


@pytest.mark.parametrize("kind", ["TCP", "Web", "AllowFunnel"])
def test_publish_refuses_unowned_port_even_when_target_matches(tmp_path, kind):
    fake = Tailscale()
    if kind == "TCP":
        fake.value["TCP"]["8443"] = {"HTTPS": True}
    elif kind == "Web":
        fake.value["Web"][f"{HOST}:8443"] = {"Handlers": {"/": {"Proxy": TARGET}}}
    else:
        fake.value["AllowFunnel"] = {f"{HOST}:8443": True}
    before = copy.deepcopy(fake.value)
    with pytest.raises(ValueError):
        make(tmp_path, fake).ensure(8443)
    assert fake.value == before
    assert not any("--bg" in c for c in fake.calls)


def test_remove_refuses_if_someone_added_foreign_handler(tmp_path):
    fake = Tailscale()
    serve = make(tmp_path, fake)
    serve.ensure(8443)
    fake.value["Web"][f"{HOST}:8443"]["Handlers"]["/foreign"] = {"Text": "leave me"}
    before = copy.deepcopy(fake.value)
    with pytest.raises(ValueError):
        serve.remove()
    assert fake.value == before


def test_recorded_intent_recovers_after_publish_was_interrupted(tmp_path):
    fake = Tailscale()
    serve = make(tmp_path, fake)
    original = fake.__class__.__call__

    def fail_after_mutation(argv, **kwargs):
        result = original(fake, argv, **kwargs)
        if "--bg" in argv:
            raise OSError("interrupted after command applied")
        return result

    serve.runner = fail_after_mutation
    with pytest.raises(OSError):
        serve.ensure(8443)
    assert (tmp_path / "serve.json").exists()
    recovered = make(tmp_path, fake)
    assert recovered.ensure(8443) == f"https://{HOST}:8443/mcp"
    recovered.remove()
    assert "8443" not in fake.value["TCP"]


@pytest.mark.parametrize(
    "record",
    [
        {"hostname": HOST, "port": "8443;touch file", "target": TARGET},
        {"hostname": HOST, "port": True, "target": TARGET},
        {"hostname": "-option", "port": 8443, "target": TARGET},
        {"hostname": HOST, "port": 8443, "target": "unix:/foreign"},
    ],
)
def test_remove_refuses_corrupt_ownership_record_before_tailscale_mutation(
    tmp_path, record
):
    fake = Tailscale()
    (tmp_path / "serve.json").write_text(json.dumps(record))
    before = copy.deepcopy(fake.value)
    with pytest.raises(ValueError):
        make(tmp_path, fake).remove()
    assert fake.value == before
    assert fake.calls == []


def test_publish_refuses_port_owned_by_foreground_serve(tmp_path):
    fake = Tailscale()
    fake.value["Foreground"] = {
        "session": {
            "TCP": {"8443": {"HTTPS": True}},
            "Web": {f"{HOST}:8443": {"Handlers": {"/": {"Text": "foreign"}}}},
        }
    }
    before = copy.deepcopy(fake.value)
    with pytest.raises(ValueError):
        make(tmp_path, fake).ensure(8443)
    assert fake.value == before


def test_publish_timeout_is_a_private_cli_error(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    from romper.cli import main
    from romper.commands import mcp

    fake = Tailscale()

    def timed_out(argv, **kwargs):
        if "--bg" in argv:
            raise subprocess.TimeoutExpired(
                argv, 30, output="private-output-marker", stderr="private-error-marker"
            )
        return fake(argv, **kwargs)

    monkeypatch.setattr(mcp.services, "become_root", lambda: None)
    monkeypatch.setattr(mcp, "McpServe", lambda: make(tmp_path, timed_out))
    settings = Path(__file__).resolve().parent.parent / "config/romper.example.toml"

    assert main(["mcp", "publish", "--config", str(settings)]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "private terminal" in output.err
    assert "HTTPS" in output.err
    assert "private-output-marker" not in output.err
    assert "private-error-marker" not in output.err
    assert "tailscale" not in output.err
    assert "Traceback" not in output.err

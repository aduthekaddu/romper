import json
from pathlib import Path

import pytest

from romper.cli import main
from romper.commands import mcp

SETTINGS = Path(__file__).resolve().parent.parent / "config/romper.example.toml"
ENDPOINT = "https://node.example.com:8443/mcp"


class Publisher:
    def __init__(self):
        self.published = True

    def ensure(self, port):
        self.published = True
        return ENDPOINT

    def remove(self):
        self.published = False


@pytest.fixture
def publisher(monkeypatch):
    value = Publisher()
    monkeypatch.setattr(mcp.services, "become_root", lambda: None)
    monkeypatch.setattr(mcp, "McpServe", lambda: value)
    return value


@pytest.mark.parametrize(
    "action,expected",
    [
        ("publish", {"published": True, "endpoint": ENDPOINT}),
        ("unpublish", {"published": False}),
    ],
)
def test_mcp_publish_and_unpublish_emit_json(action, expected, publisher, capsys):
    publisher.published = action == "unpublish"
    assert main(["mcp", action, "--config", str(SETTINGS), "--json"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == expected
    assert publisher.published is expected["published"]


@pytest.mark.parametrize(
    "action,expected",
    [
        ("publish", ENDPOINT + "\n"),
        ("unpublish", "Removed romper's MCP serve entry.\n"),
    ],
)
def test_mcp_publish_and_unpublish_keep_text_output(
    action, expected, publisher, capsys
):
    assert main(["mcp", action, "--config", str(SETTINGS)]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out == expected


def test_mcp_serve_rejects_json_output_flag(publisher):
    with pytest.raises(SystemExit) as error:
        main(["mcp", "serve", "--json"])
    assert error.value.code == 2

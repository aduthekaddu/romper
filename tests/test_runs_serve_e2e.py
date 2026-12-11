"""Publishing the run service on the tailnet, beside the MCP entry.

`RunsServe` is the MCP publisher with another target, another record and
another port, so what these tests are about is the one thing that is new: two
owned entries on one host, each with its own record, neither able to add,
change or remove the other's. The fake Tailscale local API is the MCP serve
tests' own, so both publishers answer the same configuration.

The host proof's comparator is here too. It takes the target it checks, so the
MCP proof keeps its exact call and the runs proof passes the runs socket: one
comparator, two targets, and neither accepts the other's entry.
"""

import copy
import json
from pathlib import Path

import pytest
from mcp_smoke import ProofError, compare_serve
from test_mcp_serve import HOST, Tailscale

from romper.cli import main
from romper.commands import run as run_mod
from romper.mcp.serve import TARGET as MCP_TARGET
from romper.mcp.serve import McpServe
from romper.runs.layout import HOST_HTTP_SOCKET
from romper.runs.serve import STATE as SERVE_STATE
from romper.runs.serve import RunsServe

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config" / "romper.example.toml"
RUNS_TARGET = f"unix:{HOST_HTTP_SOCKET}"
MCP_PORT = 8443
RUNS_PORT = 8445


def _publishers(tmp_path, fake):
    """The two publishers of one host, each with its own record."""
    mcp = McpServe(state_path=tmp_path / "mcp-serve.json", runner=fake)
    runs = RunsServe(state_path=tmp_path / "runs-serve.json", runner=fake)
    for publisher in (mcp, runs):
        publisher._request = fake.request
    return mcp, runs


def _entry(target: str) -> dict:
    return {"Handlers": {"/": {"Proxy": target}}}


def test_run_serve_enable_records_its_own_entry_and_leaves_the_mcp_entry(tmp_path):
    fake = Tailscale()
    foreign = copy.deepcopy(fake.value)
    mcp, runs = _publishers(tmp_path, fake)
    assert mcp.ensure(MCP_PORT) == f"https://{HOST}:{MCP_PORT}/mcp"
    before = copy.deepcopy(fake.value)

    assert runs.ensure(RUNS_PORT) == f"https://{HOST}:{RUNS_PORT}"

    assert fake.value["TCP"][str(RUNS_PORT)] == {"HTTPS": True}
    assert fake.value["Web"][f"{HOST}:{RUNS_PORT}"] == _entry(RUNS_TARGET)
    # The MCP entry and the entry romper never made are byte for byte what
    # they were before the runs entry arrived.
    assert fake.value["TCP"][str(MCP_PORT)] == before["TCP"][str(MCP_PORT)]
    assert (
        fake.value["Web"][f"{HOST}:{MCP_PORT}"] == before["Web"][f"{HOST}:{MCP_PORT}"]
    )
    for key, value in foreign.items():
        for name, entry in value.items():
            assert fake.value[key][name] == entry
    assert json.loads((tmp_path / "runs-serve.json").read_text()) == {
        "hostname": HOST,
        "port": RUNS_PORT,
        "target": RUNS_TARGET,
    }
    assert runs.status() == {
        "published": True,
        "endpoint": f"https://{HOST}:{RUNS_PORT}",
    }
    assert mcp.status() == {
        "published": True,
        "endpoint": f"https://{HOST}:{MCP_PORT}/mcp",
    }
    # Enabling again posts nothing: the entry it wants is the entry it owns.
    posts = len([call for call in fake.calls if call[0] == "POST"])
    assert runs.ensure(RUNS_PORT) == f"https://{HOST}:{RUNS_PORT}"
    assert len([call for call in fake.calls if call[0] == "POST"]) == posts


@pytest.mark.parametrize("kind", ["TCP", "Web", "AllowFunnel"])
def test_run_serve_refuses_an_unowned_occupied_port(tmp_path, kind):
    fake = Tailscale()
    name = f"{HOST}:{RUNS_PORT}"
    if kind == "TCP":
        fake.value["TCP"][str(RUNS_PORT)] = {"HTTPS": True}
    elif kind == "Web":
        fake.value["Web"][name] = _entry(RUNS_TARGET)
    else:
        fake.value["AllowFunnel"] = {name: True}
    before = copy.deepcopy(fake.value)
    _, runs = _publishers(tmp_path, fake)

    with pytest.raises(ValueError):
        runs.ensure(RUNS_PORT)

    assert fake.value == before
    assert not any(call[0] == "POST" for call in fake.calls)
    assert not (tmp_path / "runs-serve.json").exists()


def test_run_serve_disable_removes_only_the_recorded_entry(tmp_path):
    fake = Tailscale()
    mcp, runs = _publishers(tmp_path, fake)
    mcp.ensure(MCP_PORT)
    runs.ensure(RUNS_PORT)
    before = copy.deepcopy(fake.value)

    runs.remove()

    assert fake.value["TCP"] == {
        key: value for key, value in before["TCP"].items() if key != str(RUNS_PORT)
    }
    assert fake.value["Web"] == {
        key: value
        for key, value in before["Web"].items()
        if key != f"{HOST}:{RUNS_PORT}"
    }
    assert not (tmp_path / "runs-serve.json").exists()
    assert runs.status() == {"published": False}
    assert mcp.status()["published"] is True
    # Disabling again touches nothing at all.
    posts = len([call for call in fake.calls if call[0] == "POST"])
    runs.remove()
    assert len([call for call in fake.calls if call[0] == "POST"]) == posts


@pytest.mark.parametrize(
    "record",
    [
        {"hostname": HOST, "port": RUNS_PORT, "target": MCP_TARGET},
        {"hostname": HOST, "port": 70000, "target": RUNS_TARGET},
        {"hostname": "not a name", "port": RUNS_PORT, "target": RUNS_TARGET},
        {"hostname": HOST, "port": RUNS_PORT},
    ],
)
def test_run_serve_refuses_a_changed_ownership_record(tmp_path, record):
    """A record that is not the one this publisher writes stops it, before it
    asks Tailscale for anything."""
    fake = Tailscale()
    before = copy.deepcopy(fake.value)
    state = tmp_path / "runs-serve.json"
    state.write_text(json.dumps(record), encoding="utf-8")
    _, runs = _publishers(tmp_path, fake)

    for action in (lambda: runs.ensure(RUNS_PORT), runs.remove, runs.status):
        with pytest.raises(ValueError):
            action()

    assert fake.value == before
    assert not any(call[0] == "POST" for call in fake.calls)
    assert json.loads(state.read_text()) == record


def test_run_serve_refuses_a_record_of_another_port(tmp_path):
    """The recorded port is the published one, so a second port is refused
    until the recorded entry is removed."""
    fake = Tailscale()
    _, runs = _publishers(tmp_path, fake)
    runs.ensure(RUNS_PORT)
    before = copy.deepcopy(fake.value)

    with pytest.raises(ValueError):
        runs.ensure(RUNS_PORT + 1)

    assert fake.value == before


def test_each_publisher_owns_its_own_record_by_the_name_the_host_removes():
    """One record per publisher, under the name the host's cleanup names.

    Two publishers sharing one record would let each change or remove the
    other's entry, and would leave uninstall removing the wrong one.
    """
    assert RunsServe().state_path == SERVE_STATE
    assert McpServe().state_path != SERVE_STATE
    assert SERVE_STATE.parent == McpServe().state_path.parent
    for script in ("uninstall.sh", "lib.sh"):
        text = (ROOT / "remote" / script).read_text(encoding="utf-8")
        assert f"$ETC/{SERVE_STATE.name}" in text


def test_compare_serve_accepts_the_runs_target_and_still_rejects_a_second_entry():
    """The host proof's comparator, with one target per proof."""
    before = {
        "TCP": {"443": {"HTTPS": True}},
        "Web": {f"{HOST}:443": _entry("http://127.0.0.1:9000")},
    }
    runs_entry = {
        "TCP": {"443": {"HTTPS": True}, str(RUNS_PORT): {"HTTPS": True}},
        "Web": {
            f"{HOST}:443": _entry("http://127.0.0.1:9000"),
            f"{HOST}:{RUNS_PORT}": _entry(RUNS_TARGET),
        },
    }

    compare_serve(before, runs_entry, RUNS_PORT, target=RUNS_TARGET)

    # The MCP default is unchanged, so the MCP proof keeps its exact call.
    mcp_entry = copy.deepcopy(before)
    mcp_entry["TCP"][str(MCP_PORT)] = {"HTTPS": True}
    mcp_entry["Web"][f"{HOST}:{MCP_PORT}"] = _entry(MCP_TARGET)
    compare_serve(before, mcp_entry, MCP_PORT)
    with pytest.raises(ProofError):
        compare_serve(before, runs_entry, RUNS_PORT)
    with pytest.raises(ProofError):
        compare_serve(before, mcp_entry, MCP_PORT, target=RUNS_TARGET)

    # A second entry beside the owned one is not the owned one.
    two = copy.deepcopy(runs_entry)
    two["TCP"]["9000"] = {"HTTPS": True}
    with pytest.raises(ProofError):
        compare_serve(before, two, RUNS_PORT, target=RUNS_TARGET)
    changed = copy.deepcopy(runs_entry)
    changed["Web"][f"{HOST}:443"] = _entry("http://127.0.0.1:9001")
    with pytest.raises(ProofError):
        compare_serve(before, changed, RUNS_PORT, target=RUNS_TARGET)


def test_run_serve_is_root_only_and_prints_what_it_published(
    tmp_path, monkeypatch, capsys
):
    """The three lifecycle commands, and the refusal before any of them.

    Serve is the host's own door, so a caller who is not root is refused
    before Tailscale is asked for anything.
    """
    asked: list[object] = []

    class FakeServe:
        def ensure(self, https_port: int) -> str:
            asked.append(("ensure", https_port))
            return f"https://{HOST}:{https_port}"

        def remove(self) -> None:
            asked.append(("remove",))

        def status(self) -> dict:
            asked.append(("status",))
            return {"published": True, "endpoint": f"https://{HOST}:{RUNS_PORT}"}

    settings = tmp_path / "romper.toml"
    settings.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(run_mod, "HOST_SETTINGS", settings)
    monkeypatch.setattr(run_mod, "RunsServe", FakeServe)
    monkeypatch.setattr(run_mod.os, "geteuid", lambda: 1000)

    assert main(["run", "serve", "enable", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "requires_root"
    assert asked == []

    monkeypatch.setattr(run_mod.os, "geteuid", lambda: 0)
    assert main(["run", "serve", "enable", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "published": True,
        "endpoint": f"https://{HOST}:{RUNS_PORT}",
    }
    assert main(["run", "serve", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "published": True,
        "endpoint": f"https://{HOST}:{RUNS_PORT}",
        "https_port": RUNS_PORT,
    }
    assert main(["run", "serve", "disable", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"published": False}
    assert asked == [("ensure", RUNS_PORT), ("status",), ("remove",)]
    # The endpoint is what a person reads without --json.
    assert main(["run", "serve", "enable"]) == 0
    assert capsys.readouterr().out == f"https://{HOST}:{RUNS_PORT}\n"

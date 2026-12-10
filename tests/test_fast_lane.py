import configparser
import json
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest
from _firewall_step import DIE, firewall_program, write_plan_stub

ROOT = Path(__file__).resolve().parents[1]
FAST_UNIT = ROOT / "remote/units/romper-stream-fast.service"


def fast_command():
    assert FAST_UNIT.is_file(), "slice 08 requires romper-stream-fast.service"
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.read_string(FAST_UNIT.read_text().replace("\\\n", ""))
    return shlex.split(unit["Service"]["ExecStart"])


def test_fast_lane_runs_selkies_through_the_existing_resize_clamp():
    command = fast_command()
    assert "/opt/selkies/bin/python3" in command
    assert "/opt/romper/libexec/selkies_launch.py" in command


@pytest.mark.parametrize(
    "option",
    [
        "--mode=webrtc",
        "--enable-dual-mode=false",
        "--enable-resize=false",
        "--enable-basic-auth=false",
        "--addr=127.0.0.1",
        "--webrtc-udp-mux-port=${ROMPER_FAST_MEDIA_PORT}",
    ],
)
def test_fast_lane_keeps_the_private_fixed_size_webrtc_contract(option):
    assert option in fast_command()


@pytest.mark.parametrize(
    ("settings", "expected"),
    [({"enabled": True}, "true"), ({"enabled": True, "clipboard": False}, "false")],
)
def test_fast_lane_clipboard_setting_reaches_selkies(settings, expected):
    from romper.config import parse

    data = tomllib.loads((ROOT / "config/romper.example.toml").read_text())
    env = parse(data | {"fast_lane": settings}).env()
    assert env["ROMPER_FAST_CLIPBOARD"] == expected
    assert "--enable-clipboard=${ROMPER_FAST_CLIPBOARD}" in fast_command()


def test_fast_lane_rejects_non_boolean_clipboard_setting():
    from romper.config import ConfigError, parse

    data = tomllib.loads((ROOT / "config/romper.example.toml").read_text())
    with pytest.raises(ConfigError, match=r"fast_lane\.clipboard"):
        parse(data | {"fast_lane": {"enabled": True, "clipboard": "false"}})


def test_fast_lane_has_no_cloudflare_or_turn_route():
    fast_command()
    text = FAST_UNIT.read_text()
    assert "HOSTNAME" not in text
    assert "cloudflare" not in text.lower()
    assert "--turn-host=" not in text
    assert "--turn-rest-uri=" not in text


@pytest.mark.parametrize("name", ["node.example.com", "*.example.com"])
def test_fast_lane_allows_only_the_published_browser_origin(tmp_path, name):
    from romper.provision.services import read_env

    (tmp_path / "units").mkdir()
    (tmp_path / "tailscale.json").write_text(json.dumps({"tailnet_host": name}))
    (tmp_path / "lib.sh").write_text(
        'ETC="$ROMPER_REMOTE"\n'
        'put_text() { cat > "$ROMPER_REMOTE/${1##*/}"; }\n'
        'die() { echo "$*" >&2; exit 1; }\n'
        "unit() { :; }\n"
        "systemctl() { :; }\n"
    )
    result = subprocess.run(
        ["bash", str(ROOT / "remote/install.d/85-fast-lane.sh")],
        env=os.environ
        | {
            "ROMPER_REMOTE": str(tmp_path),
            "ROMPER_FAST_ENABLED": "true",
            "ROMPER_FAST_HTTPS_PORT": "8444",
        },
        capture_output=True,
        text=True,
        check=False,
    )

    origin_file = tmp_path / "fast-lane-origin.env"
    if name.startswith("*"):
        assert result.returncode != 0
        assert not origin_file.exists()
        return
    assert result.returncode == 0, result.stderr
    assert origin_file.is_file()
    assert read_env(origin_file) == {
        "ROMPER_FAST_ALLOWED_ORIGIN": "https://node.example.com:8444"
    }
    assert (
        "EnvironmentFile=/opt/romper/share/fast-lane-origin.env"
        in FAST_UNIT.read_text()
    )
    assert "--allowed-origins=${ROMPER_FAST_ALLOWED_ORIGIN}" in fast_command()


@pytest.mark.parametrize("enabled", [True, False])
def test_firewall_renders_fast_lane_guards_for_configured_ports(tmp_path, enabled):
    from romper.config import parse

    data = tomllib.loads((ROOT / "config/romper.example.toml").read_text())
    env = parse(
        data
        | {
            "fast_lane": {"enabled": enabled},
            "ports": data["ports"] | {"fast_stream": 9074, "fast_media": 9075},
        }
    ).env()
    (tmp_path / "lib.sh").write_text(
        DIE + "TABLE='nft inet romper'\n"
        "id() { if [[ $2 == romper ]]; then echo 1500; else echo 1501; fi; }\n"
        "port_free() { :; }\n"
        "own() { :; }\n"
        "put() { :; }\n"
        "unit() { :; }\n"
        "systemctl() { :; }\n"
        "nft() { [[ $1 == -c && $2 == -f && -s $3 ]]; }\n"
    )
    result = subprocess.run(
        ["bash", "-c", firewall_program(tmp_path, write_plan_stub(tmp_path))],
        env=os.environ
        | env
        | {"ROMPER_REMOTE": str(tmp_path), "ROMPER_RUN": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    rules = (tmp_path / "nftables.nft").read_text()
    ports = re.search(r"set ports\s*\{[^}]*?elements\s*=\s*\{([^}]+)\}", rules)
    assert ports
    assert (9074 in {int(port) for port in ports[1].split(",")}) == enabled
    assert "tcp dport @ports ip daddr 127.0.0.0/8 meta skuid != { 1500, 1501 }" in rules
    assert ('iifname != "tailscale0" udp dport 9075 counter drop' in rules) == enabled


@pytest.mark.parametrize("rollback_fails", [False, True], ids=["roundtrip", "rollback"])
def test_fast_lane_start_and_stop_preserve_the_mcp_serve_entry(
    tmp_path, monkeypatch, capsys, rollback_fails
):
    from test_mcp_serve import Tailscale

    from romper.cli import main
    from romper.commands import fast_lane
    from romper.mcp.serve import McpServe

    remote = Tailscale()
    mcp = McpServe(state_path=tmp_path / "mcp-serve.json", runner=remote)
    mcp._request = remote.request
    mcp.ensure(8443)
    before = mcp.config()
    target = "unix:/run/romper-fast-proxy/http.sock"
    state_path = tmp_path / "fast-lane-serve.json"
    monkeypatch.setattr(fast_lane, "SERVE_STATE", state_path)
    monkeypatch.setattr(
        fast_lane.TailscaleServe, "_request", staticmethod(remote.request)
    )
    monkeypatch.setattr(
        fast_lane.TailscaleServe,
        "_run",
        lambda self, *args: remote(["tailscale", *args]).stdout,
    )
    monkeypatch.setattr(fast_lane.services, "become_root", lambda: None)
    monkeypatch.setattr(fast_lane.apps, "LOCK", tmp_path / "host.lock")
    monkeypatch.setattr(fast_lane.host, "owned", lambda path: True)
    monkeypatch.setattr(fast_lane.services.Services, "ok", lambda self, *args: True)
    monkeypatch.setattr(
        fast_lane.services.Services, "systemctl", lambda self, *args: None
    )
    monkeypatch.setattr(fast_lane, "_media_protected", lambda system, port: True)
    monkeypatch.setattr(
        fast_lane.services,
        "read_env",
        lambda path=None: (
            {"ROMPER_FAST_ALLOWED_ORIGIN": "https://node.example.com:8444"}
            if path == fast_lane.ORIGIN_ENV
            else {
                "ROMPER_FAST_ENABLED": "true",
                "ROMPER_FAST_STREAM_PORT": "8784",
                "ROMPER_FAST_HTTPS_PORT": "8444",
                "ROMPER_FAST_MEDIA_PORT": "8785",
            }
        ),
    )

    if rollback_fails:

        def wait(*args):
            raise fast_lane.services.ServiceError(
                "the fast-lane stream did not become ready"
            )

        def systemctl(self, action, *args):
            if action == "disable":
                raise ValueError("private rollback details")

        monkeypatch.setattr(
            fast_lane.services.Services,
            "ok",
            lambda self, *args: args[-1] != fast_lane.SOCKET,
        )
        monkeypatch.setattr(fast_lane.services.Services, "wait", wait)
        monkeypatch.setattr(fast_lane.services.Services, "systemctl", systemctl)
        assert main(["fast-lane", "start"]) == 1
        error = capsys.readouterr().err
        assert "the fast-lane stream did not become ready" in error
        assert "could not clean up" in error
        assert "private rollback details" not in error
        assert mcp.config() == before
        assert not state_path.exists()
        return

    assert main(["fast-lane", "start"]) == 0
    assert json.loads(state_path.read_text()) == {
        "hostname": "node.example.com",
        "port": 8444,
        "target": target,
    }
    assert mcp.config() == {
        "TCP": {**before["TCP"], "8444": {"HTTPS": True}},
        "Web": {
            **before["Web"],
            "node.example.com:8444": {"Handlers": {"/": {"Proxy": target}}},
        },
    }

    assert main(["fast-lane", "stop"]) == 0
    assert mcp.config() == before
    assert not state_path.exists()

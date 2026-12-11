"""The two TCP ports the run service reserves.

Nothing listens on either one today (O1): the service's only door is a
root-private Unix socket, and `ports.runs_https` is the Tailscale Serve port
the proxy answers on. The numbers are reserved so no display stream, no fast
lane and no later service can take them, and so the firewall already protects
the loopback number on the day something does listen.
"""

import tomllib
from pathlib import Path

import pytest
from test_display_recovery import StatefulDisplayRunner

from romper import config
from romper.display import DisplayManager
from romper.provision import services

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config" / "romper.example.toml"


def _settings(**ports: int) -> dict:
    data = {
        "access": {
            "hostname": "romper.example.com",
            "zone": "example.com",
            "email": "you@example.com",
        }
    }
    if ports:
        data["ports"] = dict(ports)
    return data


def test_example_config_names_both_runs_ports() -> None:
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))

    assert data["ports"]["runs"] == config.RUNS_PORT
    assert data["ports"]["runs_https"] == config.RUNS_HTTPS_PORT
    loaded = config.load(EXAMPLE)
    assert (loaded.runs_port, loaded.runs_https_port) == (
        config.RUNS_PORT,
        config.RUNS_HTTPS_PORT,
    )
    # The names the units and the installer steps read them by.
    assert loaded.env()["ROMPER_RUNS_PORT"] == str(config.RUNS_PORT)
    assert loaded.env()["ROMPER_RUNS_HTTPS_PORT"] == str(config.RUNS_HTTPS_PORT)


def test_config_refuses_colliding_runs_ports() -> None:
    """Each run port must differ from every other romper TCP port."""
    collisions = (
        {"runs": 8780},
        {"runs": 8782},
        {"runs": 8783},
        {"runs": config.RUNS_HTTPS_PORT},
        {"runs_https": 8443},
        {"runs_https": config.RUNS_PORT},
    )
    for ports in collisions:
        with pytest.raises(config.ConfigError, match="must differ"):
            config.parse(_settings(**ports))
    # The fast lane's own ports join the same check when it is enabled.
    with pytest.raises(config.ConfigError, match="must differ"):
        config.parse(_settings(runs=8784) | {"fast_lane": {"enabled": True}})
    # The defaults, and a pair the owner moved, are both accepted.
    moved = config.parse(_settings(runs=9786, runs_https=9445))
    assert (moved.runs_port, moved.runs_https_port) == (9786, 9445)


def test_display_start_never_takes_the_runs_ports(tmp_path: Path, monkeypatch) -> None:
    """A display stream cannot be given a port the run service reserves."""
    # The allocator reads the installed host's own environment file, which
    # this test has no business reading.
    monkeypatch.setattr(services, "ENV", tmp_path / "romper.env")
    directory = tmp_path / "displays"
    directory.mkdir()
    x11 = tmp_path / "x11"
    x11.mkdir()
    manager = DisplayManager(
        directory=directory, runner=StatefulDisplayRunner("inactive"), x11=x11
    )

    for port in (config.RUNS_PORT, config.RUNS_HTTPS_PORT):
        with pytest.raises(ValueError, match="reserved by a configured service"):
            manager.start(":79", stream_port=port)

    # The refusal came before any record was written. The state lock is the
    # allocator's own and is all the directory holds.
    assert sorted(path.name for path in directory.iterdir()) == [".lock"]

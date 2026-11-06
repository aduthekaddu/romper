import json
import subprocess
from dataclasses import asdict

import pytest

from romper.display import DisplayManager, DisplaySession


class FirewallRunner:
    def __init__(self, missing=None, denied=False):
        self.table = missing != "table"
        self.port_set = self.table and missing != "set"
        self.element = self.port_set and missing != "element"
        self.denied = denied
        self.stopped = False

    def __call__(self, argv, **kwargs):
        if argv == [
            "systemctl",
            "stop",
            f"romper-display-stream@{78}.service",
            f"romper-display@{78}.service",
        ]:
            self.stopped = True
            return subprocess.CompletedProcess(argv, 0, "")
        assert argv[0] == "nft", argv
        if self.denied:
            return subprocess.CompletedProcess(
                argv, 1, "", "Operation not permitted (you must be root)"
            )
        command = [arg for arg in argv[1:] if arg not in ("-j", "--json")]
        if command == ["list", "sets", "inet"]:
            sets = (
                [
                    {
                        "set": {
                            "family": "inet",
                            "table": "romper",
                            "name": "display_ports",
                        }
                    }
                ]
                if self.port_set
                else []
            )
            return subprocess.CompletedProcess(argv, 0, json.dumps({"nftables": sets}))
        assert command in [
            [action, "element", "inet", "romper", "display_ports", "{", "18880", "}"]
            for action in ("delete", "destroy")
        ], argv
        absent = not self.port_set or (command[0] == "delete" and not self.element)
        if absent:
            return subprocess.CompletedProcess(argv, 1, "", "No such file or directory")
        self.element = False
        return subprocess.CompletedProcess(argv, 0, "")


@pytest.fixture
def owned_display(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    session = DisplaySession(
        ":78",
        f"romper-display@{78}.service",
        "/run/romper/display-78",
        "/run/romper/display-78/Xauthority",
        stream_port=18880,
    )
    record = directory / "78.json"
    record.write_text(json.dumps(asdict(session)))
    env = directory / "78.env"
    env.write_text("ROMPER_DISPLAY=:78\nROMPER_STREAM_PORT=18880\n")
    return directory, record, env


@pytest.mark.parametrize("missing", ["element", "set", "table"])
def test_stop_clears_owned_state_when_firewall_was_already_removed(
    owned_display, missing
):
    directory, record, env = owned_display
    runner = FirewallRunner(missing=missing)
    manager = DisplayManager(directory=directory, runner=runner)

    manager.stop(":78")

    assert runner.stopped
    assert not record.exists()
    assert not env.exists()
    assert "18880" not in (directory / "ports.nft").read_text()


def test_stop_retains_owned_state_when_firewall_access_is_denied(owned_display):
    directory, record, env = owned_display
    original_record = record.read_bytes()
    original_env = env.read_bytes()
    runner = FirewallRunner(denied=True)
    manager = DisplayManager(directory=directory, runner=runner)

    with pytest.raises(ValueError):
        manager.stop(":78")

    assert runner.stopped
    assert record.read_bytes() == original_record
    assert env.read_bytes() == original_env
    assert manager.status(":78").stream_port == 18880

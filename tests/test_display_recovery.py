import json
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from romper.display import DisplayManager, DisplaySession
from romper.provision import host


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


class StatefulDisplayRunner:
    def __init__(self, state="active"):
        self.units = {
            "romper-desktop.service": "inactive",
            f"romper-display@{78}.service": state,
            f"romper-display-stream@{78}.service": state,
        }
        self.commands = []
        self.ports = {18880}

    def __call__(self, argv, **kwargs):
        self.commands.append(argv)
        if argv[:2] == ["systemctl", "show"]:
            state = self.units.get(argv[-1], "inactive")
            if state == "unknown":
                return subprocess.CompletedProcess(
                    argv, 1, "", "Failed to connect to bus: Connection refused"
                )
            return subprocess.CompletedProcess(argv, 0, state + "\n")
        if argv[:2] == ["systemctl", "start"]:
            for unit in argv[2:]:
                self.units[unit] = "active"
            return subprocess.CompletedProcess(argv, 0, "")
        if argv[:2] == ["systemctl", "stop"]:
            for unit in argv[2:]:
                self.units[unit] = "inactive"
            return subprocess.CompletedProcess(argv, 0, "")
        if argv[:3] == ["nft", "add", "element"]:
            self.ports.add(int(argv[-2]))
            return subprocess.CompletedProcess(argv, 0, "")
        if argv[:3] in (["nft", "destroy", "element"], ["nft", "delete", "element"]):
            self.ports.discard(int(argv[-2]))
            return subprocess.CompletedProcess(argv, 0, "")
        raise AssertionError(argv)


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
    host.write_json(record, asdict(session))
    env = directory / "78.env"
    host.write_private(env, b"ROMPER_DISPLAY=:78\nROMPER_STREAM_PORT=18880\n")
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
    assert json.loads(record.read_text())["stream_port"] == 18880


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_status_rejects_owned_display_after_unit_stops(owned_display, state):
    directory, record, env = owned_display
    manager = DisplayManager(directory=directory, runner=StatefulDisplayRunner(state))

    with pytest.raises(ValueError):
        manager.status(":78")

    assert record.exists()
    assert env.exists()


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_list_omits_owned_display_after_unit_stops(owned_display, state):
    directory, record, env = owned_display
    manager = DisplayManager(directory=directory, runner=StatefulDisplayRunner(state))

    assert manager.list() == []
    assert record.exists()
    assert env.exists()


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_start_recovers_owned_display_without_manual_stop(
    owned_display, tmp_path, state
):
    directory, record, env = owned_display
    runner = StatefulDisplayRunner(state)
    manager = DisplayManager(directory=directory, runner=runner, x11=tmp_path / "x11")

    session = manager.start(":78")

    assert session.display == ":78"
    assert session.stream_port == 18880
    assert manager.status(":78") == session
    assert runner.units[session.unit] == "active"
    assert runner.units[f"romper-display-stream@{78}.service"] == "active"
    assert json.loads(record.read_text())["display"] == ":78"
    assert env.exists()
    assert runner.ports == {18880}


def test_start_reuses_inactive_owned_display_before_new_slot(owned_display, tmp_path):
    directory, _, _ = owned_display
    x11 = tmp_path / "x11"
    x11.mkdir()
    foreign_socket = x11 / "X79"
    foreign_socket.write_text("foreign")
    runner = StatefulDisplayRunner("inactive")
    manager = DisplayManager(directory=directory, runner=runner, x11=x11)

    session = manager.start(stream_port=18880)

    assert session.display == ":78"
    assert runner.units[session.unit] == "active"
    assert foreign_socket.read_text() == "foreign"
    assert not (directory / "79.json").exists()


def test_allocate_unstreamed_display_skips_inactive_streamed_slot(
    owned_display, tmp_path
):
    directory, record, env = owned_display
    originals = {path: path.read_bytes() for path in (record, env)}
    runner = StatefulDisplayRunner("inactive")
    runner.ports.clear()
    manager = DisplayManager(directory=directory, runner=runner, x11=tmp_path / "x11")

    session = manager.start()

    assert session.display == ":79"
    assert session.stream_port is None
    assert manager.status(":79") == session
    assert runner.units[f"romper-display-stream@{78}.service"] == "inactive"
    assert runner.ports == set()
    assert {path: path.read_bytes() for path in originals} == originals


def test_start_does_not_recover_owned_slot_occupied_by_foreign_x11(
    owned_display, tmp_path
):
    directory, record, env = owned_display
    original_record = record.read_bytes()
    original_env = env.read_bytes()
    x11 = tmp_path / "x11"
    x11.mkdir()
    foreign_socket = x11 / "X78"
    foreign_socket.write_text("foreign")
    runner = StatefulDisplayRunner("inactive")
    manager = DisplayManager(directory=directory, runner=runner, x11=x11)

    with pytest.raises(ValueError):
        manager.start(":78")

    assert foreign_socket.read_text() == "foreign"
    assert runner.units[f"romper-display@{78}.service"] == "inactive"
    assert record.read_bytes() == original_record
    assert env.read_bytes() == original_env


@pytest.mark.parametrize("operation", ["status", "list", "start", "allocate"])
@pytest.mark.parametrize(
    "state", ["unknown", "unrecognized", "activating", "deactivating"]
)
def test_unknown_unit_state_preserves_owned_state_and_firewall(
    owned_display, tmp_path, operation, state
):
    directory, record, env = owned_display
    runner = StatefulDisplayRunner(state)
    manager = DisplayManager(directory=directory, runner=runner, x11=tmp_path / "x11")
    manager.initialize_firewall()
    originals = {
        path: path.read_bytes() for path in (record, env, directory / "ports.nft")
    }

    with pytest.raises(ValueError):
        if operation == "list":
            manager.list()
        elif operation == "allocate":
            manager.start()
        else:
            getattr(manager, operation)(":78")

    assert {path: path.read_bytes() for path in originals} == originals
    assert runner.ports == {18880}
    assert not any(
        command[0] == "nft"
        or command[:2] in (["systemctl", "start"], ["systemctl", "stop"])
        for command in runner.commands
    )


def test_start_is_idempotent_for_active_owned_display(owned_display, tmp_path):
    directory, record, env = owned_display
    originals = {path: path.read_bytes() for path in (record, env)}
    runner = StatefulDisplayRunner("active")
    manager = DisplayManager(directory=directory, runner=runner, x11=tmp_path / "x11")

    first = manager.start(":78")
    second = manager.start(":78")

    assert first == second == manager.status(":78")
    assert {path: path.read_bytes() for path in originals} == originals
    assert ["systemctl", "start", f"romper-display@{78}.service"] not in runner.commands
    assert not any(command[:2] == ["systemctl", "stop"] for command in runner.commands)


def test_stop_cleans_owned_display_when_unit_is_inactive(owned_display):
    directory, record, env = owned_display
    runner = StatefulDisplayRunner("inactive")
    manager = DisplayManager(directory=directory, runner=runner)

    manager.stop(":78")

    assert not record.exists()
    assert not env.exists()
    assert runner.ports == set()
    assert "18880" not in (directory / "ports.nft").read_text()


@pytest.mark.parametrize("state", ["active", "inactive", "failed"])
def test_start_restores_missing_firewall_element_before_stream_start(
    owned_display, tmp_path, state
):
    directory, record, env = owned_display
    originals = {path: path.read_bytes() for path in (record, env)}
    runner = StatefulDisplayRunner(state)
    runner.ports.clear()
    run = runner.__call__

    def require_firewall(argv, **kwargs):
        if argv[:2] == ["systemctl", "start"]:
            assert 18880 in runner.ports
        return run(argv, **kwargs)

    manager = DisplayManager(
        directory=directory, runner=require_firewall, x11=tmp_path / "x11"
    )

    manager.start(":78")

    assert runner.ports == {18880}
    assert runner.units[f"romper-display-stream@{78}.service"] == "active"
    assert {path: path.read_bytes() for path in originals} == originals


@pytest.mark.parametrize("failure", ["firewall", "desktop", "stream"])
def test_failed_recovery_keeps_owned_files_and_port_reservation(
    owned_display, tmp_path, failure
):
    directory, record, env = owned_display
    runner = StatefulDisplayRunner("inactive")
    run = runner.__call__

    def fail_recovery(argv, **kwargs):
        failed = (
            (failure == "firewall" and argv[:3] == ["nft", "add", "element"])
            or (
                failure == "desktop"
                and argv == ["systemctl", "start", f"romper-display@{78}.service"]
            )
            or (
                failure == "stream"
                and argv
                == ["systemctl", "start", f"romper-display-stream@{78}.service"]
            )
        )
        if failed:
            runner.commands.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "Permission denied")
        return run(argv, **kwargs)

    manager = DisplayManager(
        directory=directory, runner=fail_recovery, x11=tmp_path / "x11"
    )
    manager.initialize_firewall()
    originals = {
        path: path.read_bytes() for path in (record, env, directory / "ports.nft")
    }

    with pytest.raises(ValueError):
        manager.start(":78")

    assert {path: path.read_bytes() for path in originals} == originals
    assert runner.ports == {18880}
    assert not any(command[:2] == ["systemctl", "stop"] for command in runner.commands)
    assert not any(
        command[:2] in (["nft", "destroy"], ["nft", "delete"])
        for command in runner.commands
    )


@pytest.mark.parametrize("collision", ["socket", "lock"])
@pytest.mark.parametrize("automatic", [False, True])
def test_recovery_preserves_foreign_x11_and_skips_it_when_allocating(
    owned_display, tmp_path, monkeypatch, collision, automatic
):
    directory, record, env = owned_display
    originals = {path: path.read_bytes() for path in (record, env)}
    x11 = tmp_path / "x11"
    x11.mkdir()
    foreign = x11 / "X78" if collision == "socket" else tmp_path / "foreign-lock"
    foreign.write_text("foreign")
    if collision == "lock":
        exists = Path.exists
        monkeypatch.setattr(
            Path,
            "exists",
            lambda path: True if path == Path("/tmp/.X78-lock") else exists(path),
        )
    runner = StatefulDisplayRunner("inactive")
    manager = DisplayManager(directory=directory, runner=runner, x11=x11)

    if automatic:
        assert manager.start().display == ":79"
    else:
        with pytest.raises(ValueError):
            manager.start(":78")

    assert foreign.read_text() == "foreign"
    assert {path: path.read_bytes() for path in originals} == originals
    assert runner.units[f"romper-display@{78}.service"] == "inactive"
    assert not any(command[:2] == ["systemctl", "stop"] for command in runner.commands)


def test_dead_display_keeps_stream_port_reserved_for_other_displays(
    owned_display, tmp_path
):
    directory, _, _ = owned_display
    runner = StatefulDisplayRunner("inactive")
    manager = DisplayManager(directory=directory, runner=runner, x11=tmp_path / "x11")

    with pytest.raises(ValueError, match="already reserved"):
        manager.start(":79", stream_port=18880)

    manager.initialize_firewall()
    assert "18880" in (directory / "ports.nft").read_text()
    assert runner.units[f"romper-display@{78}.service"] == "inactive"
    assert not (directory / "79.json").exists()

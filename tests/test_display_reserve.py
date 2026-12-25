"""One allocator for every display number, and a stop that proves ownership.

A run display and the desktop's own isolated displays come out of the same
scan, the same lock and the same record directory, so two allocators can never
hand out one `:N`. A stop names the generation and the kind the caller holds,
so a run can only ever stop the display it was given and the desktop path can
only ever stop a desktop display.
"""

import subprocess
import threading
from dataclasses import asdict
from pathlib import Path

import pytest

from romper.display import DisplayManager, DisplaySession, display_unit, state_lock
from romper.provision import host

RESERVE_WAIT_SECONDS = 10.0
# How long the blocked reservation is given to prove it is still waiting. The
# lock is held for the whole of it, so a slow host waits longer, not less.
BLOCKED_SECONDS = 0.3


class Units:
    """A systemd and nftables stand-in that records every command and answers
    from the units it holds."""

    def __init__(self) -> None:
        self.units: dict[str, str] = {}
        self.commands: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.commands.append(list(argv))
        if argv[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(
                argv, 0, self.units.get(argv[-1], "inactive") + "\n"
            )
        if argv[:2] == ["systemctl", "start"]:
            for unit in argv[2:]:
                self.units[unit] = "active"
            return subprocess.CompletedProcess(argv, 0, "")
        if argv[:2] == ["systemctl", "stop"]:
            for unit in argv[2:]:
                self.units[unit] = "inactive"
            return subprocess.CompletedProcess(argv, 0, "")
        if argv[0] == "nft":
            return subprocess.CompletedProcess(argv, 0, "")
        raise AssertionError(argv)

    def started(self) -> list[str]:
        return [
            unit
            for argv in self.commands
            if argv[:2] == ["systemctl", "start"]
            for unit in argv[2:]
        ]

    def stopped(self) -> list[str]:
        return [
            unit
            for argv in self.commands
            if argv[:2] == ["systemctl", "stop"]
            for unit in argv[2:]
        ]


@pytest.fixture
def manager(tmp_path) -> DisplayManager:
    """A manager whose state directory, X11 directory and lock files are this
    test's own, so no display of the host decides a reservation."""
    x11 = tmp_path / "tmp" / ".X11-unix"
    x11.mkdir(parents=True)
    return DisplayManager(
        directory=tmp_path / "state", runner=Units(), x11=x11, locks=x11.parent
    )


def _record(manager: DisplayManager, number: int) -> dict:
    import json

    return json.loads((manager.directory / f"{number}.json").read_text())


def test_reserve_never_gives_the_same_number_twice(manager):
    first = manager.reserve(kind="run")
    desktop = manager.start()
    second = manager.reserve(kind="run")
    numbers = [session.display for session in (first, desktop, second)]
    assert numbers == [":78", ":79", ":80"]
    assert [session.kind for session in (first, desktop, second)] == [
        "run",
        "desktop",
        "run",
    ]
    assert _record(manager, 78)["kind"] == "run"
    assert _record(manager, 79)["kind"] == "desktop"


def test_reserve_waits_for_the_one_lock(manager):
    """The desktop path and the run path take the same lock, so a reservation
    made while it is held cannot read the directory the other is writing."""
    held = threading.Event()
    release = threading.Event()
    reserved: list[DisplaySession] = []

    def hold() -> None:
        with state_lock(manager.directory):
            held.set()
            release.wait(RESERVE_WAIT_SECONDS)

    def reserve() -> None:
        reserved.append(manager.reserve(kind="run"))

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(RESERVE_WAIT_SECONDS)
        waiter = threading.Thread(target=reserve)
        waiter.start()
        waiter.join(BLOCKED_SECONDS)
        assert waiter.is_alive()
        assert reserved == []
    finally:
        release.set()
        holder.join(RESERVE_WAIT_SECONDS)
    waiter.join(RESERVE_WAIT_SECONDS)
    assert not waiter.is_alive()
    assert [session.display for session in reserved] == [":78"]


def test_reserve_starts_no_unit(manager):
    session = manager.reserve(kind="run")
    assert session.unit == display_unit(":78", "run")
    assert session.runtime == "/run/romper-run-display-78"
    assert session.authority == "/run/romper-run-display-78/Xauthority"
    assert len(session.generation) == 32
    assert manager.runner.started() == []
    assert _record(manager, 78)["generation"] == session.generation


def test_reserve_passes_the_kind_s_own_environment(manager):
    manager.reserve(kind="run", env={"ROMPER_RUN_DISPLAY_SIZE": "1280x800"})
    env = (manager.directory / "78.env").read_text()
    assert "ROMPER_RUN_DISPLAY_SIZE=1280x800\n" in env
    assert "ROMPER_DISPLAY=:78\n" in env


def test_reserve_refuses_an_unknown_kind_and_the_primary_desktop(manager):
    with pytest.raises(ValueError):
        manager.reserve(kind="desktop-ish")
    with pytest.raises(ValueError):
        manager.reserve(kind="run", display=":77")
    assert list(manager.directory.glob("*.json")) == []


def test_stop_accepts_the_recorded_generation(manager):
    session = manager.reserve(kind="run")
    manager.stop(":78", expected_generation=session.generation, kind="run")
    assert manager.runner.stopped() == [display_unit(":78", "run")]
    assert not (manager.directory / "78.json").exists()


def test_stop_refuses_a_stale_generation(manager):
    manager.reserve(kind="run")
    with pytest.raises(ValueError):
        manager.stop(":78", expected_generation="0" * 32, kind="run")
    assert manager.runner.stopped() == []
    assert (manager.directory / "78.json").exists()


def test_stop_refuses_a_desktop_display_from_the_run_path(manager):
    manager.start(":78")
    record = DisplaySession(**_record(manager, 78))
    assert record.kind == "desktop"
    with pytest.raises(ValueError):
        manager.stop(":78", expected_generation=record.generation, kind="run")
    with pytest.raises(ValueError):
        manager.stop(":77", kind="run")
    assert manager.runner.stopped() == []
    assert (manager.directory / "78.json").exists()


def test_stop_refuses_a_run_display_from_the_desktop_path(manager):
    manager.reserve(kind="run")
    with pytest.raises(ValueError):
        manager.stop(":78", kind="desktop")
    assert manager.runner.stopped() == []
    assert (manager.directory / "78.json").exists()


def test_a_record_written_before_this_change_still_parses(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    session = {
        "display": ":78",
        "unit": display_unit(":78"),
        "runtime": "/run/romper/display-78",
        "authority": "/run/romper/display-78/Xauthority",
        "stream_port": None,
        "generation": "a" * 32,
    }
    host.write_json(directory / "78.json", session)
    manager = DisplayManager(directory=directory, runner=Units(), x11=tmp_path / "x11")
    record = DisplaySession(**asdict(DisplaySession(**session)))
    assert record.kind == "desktop"
    assert manager.list() == []


def test_list_answers_the_desktop_surface_alone(manager):
    manager.start(":78")
    manager.reserve(kind="run", display=":79")
    manager.runner.units[display_unit(":79", "run")] = "active"
    assert [session.display for session in manager.list()] == [":78"]
    assert Path(manager.directory / "79.json").exists()


def test_a_stop_rewrites_the_port_set_past_a_record_it_cannot_read(manager):
    """A stop ends by rewriting the stream port set from the records this host
    can read, and one record of another shape must not end it there.

    Every stop and every reservation rewrites that set, so it is the one place
    that reads all the records while another display's lease is being decided.
    By the time a stop gets there its unit has gone and its own record is
    removed, so a refusal over somebody else's record would leave that release
    unfinished and the stopped display's port in the set. The unreadable
    record's own port is left out instead, and a port left out is a port the
    firewall closes.
    """
    manager.directory.mkdir(mode=0o700, parents=True)
    for number, port, extra in ((78, 18880, {}), (79, 18879, {"stream": 1})):
        session = DisplaySession(
            f":{number}",
            display_unit(f":{number}"),
            "/run/romper",
            "/run/romper/Xauthority",
            port,
        )
        host.write_json(manager.directory / f"{number}.json", asdict(session) | extra)
    manager.write_firewall()
    assert "18880" in (manager.directory / "ports.nft").read_text()

    manager.stop(":78")

    assert manager.runner.stopped() == [
        f"romper-display-stream@{78}.service",
        display_unit(":78"),
    ]
    assert not (manager.directory / "78.json").exists()
    definition = (manager.directory / "ports.nft").read_text()
    assert "18880" not in definition
    assert "18879" not in definition

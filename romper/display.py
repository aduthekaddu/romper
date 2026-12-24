import fcntl
import json
import os
import re
import secrets
import socket
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from romper.provision import host

DISPLAY = re.compile(r":(77|7[89]|[89][0-9]|1[0-9]{2})")
DIRECTORY = Path("/run/romper-displays")
# What a reserved display is for. A desktop display runs Xfce as the `romper`
# account and may carry a stream; a run display is one sandboxed worker's
# screen, runs as `romper-run`, and carries nothing else. One allocator hands
# out both, so two of them can never take the same number, and each record
# says which kind it is, so a stop can refuse a display of the other kind.
DESKTOP_KIND = "desktop"
RUN_KIND = "run"
KINDS = (DESKTOP_KIND, RUN_KIND)
# How long one systemctl or nft command may take: longer than systemd gives a
# unit to stop before it kills it.
COMMAND_TIMEOUT_SECONDS = 130.0


def display_number(display: str) -> int:
    if not isinstance(display, str) or not DISPLAY.fullmatch(display):
        raise ValueError("display must be a local display from :77 to :199")
    return int(display[1:])


def display_unit(display: str, kind: str = DESKTOP_KIND) -> str:
    number = display_number(display)
    if kind == RUN_KIND:
        return f"romper-run-display@{number}.service"
    return (
        "romper-desktop.service" if number == 77 else f"romper-display@{number}.service"
    )


def display_runtime(number: int, kind: str = DESKTOP_KIND) -> str:
    """Where this display's runtime directory is, which is where its X
    authority file lives. A run display's is the systemd runtime directory of
    its own unit, owned by the run account; a desktop display's is under the
    desktop account's own runtime directory, as it has always been."""
    if kind == RUN_KIND:
        return f"/run/romper-run-display-{number}"
    return f"/run/romper/display-{number}"


@contextmanager
def state_lock(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
    ):
        raise ValueError("unsafe manager state directory")
    fd = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("unsafe manager lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_record(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise ValueError("unsafe manager record")
        return json.load(handle)


def _environment(values: dict[str, str]) -> bytes:
    """One display's environment file, as systemd reads it. A name or a value
    that could end the line it is on, or start another, is refused rather than
    written: this file names the display a unit of romper's starts."""
    for name, value in values.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or not re.fullmatch(
            r"[A-Za-z0-9:/._-]*", value
        ):
            raise ValueError("display environment holds a name or value it cannot")
    return "".join(f"{name}={value}\n" for name, value in values.items()).encode()


@dataclass(frozen=True)
class DisplaySession:
    display: str
    unit: str
    runtime: str
    authority: str
    stream_port: int | None = None
    generation: str = "primary"
    # Added after the first records were written, so it has a default: a
    # record from an earlier version splats into this dataclass and reads as
    # the only kind that existed then.
    kind: str = DESKTOP_KIND

    def __post_init__(self) -> None:
        """Refuse a session whose fields are not the types it declares.

        A record is JSON another process wrote, and splatting a dict into a
        dataclass reads no type: a generation of `[]` passed construction and
        raised a `TypeError` where the daemon put it in a set, after the
        release pass had already decided what to stop. Every field but the
        stream port is text, so a field of another type is a record this host
        did not write, and saying so here is one `ValueError` at the read,
        which every reader of a record already handles.
        """
        for field in fields(self):
            value = getattr(self, field.name)
            if field.name == "stream_port":
                if value is not None and type(value) is not int:
                    raise ValueError("a display record's stream port is not a port")
            elif not isinstance(value, str):
                raise ValueError(f"a display record's {field.name} is not text")


def read_session(path: Path) -> DisplaySession:
    """One record, as the display session it names.

    `read_record` answers with whatever JSON is in the file, and the fields a
    session has are not that file's to choose: a record holding a field no
    session has, or missing one every session has, raises a `TypeError` from
    the construction. Readers of a record handle `OSError` and `ValueError`,
    because those are what a file this host cannot read raises, and one of
    them reads a record while another display's release is in flight. So
    every way a record can fail to be a session is a `ValueError` here, at
    the one place a record becomes one.
    """
    try:
        return DisplaySession(**read_record(path))
    except TypeError:
        raise ValueError("display record does not hold a display session") from None


class DisplayManager:
    def __init__(
        self,
        directory: Path = DIRECTORY,
        runner=subprocess.run,
        x11: Path = Path("/tmp/.X11-unix"),
        locks: Path = Path("/tmp"),
    ):
        self.directory = directory
        self.runner = runner
        self.x11 = x11
        # Where an X server writes its `.X<N>-lock`, which is the other half
        # of what says a number is taken.
        self.locks = locks

    def _run(self, *args: str, timeout: float = COMMAND_TIMEOUT_SECONDS):
        result = self.runner(
            list(args), capture_output=True, text=True, timeout=timeout
        )
        if result.returncode:
            raise ValueError("display lifecycle command failed")
        return result

    def _remove_stream_port(self, port: int) -> None:
        try:
            self._run(
                "nft",
                "destroy",
                "element",
                "inet",
                "romper",
                "display_ports",
                "{",
                str(port),
                "}",
            )
        except ValueError:
            result = self._run("nft", "-j", "list", "sets", "inet")
            sets = json.loads(result.stdout)["nftables"]
            if any(
                item.get("set", {}).get("family") == "inet"
                and item["set"].get("table") == "romper"
                and item["set"].get("name") == "display_ports"
                for item in sets
            ):
                raise

    def _path(self, display: str) -> Path:
        return self.directory / f"{display_number(display)}.json"

    def _record_paths(self) -> list[Path]:
        return sorted(self.directory.glob("*.json"))

    def _records(self) -> list[DisplaySession]:
        return [read_session(path) for path in self._record_paths()]

    def _readable_records(self) -> list[DisplaySession]:
        """Every record this host can read as a session, each read on its own,
        for the one caller that must not fail over somebody else's record."""
        found = []
        for path in self._record_paths():
            try:
                found.append(read_session(path))
            except (OSError, ValueError):
                continue
        return found

    def records(self, kind: str) -> list[DisplaySession]:
        """Every record of this kind, whatever its unit is doing. A run's
        record is its lease, so for that kind this is every number a run was
        given and has not released."""
        return [record for record in self._records() if record.kind == kind]

    def record(self, display: str) -> DisplaySession | None:
        """This one display's record, or None when it has none.

        One record is one lease, so a caller asking about one number reads
        that number's own file and no other: a record it cannot read raises
        here rather than taking every other display's lease down with it, as
        reading them as one list does.
        """
        path = self._path(display)
        if not path.exists():
            return None
        return read_session(path)

    def _occupied(self, number: int) -> bool:
        """Whether something already holds this number: the X socket, or the
        lock file an X server writes beside the socket directory. Both are read
        from the X11 directory this manager was given, so one manager's view of
        what is free is one directory's.

        `/tmp/.X11-unix` is world-writable and sticky on every host romper
        runs on, so any account can create an `X<N>` in it. This check is
        advisory, as the plan says: it keeps romper from taking a number
        something else is using, and it is no boundary.
        """
        return (self.x11 / f"X{number}").exists() or (
            self.locks / f".X{number}-lock"
        ).exists()

    def _state(self, unit: str) -> str:
        state = self._run(
            "systemctl", "show", "--property=ActiveState", "--value", unit
        ).stdout.strip()
        if state not in {"active", "inactive", "failed"}:
            raise ValueError("display unit state is unknown or changing")
        return state

    def status(self, display: str = ":77") -> DisplaySession:
        if display == ":77":
            record = DisplaySession(
                display, display_unit(display), "/run/romper", "/run/romper/Xauthority"
            )
        else:
            record = read_session(self._path(display))
        if self._state(record.unit) != "active":
            raise ValueError("display is not active")
        return record

    def list(self) -> list[DisplaySession]:
        """The desktop displays this host is running. A run's display is not
        one of them: it belongs to a run, the desktop surfaces have no use for
        it, and nothing that lists displays should offer it to be stopped."""
        result = [
            record
            for record in self._records()
            if record.kind == DESKTOP_KIND and self._state(record.unit) == "active"
        ]
        if self._state("romper-desktop.service") == "active":
            result.insert(
                0,
                DisplaySession(
                    ":77",
                    "romper-desktop.service",
                    "/run/romper",
                    "/run/romper/Xauthority",
                ),
            )
        return result

    def reserve(
        self,
        *,
        kind: str,
        display: str | None = None,
        env: dict[str, str] | None = None,
    ) -> DisplaySession:
        """Take one display number for this kind and write its record. No unit
        is started here: the caller starts the unit the record names, which is
        why the record always exists before the display does.

        Every number romper hands out comes through this allocator, under one
        lock and in one record directory, so the desktop path and the run path
        can never take the same `:N`. `env` holds what the kind's own unit
        reads from the display's environment file, beyond the display and its
        runtime directory.
        """
        if kind not in KINDS:
            raise ValueError(f"display kind must be one of {', '.join(KINDS)}")
        if display is not None and display_number(display) == 77:
            raise ValueError("the primary desktop is managed by romper start")
        with state_lock(self.directory):
            record, _ = self._reserve(kind=kind, display=display, env=env)
        return record

    def _reserve(
        self,
        *,
        kind: str,
        display: str | None = None,
        stream_port: int | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[DisplaySession, bool]:
        """The allocator itself, inside the caller's `state_lock`: the free
        number scan, the occupancy check and the record write. It returns the
        display's record and whether this call is the one that wrote it, so a
        caller that starts units knows whether it has a record of its own to
        remove when a start fails."""
        if display is None:
            for number in range(78, 200):
                candidate = f":{number}"
                path = self._path(candidate)
                if path.exists():
                    # A run's record is its lease: it is written before the
                    # display starts and removed when the run that holds it
                    # releases it, so a number that still has one is taken
                    # whatever its unit is doing. A desktop record is reused
                    # instead, which is how a stopped isolated desktop comes
                    # back at the number it had.
                    if kind == RUN_KIND:
                        continue
                    record = read_session(path)
                    if self._state(record.unit) == "active":
                        continue
                    if stream_port != record.stream_port or record.kind != kind:
                        continue
                if not self._occupied(number):
                    display = candidate
                    break
            if display is None:
                raise ValueError("no display is free")
        path = self._path(display)
        number = display_number(display)
        if path.exists():
            if kind == RUN_KIND:
                raise ValueError(f"{display} is already reserved")
            record = read_session(path)
            if record.kind != kind:
                raise ValueError("display is reserved for another kind of display")
            if stream_port is not None and stream_port != record.stream_port:
                raise ValueError(
                    "display already exists with different stream settings"
                )
            if self._state(record.unit) != "active" and self._occupied(number):
                raise ValueError("display is already occupied")
            return record, False
        if self._occupied(number):
            raise ValueError("display is already occupied")
        if stream_port is not None:
            from romper.provision import services

            reserved = {8780, 8781, 8782, 8783, 8784, 8785, 8443, 8444, 8445, 8786}
            if services.ENV.exists():
                reserved.update(
                    int(value)
                    for key, value in services.read_env().items()
                    if key.endswith("_PORT") and value.isdigit()
                )
            if stream_port in reserved:
                raise ValueError("stream port is reserved by a configured service")
            if type(stream_port) is not int or not 1024 <= stream_port <= 65535:
                raise ValueError("stream port is invalid")
            if any(record.stream_port == stream_port for record in self._records()):
                raise ValueError("stream port is already reserved")
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", stream_port))
        runtime = display_runtime(number, kind)
        record = DisplaySession(
            display,
            display_unit(display, kind),
            runtime,
            f"{runtime}/Xauthority",
            stream_port,
            secrets.token_hex(16),
            kind,
        )
        host.write_private(
            self.directory / f"{number}.env",
            _environment(
                {
                    "ROMPER_DISPLAY": display,
                    "ROMPER_RUNTIME": runtime,
                    "ROMPER_STREAM_PORT": str(stream_port or 0),
                    **(env or {}),
                }
            ),
        )
        host.write_json(path, asdict(record))
        self.write_firewall()
        return record, True

    def start_reserved(self, record: DisplaySession) -> DisplaySession:
        """Start the unit of a display that is already reserved.

        The record is read again under the lock and must still be the one the
        caller holds, so a reservation that was released and taken again in
        between starts nothing. It is the run path's half of `start`: no Xfce,
        no stream, no firewall element.
        """
        with state_lock(self.directory):
            path = self._path(record.display)
            if not path.exists():
                raise ValueError("display is no longer reserved")
            if read_session(path) != record:
                raise ValueError("display is no longer the caller's reservation")
            self._run("systemctl", "start", record.unit)
            if self._state(record.unit) != "active":
                raise ValueError("display unit did not stay active")
            return record

    def unit_invocation_id(self, unit: str) -> str:
        """The invocation systemd started this unit with, which tells one run
        of a unit from the next of the same name."""
        value = self._run(
            "systemctl", "show", "--property=InvocationID", "--value", unit
        ).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{32}", value):
            raise ValueError("display unit has no invocation of its own")
        return value

    def start(
        self, display: str | None = None, *, stream_port: int | None = None
    ) -> DisplaySession:
        if display is not None and display_number(display) == 77:
            raise ValueError("the primary desktop is managed by romper start")
        with state_lock(self.directory):
            record, fresh = self._reserve(
                kind=DESKTOP_KIND, display=display, stream_port=stream_port
            )
            number = display_number(record.display)
            path = self._path(record.display)
            env_path = self.directory / f"{number}.env"
            stream_port = record.stream_port
            if not fresh:
                state = self._state(record.unit)
                if record.stream_port is not None:
                    self._run(
                        "nft",
                        "add",
                        "element",
                        "inet",
                        "romper",
                        "display_ports",
                        "{",
                        str(record.stream_port),
                        "}",
                    )
                if state != "active":
                    self._run("systemctl", "start", record.unit)
                if record.stream_port is not None:
                    self._run(
                        "systemctl", "start", f"romper-display-stream@{number}.service"
                    )
                return record
            firewall_added = False
            try:
                if stream_port is not None:
                    self._run(
                        "nft",
                        "add",
                        "element",
                        "inet",
                        "romper",
                        "display_ports",
                        "{",
                        str(stream_port),
                        "}",
                    )
                    firewall_added = True
                self._run("systemctl", "start", record.unit)
                if stream_port is not None:
                    self._run(
                        "systemctl", "start", f"romper-display-stream@{number}.service"
                    )
            except BaseException:
                try:
                    self._run(
                        "systemctl",
                        "stop",
                        f"romper-display-stream@{number}.service",
                        record.unit,
                    )
                    if firewall_added:
                        self._remove_stream_port(stream_port)
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                else:
                    path.unlink(missing_ok=True)
                    env_path.unlink(missing_ok=True)
                    self.write_firewall()
                raise
            return record

    def write_firewall(self):
        """Write the set of stream ports the displays hold, from the records
        this host can read.

        Every stop and every reservation ends here, so this is the one place
        that reads all the records while another display's lease is being
        decided: a record this host cannot read would end that display's stop
        after its unit had gone and its own record had been removed, leaving
        the release unfinished and every release after it undone (B9). So a
        record that is not a session is left out of the set instead. A port
        left out is a port the firewall closes, which is the safe way to be
        wrong about one, and the number whose record cannot be read keeps its
        lease until a start can read it.
        """
        ports = sorted(
            record.stream_port
            for record in self._readable_records()
            if record.stream_port is not None
        )
        elements = (
            f" elements = {{ {', '.join(str(port) for port in ports)} }};"
            if ports
            else ""
        )
        definition = f"set display_ports {{ type inet_service;{elements} }}\n"
        host.write_private(self.directory / "ports.nft", definition.encode())

    def initialize_firewall(self):
        with state_lock(self.directory):
            path = self.directory / "ports.nft"
            try:
                info = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077
                ):
                    raise ValueError("unsafe display firewall definition")
            self.write_firewall()

    def stop(
        self,
        display: str,
        *,
        expected_generation: str | None = None,
        kind: str | None = None,
        timeout: float = COMMAND_TIMEOUT_SECONDS,
    ) -> None:
        """Stop the display this record names, and remove the record.

        `expected_generation` is the record's own `generation`, as the caller
        persisted it when the display was reserved. A caller that names one
        stops only the display it was given: a number that was released and
        reserved again carries a new generation, so a late stop refuses
        instead of ending a display that belongs to somebody else. `kind`
        holds the same line between the two paths, so the run path can never
        stop a desktop display and the desktop path can never stop a run's.
        Both are checked before anything is stopped, so a refusal leaves the
        display and its record exactly as they were.

        `timeout` bounds the wait for systemd. A stop it cuts short keeps the
        record, and systemd goes on with it, so a later stop ends at once.
        """
        if display_number(display) == 77:
            raise ValueError("the primary desktop cannot be stopped by an agent")
        with state_lock(self.directory):
            path = self._path(display)
            if not path.exists():
                raise ValueError("display is not managed by romper")
            record = read_session(path)
            if kind is not None and record.kind != kind:
                raise ValueError(f"{display} is not a {kind} display")
            if (
                expected_generation is not None
                and record.generation != expected_generation
            ):
                raise ValueError(f"{display} is not the display the caller was given")
            number = display_number(display)
            units = (
                [record.unit]
                if record.kind == RUN_KIND
                else [f"romper-display-stream@{number}.service", record.unit]
            )
            self._run("systemctl", "stop", *units, timeout=timeout)
            if record.stream_port is not None:
                self._remove_stream_port(record.stream_port)
            path.unlink()
            (self.directory / f"{number}.env").unlink(missing_ok=True)
            self.write_firewall()


def wait_ready(display):
    import time

    from romper import desktop

    deadline = time.monotonic() + 110
    while time.monotonic() < deadline:
        try:
            env = desktop.current_env(display=display)
            result = subprocess.run(
                desktop.as_desktop_user(["xdpyinfo"], env),
                capture_output=True,
                timeout=5,
                check=False,
            )
            if result.returncode == 0:
                return
        except (OSError, ValueError, desktop.DesktopError, subprocess.SubprocessError):
            pass
        time.sleep(0.2)
    raise ValueError("isolated desktop did not become ready")


if __name__ == "__main__":
    import sys

    if sys.argv[1] == "firewall":
        DisplayManager().initialize_firewall()
    else:
        wait_ready(sys.argv[1])

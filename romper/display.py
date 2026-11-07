import fcntl
import json
import os
import re
import secrets
import socket
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from romper.provision import host

DISPLAY = re.compile(r":(77|7[89]|[89][0-9]|1[0-9]{2})")
DIRECTORY = Path("/run/romper-displays")


def display_number(display: str) -> int:
    if not isinstance(display, str) or not DISPLAY.fullmatch(display):
        raise ValueError("display must be a local display from :77 to :199")
    return int(display[1:])


def display_unit(display: str) -> str:
    number = display_number(display)
    return (
        "romper-desktop.service" if number == 77 else f"romper-display@{number}.service"
    )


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


@dataclass(frozen=True)
class DisplaySession:
    display: str
    unit: str
    runtime: str
    authority: str
    stream_port: int | None = None
    generation: str = "primary"


class DisplayManager:
    def __init__(
        self,
        directory: Path = DIRECTORY,
        runner=subprocess.run,
        x11: Path = Path("/tmp/.X11-unix"),
    ):
        self.directory = directory
        self.runner = runner
        self.x11 = x11

    def _run(self, *args: str):
        result = self.runner(list(args), capture_output=True, text=True, timeout=130)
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

    def _records(self) -> list[DisplaySession]:
        return [
            DisplaySession(**read_record(path))
            for path in sorted(self.directory.glob("*.json"))
        ]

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
            record = DisplaySession(**read_record(self._path(display)))
        if self._state(record.unit) != "active":
            raise ValueError("display is not active")
        return record

    def list(self) -> list[DisplaySession]:
        result = [
            record for record in self._records() if self._state(record.unit) == "active"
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

    def start(
        self, display: str | None = None, *, stream_port: int | None = None
    ) -> DisplaySession:
        if display is not None and display_number(display) == 77:
            raise ValueError("the primary desktop is managed by romper start")
        with state_lock(self.directory):
            if display is None:
                for number in range(78, 200):
                    candidate = f":{number}"
                    path = self._path(candidate)
                    if path.exists():
                        record = DisplaySession(**read_record(path))
                        if self._state(record.unit) == "active":
                            continue
                        if (
                            stream_port is not None
                            and stream_port != record.stream_port
                        ):
                            continue
                    if (
                        not (self.x11 / f"X{number}").exists()
                        and not Path(f"/tmp/.X{number}-lock").exists()
                    ):
                        display = candidate
                        break
                if display is None:
                    raise ValueError("no display is free")
            path = self._path(display)
            number = display_number(display)
            if path.exists():
                record = DisplaySession(**read_record(path))
                if stream_port is not None and stream_port != record.stream_port:
                    raise ValueError(
                        "display already exists with different stream settings"
                    )
                state = self._state(record.unit)
                if state != "active" and (
                    (self.x11 / f"X{number}").exists()
                    or Path(f"/tmp/.X{number}-lock").exists()
                ):
                    raise ValueError("display is already occupied")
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
            if (self.x11 / f"X{number}").exists() or Path(
                f"/tmp/.X{number}-lock"
            ).exists():
                raise ValueError("display is already occupied")
            if stream_port is not None:
                from romper.provision import services

                reserved = {8780, 8781, 8782, 8783, 8784, 8785, 8443, 8444}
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
            runtime = f"/run/romper/display-{number}"
            record = DisplaySession(
                display,
                display_unit(display),
                runtime,
                f"{runtime}/Xauthority",
                stream_port,
                secrets.token_hex(16),
            )
            env = f"ROMPER_DISPLAY={display}\nROMPER_RUNTIME={runtime}\nROMPER_STREAM_PORT={stream_port or 0}\n"
            env_path = self.directory / f"{number}.env"
            host.write_private(env_path, env.encode())
            host.write_json(path, asdict(record))
            self.write_firewall()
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
        ports = sorted(
            record.stream_port
            for record in self._records()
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

    def stop(self, display: str) -> None:
        if display_number(display) == 77:
            raise ValueError("the primary desktop cannot be stopped by an agent")
        with state_lock(self.directory):
            path = self._path(display)
            if not path.exists():
                raise ValueError("display is not managed by romper")
            record = DisplaySession(**read_record(path))
            number = display_number(display)
            self._run(
                "systemctl",
                "stop",
                f"romper-display-stream@{number}.service",
                record.unit,
            )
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

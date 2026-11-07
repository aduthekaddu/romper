import os
import selectors
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from romper import apps, catalog, desktop
from romper.display import DisplayManager

Runner = Callable[..., subprocess.CompletedProcess]
KEYS = r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*"
DISPLAY_PATTERN = r"^:(?:77|7[89]|[89][0-9]|1[0-9]{2})$"
EXEC_CLEANUP_TIMEOUT = 3
Modifier = Literal["ctrl", "alt", "shift", "super"]


def _stop_exec_scope(unit: str):
    try:
        stopped = subprocess.run(
            ["systemctl", "stop", unit],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=EXEC_CLEANUP_TIMEOUT,
            check=False,
        )
        state = subprocess.run(
            ["systemctl", "show", "--property=LoadState,ControlGroup", unit],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=EXEC_CLEANUP_TIMEOUT,
            check=False,
        )
        lines = state.stdout.splitlines()
        properties = dict(line.split("=", 1) for line in lines if "=" in line)
        group = f"/system.slice/{unit}"
        if (
            state.returncode
            or len(lines) != 2
            or set(properties) != {"LoadState", "ControlGroup"}
            or properties["LoadState"] not in {"loaded", "not-found"}
            or properties["ControlGroup"] not in {"", group}
            or (stopped.returncode and properties["LoadState"] != "not-found")
        ):
            raise ValueError("command scope cleanup could not be confirmed")
        directory = Path("/sys/fs/cgroup") / group.removeprefix("/")
        try:
            events = (directory / "cgroup.events").read_text()
        except FileNotFoundError:
            try:
                directory.stat()
            except FileNotFoundError:
                return
            raise ValueError("command scope cleanup could not be confirmed") from None
        entries = [line.split() for line in events.splitlines()]
        if any(len(entry) != 2 for entry in entries):
            raise ValueError("command scope cleanup could not be confirmed")
        values = dict(entries)
        if values.get("populated") != "0":
            raise ValueError("command scope still has running processes")
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("command scope cleanup could not be confirmed") from error


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class DesktopArguments(Arguments):
    display: str = Field(default=":77", pattern=DISPLAY_PATTERN)


class Screenshot(DesktopArguments):
    pass


class Move(DesktopArguments):
    x: int = Field(ge=0)
    y: int = Field(ge=0)


class Click(Move):
    button: Literal["left", "middle", "right"] = "left"
    modifiers: list[Modifier] = Field(default_factory=list, max_length=4)


class Drag(Click):
    to_x: int = Field(ge=0)
    to_y: int = Field(ge=0)


class Type(DesktopArguments):
    text: str = Field(max_length=10000, pattern=r"^[^\x00]*$")


class Key(DesktopArguments):
    keys: str = Field(min_length=1, max_length=120, pattern=f"^{KEYS}$")


class Scroll(DesktopArguments):
    direction: Literal["up", "down", "left", "right"]
    amount: int = Field(default=1, ge=1, le=100)


class LaunchApp(DesktopArguments):
    app_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,30}$")


class Windows(DesktopArguments):
    action: Literal["list", "focus", "move", "resize", "close"] = "list"
    window: int | None = Field(default=None, gt=0)
    x: int | None = Field(default=None, ge=0)
    y: int | None = Field(default=None, ge=0)
    width: int | None = Field(default=None, ge=1, le=7680)
    height: int | None = Field(default=None, ge=1, le=4320)

    @model_validator(mode="after")
    def action_fields(self):
        required = {
            "list": set(),
            "focus": {"window"},
            "move": {"window", "x", "y"},
            "resize": {"window", "width", "height"},
            "close": {"window"},
        }[self.action]
        supplied = {
            key
            for key in ("window", "x", "y", "width", "height")
            if getattr(self, key) is not None
        }
        if supplied != required:
            raise ValueError("window action has missing or unrelated fields")
        return self


class Clipboard(DesktopArguments):
    action: Literal["read", "write"] = "read"
    text: str | None = Field(default=None, max_length=10000, pattern=r"^[^\x00]*$")

    @model_validator(mode="after")
    def action_fields(self):
        if (self.action == "write") != (self.text is not None):
            raise ValueError("clipboard write requires text; read accepts no text")
        return self


class A11yAction(DesktopArguments):
    control_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    action: Literal["click", "type", "set-value", "focus", "toggle", "select"]
    value: str | None = Field(default=None, max_length=10000, pattern=r"^[^\x00]*$")

    @model_validator(mode="after")
    def action_fields(self):
        if (self.action in {"type", "set-value", "select"}) != (self.value is not None):
            raise ValueError("this accessibility action has invalid value arguments")
        return self


class Exec(Arguments):
    command: str = Field(min_length=1, max_length=10000, pattern=r"^[^\x00]*$")
    cwd: str = Field(
        default="/home/romper",
        min_length=1,
        max_length=4096,
        pattern=r"^/[^\x00\r\n]*$",
    )
    timeout: int = Field(default=30, ge=1, le=120)


class DisplayCreate(Arguments):
    display: str | None = Field(default=None, pattern=DISPLAY_PATTERN)
    stream_port: int | None = Field(default=None, ge=1024, le=65535)


class DisplayStop(DesktopArguments):
    pass


class RecordStart(DesktopArguments):
    duration: int | None = Field(default=None, ge=1, le=86400)


class RecordStop(Arguments):
    recording_id: str = Field(pattern=r"^[a-f0-9]{32}$")


@dataclass(frozen=True)
class Tool:
    arguments: type[Arguments]
    description: str


TOOLS = {
    "screenshot": Tool(Screenshot, "Capture a display as a PNG image."),
    "click": Tool(Click, "Click a position, optionally holding modifier keys."),
    "double_click": Tool(Click, "Double-click a position."),
    "triple_click": Tool(Click, "Triple-click a position."),
    "move": Tool(Move, "Move the pointer to a position."),
    "drag": Tool(Drag, "Drag between two positions."),
    "type": Tool(Type, "Type literal text into the focused window."),
    "key": Tool(Key, "Press one X11 key combination such as ctrl+l."),
    "scroll": Tool(Scroll, "Scroll in the focused window."),
    "launch_app": Tool(LaunchApp, "Launch an installed app by catalog ID."),
    "windows": Tool(Windows, "List, focus, move, resize, or close windows."),
    "clipboard": Tool(Clipboard, "Read or write the display clipboard."),
    "a11y_tree": Tool(Screenshot, "Inspect named controls in the active window."),
    "a11y_action": Tool(A11yAction, "Act on a current accessibility control ID."),
    "exec": Tool(Exec, "Run a noninteractive command as romper. Requires mcp:exec."),
    "display_create": Tool(DisplayCreate, "Create an isolated Xfce display."),
    "display_list": Tool(Arguments, "List desktop displays."),
    "display_stop": Tool(DisplayStop, "Stop an owned isolated display."),
    "record_start": Tool(RecordStart, "Record a display within configured limits."),
    "record_stop": Tool(RecordStop, "Stop and finalize a recording."),
    "record_list": Tool(Arguments, "List recordings and their state."),
}


class DesktopTools:
    def __init__(self, runner: Runner = subprocess.run):
        from romper.mcp.accessibility import Accessibility

        self.runner = runner
        self.accessibility = Accessibility(
            lambda argv, display: self._run(argv, display=display),
            generation=lambda display: self._env(display)["ROMPER_DISPLAY_GENERATION"],
        )

    def _env(self, display: str):
        return desktop.current_env(display=display)

    def _run(
        self,
        argv: list[str],
        *,
        data: bytes | None = None,
        display: str = ":77",
        capture_output: bool = True,
    ) -> bytes:
        command = desktop.as_desktop_user(argv, self._env(display))
        output = (
            {"capture_output": True}
            if capture_output
            else {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        )
        result = self.runner(command, input=data, timeout=30, **output)
        if result.returncode:
            raise ValueError("desktop action failed")
        return result.stdout or b""

    def screenshot(self, display: str = ":77") -> bytes:
        Screenshot(display=display)
        return self._run(
            [sys.executable, "-I", "-m", "romper.mcp.capture"], display=display
        )

    def _bounds(self, x, y, display):
        width, height = map(
            int, self._run(["xdotool", "getdisplaygeometry"], display=display).split()
        )
        if x >= width or y >= height:
            raise ValueError("position is outside the desktop")

    def _gesture(self, args: Click, count: int = 1, end: tuple[int, int] | None = None):
        self._bounds(args.x, args.y, args.display)
        if end:
            self._bounds(*end, args.display)
        number = {"left": "1", "middle": "2", "right": "3"}[args.button]
        down = [item for modifier in args.modifiers for item in ("keydown", modifier)]
        up = [
            item
            for modifier in reversed(args.modifiers)
            for item in ("keyup", modifier)
        ]
        action = (
            [
                "mousedown",
                number,
                "mousemove",
                "--sync",
                str(end[0]),
                str(end[1]),
                "mouseup",
                number,
            ]
            if end
            else (
                ["click", number]
                if count == 1
                else ["click", "--repeat", str(count), "--delay", "100", number]
            )
        )
        try:
            self._run(
                [
                    "xdotool",
                    *down,
                    "mousemove",
                    "--sync",
                    str(args.x),
                    str(args.y),
                    *action,
                    *up,
                ],
                display=args.display,
            )
        finally:
            if down or end:
                release = ["mouseup", number] if end else []
                self._run(["xdotool", *release, *up], display=args.display)

    def click(
        self, x: int, y: int, button: str = "left", modifiers=None, display=":77"
    ):
        self._gesture(
            Click(x=x, y=y, button=button, modifiers=modifiers or [], display=display)
        )

    def double_click(self, x, y, button="left", modifiers=None, display=":77"):
        self._gesture(
            Click(x=x, y=y, button=button, modifiers=modifiers or [], display=display),
            2,
        )

    def triple_click(self, x, y, button="left", modifiers=None, display=":77"):
        self._gesture(
            Click(x=x, y=y, button=button, modifiers=modifiers or [], display=display),
            3,
        )

    def move(self, x, y, display=":77"):
        args = Move(x=x, y=y, display=display)
        self._bounds(args.x, args.y, display)
        self._run(["xdotool", "mousemove", "--sync", str(x), str(y)], display=display)

    def drag(self, x, y, to_x, to_y, button="left", modifiers=None, display=":77"):
        args = Drag(
            x=x,
            y=y,
            to_x=to_x,
            to_y=to_y,
            button=button,
            modifiers=modifiers or [],
            display=display,
        )
        self._gesture(args, end=(to_x, to_y))

    def type(self, text: str, display=":77"):
        args = Type(text=text, display=display)
        self._run(
            ["xdotool", "type", "--clearmodifiers", "--delay", "1", "--file", "-"],
            data=args.text.encode(),
            display=display,
        )

    def key(self, keys: str, display=":77"):
        args = Key(keys=keys, display=display)
        self._run(["xdotool", "key", "--clearmodifiers", args.keys], display=display)

    def scroll(self, direction: str, amount: int = 1, display=":77"):
        args = Scroll(direction=direction, amount=amount, display=display)
        button = {"up": "4", "down": "5", "left": "6", "right": "7"}[args.direction]
        self._run(
            ["xdotool", "click", "--repeat", str(args.amount), "--delay", "20", button],
            display=display,
        )

    def windows(
        self,
        action="list",
        window=None,
        x=None,
        y=None,
        width=None,
        height=None,
        display=":77",
    ):
        args = Windows(
            action=action,
            window=window,
            x=x,
            y=y,
            width=width,
            height=height,
            display=display,
        )
        available = self._run(
            ["xprop", "-root", "_NET_CLIENT_LIST"], display=display
        ).decode()
        import re

        ids = [int(value, 16) for value in re.findall(r"0x[0-9a-fA-F]+", available)]
        if action == "list":
            return [
                {
                    "id": ident,
                    "name": self._run(
                        ["xdotool", "getwindowname", str(ident)], display=display
                    )
                    .decode(errors="replace")
                    .strip(),
                }
                for ident in ids
            ]
        if args.window not in ids:
            raise ValueError("window is not on the selected display")
        command = {
            "focus": ["windowactivate", "--sync", str(window)],
            "move": ["windowmove", str(window), str(x), str(y)],
            "resize": ["windowsize", str(window), str(width), str(height)],
            "close": ["windowclose", str(window)],
        }[action]
        self._run(["xdotool", *command], display=display)

    def clipboard(self, action="read", text=None, display=":77"):
        args = Clipboard(action=action, text=text, display=display)
        if action == "read":
            command = desktop.as_desktop_user(
                ["xclip", "-selection", "clipboard", "-out"], self._env(display)
            )
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            output = bytearray()
            errors = bytearray()
            deadline = time.monotonic() + 30
            try:
                with selectors.DefaultSelector() as selector:
                    for pipe, buffer in (
                        (process.stdout, output),
                        (process.stderr, errors),
                    ):
                        os.set_blocking(pipe.fileno(), False)
                        selector.register(pipe, selectors.EVENT_READ, buffer)
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, 30)
                        for key, _ in selector.select(remaining):
                            if time.monotonic() >= deadline:
                                raise subprocess.TimeoutExpired(command, 30)
                            buffer = key.data
                            chunk = os.read(
                                key.fileobj.fileno(), min(65536, 100001 - len(buffer))
                            )
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            if len(buffer) + len(chunk) > 100000:
                                raise ValueError("clipboard exceeds the read limit")
                            buffer.extend(chunk)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, 30)
                    try:
                        process.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        raise subprocess.TimeoutExpired(command, 30) from None
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                process.stdout.close()
                process.stderr.close()
            if process.returncode:
                if (
                    process.returncode == 1
                    and not output
                    and bytes(errors).strip()
                    in {
                        b"Error: target STRING not available",
                        b"Error: target UTF8_STRING not available",
                    }
                ):
                    return ""
                raise ValueError("desktop action failed")
            return output.decode(errors="replace")
        self._run(
            ["xclip", "-selection", "clipboard", "-in", "-loops", "0", "-silent"],
            data=args.text.encode(),
            display=display,
            capture_output=False,
        )

    def launch_app(self, app_id: str, display=":77"):
        LaunchApp(app_id=app_id, display=display)
        recipe = catalog.load().get(app_id)
        if recipe is None:
            raise ValueError("app is not in the catalog")
        record = apps.read_state().get(app_id)
        if record is None:
            raise ValueError("app is not installed")
        return desktop.launch(
            recipe,
            apps.binary_path(recipe, record.get("version")),
            self._env(display),
            wait=20,
        )

    def a11y_tree(self, display=":77"):
        return self.accessibility.tree(display)

    def a11y_action(self, control_id, action, value=None, display=":77"):
        A11yAction(control_id=control_id, action=action, value=value, display=display)
        return self.accessibility.action(display, control_id, action, value)

    def exec(self, command, cwd="/home/romper", timeout=30):
        args = Exec(command=command, cwd=cwd, timeout=timeout)
        directory = Path(args.cwd).resolve(strict=True)
        if not directory.is_dir():
            raise ValueError("command working directory is not a directory")
        env = {
            "HOME": "/home/romper",
            "USER": "romper",
            "LOGNAME": "romper",
            "PATH": "/opt/romper/apps/bin:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
        }
        unit = f"romper-exec-{uuid.uuid4().hex}.scope"
        argv = [
            "systemd-run",
            "--system",
            "--scope",
            "--quiet",
            "--collect",
            "--no-ask-password",
            "--expand-environment=no",
            "--description=romper exec",
            "--slice=system.slice",
            f"--unit={unit}",
            "--property=KillMode=control-group",
            "--property=KillSignal=SIGKILL",
            "--property=TimeoutStopSec=2",
            f"--property=RuntimeMaxSec={args.timeout + 10}",
            "--property=BindsTo=romper-mcp.service",
            "--property=After=romper-mcp.service",
            "--",
            *desktop.as_desktop_user(["sh", "-c", args.command], env),
        ]
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=directory,
            start_new_session=True,
        )
        output = {"stdout": bytearray(), "stderr": bytearray()}
        truncated = False
        deadline = time.monotonic() + args.timeout
        try:
            with selectors.DefaultSelector() as selector:
                for label, pipe in (
                    ("stdout", process.stdout),
                    ("stderr", process.stderr),
                ):
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, label)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("command exceeded its timeout")
                    for key, _ in selector.select(min(remaining, 0.1)):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        buffer = output[key.data]
                        available = 65536 - len(buffer)
                        buffer.extend(chunk[:available])
                        truncated = truncated or len(chunk) > available
                process.wait(timeout=max(0.01, deadline - time.monotonic()))
        finally:
            try:
                try:
                    if process.poll() is None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    process.wait(timeout=EXEC_CLEANUP_TIMEOUT)
                except (OSError, subprocess.TimeoutExpired) as error:
                    raise ValueError("command launcher cleanup failed") from error
                finally:
                    _stop_exec_scope(unit)
            finally:
                process.stdout.close()
                process.stderr.close()
        return {
            "returncode": process.returncode,
            "stdout": output["stdout"].decode(errors="replace"),
            "stderr": output["stderr"].decode(errors="replace"),
            "truncated": truncated,
        }

    def display_create(self, display=None, stream_port=None):
        return asdict(DisplayManager().start(display, stream_port=stream_port))

    def display_list(self):
        return [asdict(record) for record in DisplayManager().list()]

    def display_stop(self, display=":77"):
        DisplayManager().stop(display)

    def record_start(self, display=":77", duration=None):
        from romper.record import Recorder

        return asdict(Recorder.configured().start(display, duration=duration))

    def record_stop(self, recording_id):
        from romper.record import Recorder

        return asdict(Recorder.configured().stop(recording_id))

    def record_list(self):
        from romper.record import Recorder

        return [asdict(record) for record in Recorder.configured().list()]

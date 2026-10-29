import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from romper import apps, catalog, desktop

Runner = Callable[..., subprocess.CompletedProcess]
KEYS = r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*"


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Screenshot(Arguments):
    pass


class Click(Arguments):
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    button: Literal["left", "middle", "right"] = "left"


class Type(Arguments):
    text: str = Field(max_length=10000, pattern=r"^[^\x00]*$")


class Key(Arguments):
    keys: str = Field(min_length=1, max_length=120, pattern=f"^{KEYS}$")


class Scroll(Arguments):
    direction: Literal["up", "down", "left", "right"]
    amount: int = Field(default=1, ge=1, le=100)


class LaunchApp(Arguments):
    app_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,30}$")


@dataclass(frozen=True)
class Tool:
    arguments: type[Arguments]
    description: str


TOOLS = {
    "screenshot": Tool(Screenshot, "Capture the desktop as a PNG image."),
    "click": Tool(Click, "Click a position on the desktop."),
    "type": Tool(Type, "Type literal text into the focused window."),
    "key": Tool(Key, "Press one X11 key combination such as ctrl+l."),
    "scroll": Tool(Scroll, "Scroll in the focused window."),
    "launch_app": Tool(LaunchApp, "Launch an installed app by catalog ID."),
}


class DesktopTools:
    def __init__(self, runner: Runner = subprocess.run):
        self.runner = runner

    def _run(self, argv: list[str], *, data: bytes | None = None) -> bytes:
        command = desktop.as_desktop_user(argv, desktop.current_env())
        result = self.runner(command, input=data, capture_output=True, timeout=30)
        if result.returncode:
            raise ValueError("desktop action failed")
        return result.stdout

    def screenshot(self) -> bytes:
        return self._run([sys.executable, "-I", "-m", "romper.mcp.capture"])

    def click(self, x: int, y: int, button: str = "left") -> None:
        args = Click(x=x, y=y, button=button)
        width, height = map(int, self._run(["xdotool", "getdisplaygeometry"]).split())
        if args.x >= width or args.y >= height:
            raise ValueError("click is outside the desktop")
        number = {"left": "1", "middle": "2", "right": "3"}[args.button]
        self._run(["xdotool", "mousemove", "--sync", str(x), str(y), "click", number])

    def type(self, text: str) -> None:
        args = Type(text=text)
        self._run(
            ["xdotool", "type", "--clearmodifiers", "--delay", "1", "--file", "-"],
            data=args.text.encode(),
        )

    def key(self, keys: str) -> None:
        args = Key(keys=keys)
        self._run(["xdotool", "key", "--clearmodifiers", args.keys])

    def scroll(self, direction: str, amount: int = 1) -> None:
        args = Scroll(direction=direction, amount=amount)
        button = {"up": "4", "down": "5", "left": "6", "right": "7"}[args.direction]
        self._run(
            ["xdotool", "click", "--repeat", str(args.amount), "--delay", "20", button]
        )

    def launch_app(self, app_id: str) -> str | None:
        LaunchApp(app_id=app_id)
        recipe = catalog.load().get(app_id)
        if recipe is None:
            raise ValueError("app is not in the catalog")
        record = apps.read_state().get(app_id)
        if record is None:
            raise ValueError("app is not installed")
        return desktop.launch(
            recipe,
            apps.binary_path(recipe, record.get("version")),
            desktop.current_env(),
            wait=20,
        )

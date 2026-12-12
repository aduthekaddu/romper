"""Start catalog apps in the running desktop session and find their windows."""

import os
import secrets
import shlex
import subprocess
import time
from collections.abc import Callable, Collection
from pathlib import Path

from romper.catalog import Recipe

USER = "romper"
HOME = Path("/home/romper")
LOGS = HOME / ".cache" / "romper" / "apps"
# Read from the session so a launch from SSH behaves like one from the dock.
SESSION_VARS = (
    "DISPLAY",
    "XAUTHORITY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "CHROME_CONFIG_HOME",
    "XDG_CONFIG_DIRS",
    "XDG_DATA_DIRS",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_TYPE",
    "DESKTOP_SESSION",
    "XDG_MENU_PREFIX",
    "PATH",
    "LANG",
    "SHELL",
    "HOME",
    "USER",
    "LOGNAME",
    "AT_SPI_BUS_ADDRESS",
    "GTK_MODULES",
    "QT_ACCESSIBILITY",
    "ACCESSIBILITY_ENABLED",
    "AGENT_DESKTOP_HOME",
    "ROMPER_DISPLAY_GENERATION",
)

Runner = Callable[..., subprocess.CompletedProcess]


class DesktopError(RuntimeError):
    pass


def session_pid(runner: Runner = subprocess.run) -> int | None:
    result = runner(
        ["pgrep", "-u", USER, "-x", "xfce4-session"], capture_output=True, text=True
    )
    pids = result.stdout.split()
    return int(pids[0]) if result.returncode == 0 and pids else None


def session_env(
    pid: int, proc: Path = Path("/proc"), names: Collection[str] = SESSION_VARS
) -> dict[str, str]:
    """A desktop process's own environment, limited to names."""
    try:
        raw = (proc / str(pid) / "environ").read_bytes()
    except OSError as error:
        raise DesktopError(
            f"cannot read the desktop session's settings: {error}"
        ) from None
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.decode(errors="replace").partition("=")
        if sep and key in names:
            env[key] = value
    if "DISPLAY" not in env or "DBUS_SESSION_BUS_ADDRESS" not in env:
        raise DesktopError("the desktop session has no display or session bus")
    return env


def current_env(
    runner: Runner = subprocess.run, *, display: str = ":77", proc: Path = Path("/proc")
) -> dict[str, str]:
    from romper.display import display_number

    display_number(display)
    result = runner(
        ["pgrep", "-u", USER, "-x", "xfce4-session"], capture_output=True, text=True
    )
    matches = []
    if result.returncode == 0:
        for value in result.stdout.split():
            try:
                env = session_env(int(value), proc)
            except (ValueError, DesktopError):
                continue
            if env.get("DISPLAY") == display:
                matches.append(env)
    if len(matches) != 1:
        raise DesktopError("the selected desktop has no unique running session")
    return matches[0]


def as_desktop_user(argv: list[str], env: dict[str, str]) -> list[str]:
    """argv run as the romper user with env; as is when already that user."""
    assignments = [f"{key}={value}" for key, value in sorted(env.items())]
    if os.geteuid() == 0:
        return ["runuser", "-u", USER, "--", "env", "-i", *assignments, *argv]
    return ["env", "-i", *assignments, *argv]


def launch_argv(recipe: Recipe, binary: Path) -> list[str]:
    """The command that opens the app: a CLI opens in a terminal window
    titled with its name."""
    if recipe.kind == "cli":
        return [
            "xfce4-terminal",
            "--disable-server",
            f"--title={recipe.name}",
            f"--working-directory={HOME}",
            f"--command={recipe.command}",
        ]
    if recipe.source.format == "build":
        return [str(binary)]
    return list(recipe.launch)


def env_for(recipe: Recipe, env: dict[str, str]) -> dict[str, str]:
    return env | dict(recipe.env)


def windows(
    pattern: str, env: dict[str, str], runner: Runner = subprocess.run
) -> list[str]:
    """Visible windows whose title matches pattern, by X window id."""
    argv = as_desktop_user(
        ["xdotool", "search", "--onlyvisible", "--name", pattern], env
    )
    result = runner(argv, capture_output=True, text=True)
    return result.stdout.split() if result.returncode == 0 else []


def window_name(
    window: str, env: dict[str, str], runner: Runner = subprocess.run
) -> str:
    argv = as_desktop_user(["xdotool", "getwindowname", window], env)
    result = runner(argv, capture_output=True, text=True)
    return result.stdout.strip()


def launch(
    recipe: Recipe,
    binary: Path,
    env: dict[str, str],
    *,
    wait: float,
    runner: Runner = subprocess.run,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str | None:
    """Start the app in its own session, detached from this command, and,
    when wait is above zero, return the id of the first new window whose
    title matches. An app that is already running may take the launch over
    and exit; then its existing window counts."""
    before = set(windows(recipe.window, env, runner))
    log = LOGS / f"{recipe.id}.log"
    shell = (
        f"mkdir -p {shlex.quote(str(LOGS))} && "
        f"exec {shlex.join(launch_argv(recipe, binary))} "
        f">>{shlex.quote(str(log))} 2>&1 </dev/null"
    )
    argv = as_desktop_user(["sh", "-c", shell], env_for(recipe, env))
    if os.geteuid() == 0:
        # From SSH the app would join the SSH session; a scope bound to the
        # desktop's unit makes it part of the desktop, stopped with it.
        from romper.display import display_unit

        owner = display_unit(env["DISPLAY"])
        unit = f"romper-app-{recipe.id}-{secrets.token_hex(4)}"
        argv = [
            "systemd-run",
            "--scope",
            "--quiet",
            "--collect",
            f"--unit={unit}",
            f"--property=BindsTo={owner}",
            f"--property=After={owner}",
            "--",
            *argv,
        ]
    process = popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd="/",
    )
    if wait <= 0:
        return None
    deadline = clock() + wait
    while clock() < deadline:
        current = windows(recipe.window, env, runner)
        found = [w for w in current if w not in before]
        if found:
            return found[0]
        if current and process.poll() is not None:
            return current[0]
        sleep(1)
    raise DesktopError(
        f"no window matching {recipe.window!r} appeared within {wait:.0f} seconds. "
        f"Read {log}."
    )

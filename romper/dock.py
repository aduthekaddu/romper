"""Keep a dock launcher for each installed app, offered once.

The dock is panel-2 of romper's Xfce defaults. romper adds a launcher there
when an app is installed and takes it away when the app is removed. It
remembers what it offered in ~/.local/state/romper/dock.json, so a launcher
the owner removes from the dock stays removed. The changes go through xfconf
in the running session; the panel then restarts to show them.
"""

import contextlib
import enum
import fcntl
import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from romper import desktop

PANEL = "/panels/panel-2/plugin-ids"
HOME = Path("/home/romper")
STATE = HOME / ".local" / "state" / "romper" / "dock.json"
LAUNCHERS = HOME / ".config" / "xfce4" / "panel"
APPLICATIONS = Path("/opt/romper/share/applications")

Runner = Callable[..., subprocess.CompletedProcess]


COMMAND_SECONDS = 10.0


class DockError(RuntimeError):
    pass


def run(
    command: list[str], runner: Runner, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    """command's result, run as the desktop user with env when env is given.
    A command still running after COMMAND_SECONDS is killed, and is an error."""
    argv = command if env is None else desktop.as_desktop_user(command, env)
    try:
        return runner(argv, capture_output=True, text=True, timeout=COMMAND_SECONDS)
    except subprocess.TimeoutExpired:
        raise DockError(
            f"{' '.join(command)} did not finish within {COMMAND_SECONDS:g} s"
        ) from None


class Xfconf:
    """The xfce4-panel channel of the running session."""

    def __init__(self, env: dict[str, str], runner: Runner = subprocess.run):
        self.env = env
        self.runner = runner

    def query(self, *args: str, check: bool = True) -> str:
        result = run(
            ["xfconf-query", "-c", "xfce4-panel", *args], self.runner, self.env
        )
        if check and result.returncode:
            raise DockError(
                f"xfconf-query {' '.join(args)} failed: {result.stderr.strip()}"
            )
        return result.stdout if result.returncode == 0 else ""

    def plugin_ids(self) -> list[int] | None:
        """panel-2's plugins in order, or None when the owner removed panel-2."""
        output = self.query("-p", PANEL, check=False)
        if not output:
            return None
        return [int(line) for line in output.splitlines() if line.strip().isdigit()]

    def plugins(self) -> dict[int, str]:
        """Every plugin id in the channel and its type, such as launcher."""
        found = {}
        for line in self.query("-l", "-v").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].startswith("/plugins/plugin-"):
                number = parts[0].removeprefix("/plugins/plugin-")
                if number.isdigit():
                    found[int(number)] = parts[1]
        return found

    def items(self, plugin: int) -> list[str]:
        output = self.query("-p", f"/plugins/plugin-{plugin}/items", check=False)
        return [line for line in output.splitlines()[2:] if line]

    def set_plugin_ids(self, ids: list[int]) -> None:
        values = [arg for plugin in ids for arg in ("-t", "int", "-s", str(plugin))]
        self.query("-p", PANEL, "-n", "-a", *values)

    def add_launcher(self, plugin: int, entry: Path) -> None:
        self.query(
            "-p", f"/plugins/plugin-{plugin}", "-n", "-t", "string", "-s", "launcher"
        )
        self.query(
            "-p",
            f"/plugins/plugin-{plugin}/items",
            "-n",
            "-a",
            "-t",
            "string",
            "-s",
            str(entry),
        )

    def set_items(self, plugin: int, items: list[str]) -> None:
        values = [arg for item in items for arg in ("-t", "string", "-s", item)]
        self.query("-p", f"/plugins/plugin-{plugin}/items", "-n", "-a", *values)

    def remove_plugin(self, plugin: int) -> None:
        self.query("-p", f"/plugins/plugin-{plugin}", "-r", "-R")


def entry_path(app_id: str) -> Path:
    return APPLICATIONS / f"romper-{app_id}.desktop"


def our_items(xfconf: Xfconf, plugin: int, app_id: str, launchers: Path) -> list[str]:
    """The launcher's active items that are romper's entry for app_id: the
    entry itself, or the panel's copy of it in the launcher's folder. Files
    the launcher no longer uses, and items the owner added, do not count; the
    panel also reuses the numbers of plugins the owner removed."""
    marker = f"X-Romper-App={app_id}"
    ours = []
    for item in xfconf.items(plugin):
        if item == str(entry_path(app_id)):
            ours.append(item)
            continue
        if "/" in item or not item.endswith(".desktop"):
            continue
        try:
            text = (launchers / f"launcher-{plugin}" / item).read_text(encoding="utf-8")
        except OSError:
            continue
        if marker in text.splitlines():
            ours.append(item)
    return ours


def read_offered(path: Path) -> dict[str, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    offered = data.get("offered", {}) if isinstance(data, dict) else {}
    return {k: v for k, v in offered.items() if isinstance(v, int)}


def write_offered(path: Path, offered: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps({"offered": offered}, indent=2, sort_keys=True) + "\n")
    temp.replace(path)


def sync(
    installed: list[str],
    xfconf: Xfconf,
    *,
    state: Path = STATE,
    launchers: Path = LAUNCHERS,
) -> bool:
    """Add a launcher for each installed app romper has not offered yet, and
    take away the launchers of removed apps. Returns whether the panel
    changed and needs a restart."""
    ids = xfconf.plugin_ids()
    if ids is None:
        return False
    offered = read_offered(state)
    plugins = xfconf.plugins()
    changed = False
    for app_id in [app for app in offered if app not in installed]:
        plugin = offered.pop(app_id)
        if plugins.get(plugin) != "launcher":
            continue
        ours = our_items(xfconf, plugin, app_id, launchers)
        if not ours:
            continue
        folder = launchers / f"launcher-{plugin}"
        rest = [item for item in xfconf.items(plugin) if item not in ours]
        if rest:
            # The owner added items to this launcher: keep it, without ours.
            xfconf.set_items(plugin, rest)
        else:
            xfconf.remove_plugin(plugin)
            if plugin in ids:
                ids.remove(plugin)
            plugins.pop(plugin, None)
        for item in ours:
            if "/" not in item:
                (folder / item).unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            folder.rmdir()
        changed = True
    for app_id in [app for app in installed if app not in offered]:
        plugin = max([*plugins, *ids, *offered.values(), 0]) + 1
        xfconf.add_launcher(plugin, entry_path(app_id))
        launcher_positions = [
            i for i, p in enumerate(ids) if plugins.get(p) == "launcher"
        ]
        at = launcher_positions[-1] + 1 if launcher_positions else 0
        ids.insert(at, plugin)
        plugins[plugin] = "launcher"
        offered[app_id] = plugin
        changed = True
    if changed:
        xfconf.set_plugin_ids(ids)
    write_offered(state, offered)
    return changed


PANEL_VARS = ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "SESSION_MANAGER")
PANEL_SECONDS = 10.0
SETTLE_SECONDS = 2.0
# In the session's runtime directory. A restart whose panel commands answer
# holds it for at most its two waits of PANEL_SECONDS.
PANEL_LOCK = "dock-panel.lock"
LOCK_SECONDS = 60.0


class Process(enum.Enum):
    RUNNING = "running"
    # It has begun to exit: its environment can no longer be read, but it
    # holds its files, such as its session bus connection, a little longer.
    EXITING = "exiting"
    # Gone from /proc, or a zombie, whose files are closed.
    EXITED = "exited"


PF_EXITING = 0x4  # in the flags field of /proc/PID/stat


def process(pid: int, proc: Path) -> Process:
    try:
        fields = (proc / str(pid) / "stat").read_text().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        return Process.EXITED
    if fields[0] in ("Z", "X"):
        return Process.EXITED
    return Process.EXITING if int(fields[6]) & PF_EXITING else Process.RUNNING


def panels(
    display: str,
    runner: Runner = subprocess.run,
    proc: Path = Path("/proc"),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[int, dict[str, str]]:
    """The desktop user's running xfce4-panel processes on display, by PID,
    each with its PANEL_VARS. A panel that has begun to exit is waited for,
    up to COMMAND_SECONDS. A failed scan, or a panel whose environment
    cannot be read while it runs, is an error, not an empty display."""
    command = ["pgrep", "-u", desktop.USER, "-x", "xfce4-panel"]
    result = run(command, runner)
    if result.returncode not in (0, 1):
        raise DockError(f"{' '.join(command)} failed: {result.stderr.strip()}")
    found = {}
    for pid in map(int, result.stdout.split()):
        env = panel_env(pid, proc, sleep, clock)
        if env is not None and env["DISPLAY"] == display:
            found[pid] = env
    return found


def panel_env(
    pid: int, proc: Path, sleep: Callable[[float], None], clock: Callable[[], float]
) -> dict[str, str] | None:
    """pid's PANEL_VARS, or None once it has exited."""
    deadline = clock() + COMMAND_SECONDS
    while True:
        try:
            return desktop.session_env(pid, proc, PANEL_VARS)
        except desktop.DesktopError as error:
            state = process(pid, proc)
            if state is Process.EXITED:
                return None
            if state is Process.RUNNING or clock() > deadline:
                raise DockError(
                    f"cannot tell the display of panel {pid}: {error}"
                ) from None
        sleep(0.05)


def restart_panel(
    env: dict[str, str],
    runner: Runner = subprocess.run,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    proc: Path = Path("/proc"),
) -> int:
    """Start the display's panel again so it shows the dock, and fail unless
    exactly one panel then runs there and stays up for SETTLE_SECONDS.
    Returns the exit status of xfce4-panel --quit for the log, 0 when no
    panel ran.

    The old panel quits, and the new one starts once it has exited. With
    xfce4-panel --restart the old panel starts the new one before it exits,
    and a new panel that finds the old one still on the session bus quits,
    which leaves the desktop with no panel (#80). One restart runs at a time
    per session, under PANEL_LOCK.

    --quit goes to the panel that owns env's session bus. This assumes that
    bus serves this display's Xfce session alone, as each romper display's
    session.sh starts its own, and --quit runs only when this display has a
    panel."""
    display = env["DISPLAY"]

    def scan() -> dict[int, dict[str, str]]:
        return panels(display, runner, proc, sleep, clock)

    def wait(done: Callable[[], bool], seconds: float = PANEL_SECONDS) -> bool:
        deadline = clock() + seconds
        while not done():
            if clock() > deadline:
                return False
            sleep(0.2)
        return True

    def locked() -> bool:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    with open(Path(env["XDG_RUNTIME_DIR"]) / PANEL_LOCK, "a") as lock:
        if not wait(locked, LOCK_SECONDS):
            raise DockError(
                f"another panel restart on {display} did not finish "
                f"within {LOCK_SECONDS:g} s"
            )
        old = scan()
        quit_status = 0
        if old:
            result = run(["xfce4-panel", "--quit"], runner, env)
            quit_status = result.returncode
            if not wait(lambda: not scan()):
                message = f"the panel on {display} did not quit"
                if result.returncode:
                    message += f": {result.stderr.strip()}"
                raise DockError(message)
        # With the old panel's session manager the new panel joins the Xfce
        # session, which starts it again if it crashes.
        start_env = dict(env)
        for panel in old.values():
            if "SESSION_MANAGER" in panel:
                start_env["SESSION_MANAGER"] = panel["SESSION_MANAGER"]
        # It starts in the session's home, as the session started the old
        # one, and holds none of this command's pipes, so a caller that
        # reads them is not kept waiting.
        popen(
            desktop.as_desktop_user(["xfce4-panel"], start_env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd=env["HOME"],
        )
        # A panel that loses the session bus to another quits soon after it
        # starts, so one panel counts only once it has run SETTLE_SECONDS.
        seen: tuple[list[int], float] = ([], clock())

        def settled() -> bool:
            nonlocal seen
            pids = list(scan())
            if pids != seen[0]:
                seen = (pids, clock())
            return len(pids) == 1 and clock() - seen[1] >= SETTLE_SECONDS

        if not wait(settled):
            count = len(scan())
            raise DockError(
                f"{count} panels run on {display} after the restart, not one "
                f"that stays up for {SETTLE_SECONDS:g} s"
            )
    return quit_status

"""Keep a dock launcher for each installed app, offered once.

The dock is panel-2 of romper's Xfce defaults. romper adds a launcher there
when an app is installed and takes it away when the app is removed. It
remembers what it offered in ~/.local/state/romper/dock.json, so a launcher
the owner removes from the dock stays removed. The changes go through xfconf
in the running session; the panel then restarts to show them.
"""

import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from romper import desktop

PANEL = "/panels/panel-2/plugin-ids"
HOME = Path("/home/romper")
STATE = HOME / ".local" / "state" / "romper" / "dock.json"
LAUNCHERS = HOME / ".config" / "xfce4" / "panel"
APPLICATIONS = Path("/opt/romper/share/applications")

Runner = Callable[..., subprocess.CompletedProcess]


class DockError(RuntimeError):
    pass


class Xfconf:
    """The xfce4-panel channel of the running session."""

    def __init__(self, env: dict[str, str], runner: Runner = subprocess.run):
        self.env = env
        self.runner = runner

    def query(self, *args: str, check: bool = True) -> str:
        argv = desktop.as_desktop_user(
            ["xfconf-query", "-c", "xfce4-panel", *args], self.env
        )
        result = self.runner(argv, capture_output=True, text=True)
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

    def remove_plugin(self, plugin: int) -> None:
        self.query("-p", f"/plugins/plugin-{plugin}", "-r", "-R")


def entry_path(app_id: str) -> Path:
    return APPLICATIONS / f"romper-{app_id}.desktop"


def is_ours(xfconf: Xfconf, plugin: int, app_id: str, launchers: Path) -> bool:
    """A launcher counts as romper's for app_id only when it still points at
    romper's entry, or holds the panel's copy of it. The panel reuses the
    numbers of plugins the owner removed."""
    if str(entry_path(app_id)) in xfconf.items(plugin):
        return True
    marker = f"X-Romper-App={app_id}"
    for path in (launchers / f"launcher-{plugin}").glob("*.desktop"):
        try:
            if marker in path.read_text(encoding="utf-8").splitlines():
                return True
        except OSError:
            continue
    return False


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
        if plugins.get(plugin) == "launcher" and is_ours(
            xfconf, plugin, app_id, launchers
        ):
            xfconf.remove_plugin(plugin)
            shutil.rmtree(launchers / f"launcher-{plugin}", ignore_errors=True)
            if plugin in ids:
                ids.remove(plugin)
            plugins.pop(plugin, None)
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


def restart_panel(env: dict[str, str], runner: Runner = subprocess.run) -> None:
    runner(
        desktop.as_desktop_user(["xfce4-panel", "--restart"], env),
        capture_output=True,
    )

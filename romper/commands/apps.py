"""romper apps: [host] install, update, list, launch and remove catalog apps."""

import argparse
import json
import os
import pwd
import subprocess
import sys

from romper import apps, catalog, desktop, dock
from romper.provision import services


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "apps",
        help="[host] Install, update, list, launch and remove the catalog's apps.",
        description="Manage the pinned apps of romper's catalog on the host.",
    )
    actions = parser.add_subparsers(title="actions", metavar="ACTION", required=True)

    show = actions.add_parser(
        "list", help="[host] Show each app's version, sign-in state and sandbox."
    )
    show.add_argument("--json", action="store_true", help="print JSON")
    show.add_argument(
        "--verify",
        action="store_true",
        help="hash every installed binary again instead of trusting unchanged files",
    )
    show.set_defaults(run=run_list)

    for name, text in (
        ("install", "[host] Install apps that are not installed yet."),
        ("update", "[host] Move apps to the version their recipe pins."),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("ids", nargs="*", metavar="ID")
        action.add_argument(
            "--all", action="store_true", help="every app in the catalog"
        )
        action.set_defaults(run=run_install, update=name == "update")

    remove = actions.add_parser(
        "remove", help="[host] Remove apps and what their install added."
    )
    remove.add_argument("ids", nargs="+", metavar="ID")
    remove.set_defaults(run=run_remove)

    launch = actions.add_parser(
        "launch", help="[host] Open an app on the desktop and wait for its window."
    )
    launch.add_argument("id", metavar="ID")
    launch.add_argument(
        "--wait", type=float, default=90, help="seconds to wait for the window"
    )
    launch.add_argument(
        "--no-wait", action="store_true", help="return as soon as the app starts"
    )
    launch.set_defaults(run=run_launch)

    sync = actions.add_parser(
        "dock", help="[host] Add dock launchers for installed apps (runs at login)."
    )
    sync.set_defaults(run=run_dock)

    expected = actions.add_parser(
        "expected",
        help="[host] Print the host-diff allow lines for the installed apps.",
    )
    expected.set_defaults(run=run_expected)


def _fail(error: Exception) -> int:
    print(f"romper: {error}", file=sys.stderr)
    return 1


def _desktop_user() -> bool:
    return pwd.getpwuid(os.geteuid()).pw_name == desktop.USER


def _need_root_or_desktop_user() -> None:
    """Reading the romper user's files needs that user or root."""
    if os.geteuid() != 0 and not _desktop_user():
        services.become_root()


def run_list(args: argparse.Namespace) -> int:
    _need_root_or_desktop_user()
    try:
        recipes = catalog.load()
        state = apps.read_state()
        system = apps.System()
        rows = [
            apps.check(recipe, state.get(app_id), verify=args.verify, system=system)
            for app_id, recipe in recipes.items()
        ]
    except (catalog.CatalogError, apps.AppError, OSError) as error:
        return _fail(error)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    header = ("APP", "KIND", "VERSION", "STATUS", "SIGN-IN", "SANDBOX")
    table = [header] + [
        (
            row["id"],
            row["kind"],
            row["installed"] or row["pinned"],
            row["status"],
            row["signin"] or "-",
            row["sandbox"] or "-",
        )
        for row in rows
    ]
    widths = [max(len(line[i]) for line in table) for i in range(len(header) - 1)]
    for line in table:
        cells = [cell.ljust(width) for cell, width in zip(line, widths, strict=False)]
        print("  ".join([*cells, line[-1]]).rstrip())
    return 0


def _sync_dock() -> None:
    """Update the dock now when the desktop runs; otherwise romper apps dock
    runs when the session next starts."""
    try:
        env = desktop.current_env()
    except desktop.DesktopError:
        print("The dock updates when the desktop next starts.")
        return
    argv = desktop.as_desktop_user([apps.ROMPER, "apps", "dock"], env)
    result = subprocess.run(argv, check=False, capture_output=True, text=True)
    if result.returncode:
        print(
            f"romper: the dock was not updated: {result.stderr.strip()}",
            file=sys.stderr,
        )


def run_install(args: argparse.Namespace) -> int:
    services.become_root()
    try:
        installer = apps.Installer()
        ids = list(installer.recipes) if args.all else args.ids
        if not ids:
            return _fail(ValueError("name the apps to install, or pass --all"))
        with apps.host_lock():
            changed = installer.install(ids, update=args.update)
    except (catalog.CatalogError, apps.AppError, OSError) as error:
        return _fail(error)
    print(
        f"{'Updated' if args.update else 'Installed'}: {', '.join(changed) or 'nothing'}"
    )
    if changed:
        _sync_dock()
    return 0


def run_remove(args: argparse.Namespace) -> int:
    services.become_root()
    try:
        installer = apps.Installer()
        with apps.host_lock():
            for app_id in args.ids:
                installer.remove(app_id)
    except (catalog.CatalogError, apps.AppError, OSError) as error:
        return _fail(error)
    print(f"Removed: {', '.join(args.ids)}")
    _sync_dock()
    return 0


def run_launch(args: argparse.Namespace) -> int:
    _need_root_or_desktop_user()
    try:
        recipes = catalog.load()
        recipe = recipes.get(args.id)
        if recipe is None:
            raise apps.AppError(f"{args.id} is not in the catalog")
        record = apps.read_state().get(args.id)
        if record is None:
            raise apps.AppError(
                f"{recipe.name} is not installed. Run: romper apps install {args.id}"
            )
        env = desktop.current_env()
        window = desktop.launch(
            recipe,
            apps.binary_path(recipe, record.get("version")),
            env,
            wait=0 if args.no_wait else args.wait,
        )
    except (
        catalog.CatalogError,
        apps.AppError,
        desktop.DesktopError,
        OSError,
    ) as error:
        return _fail(error)
    if window is None:
        print(f"Started {recipe.name}")
    else:
        print(f"{recipe.name}: window {window} {desktop.window_name(window, env)!r}")
    return 0


def run_dock(args: argparse.Namespace) -> int:
    if not _desktop_user():
        return _fail(
            PermissionError(f"run romper apps dock as the {desktop.USER} user")
        )
    try:
        recipes = catalog.load()
        state = apps.read_state()
        installed = [app_id for app_id in recipes if app_id in state]
        env = desktop.current_env()
        xfconf = dock.Xfconf(env)
        if dock.sync(installed, xfconf):
            quit_status = dock.restart_panel(env)
            note = f"; xfce4-panel --quit exited {quit_status}" if quit_status else ""
            print(f"Dock updated{note}")
    except (
        catalog.CatalogError,
        apps.AppError,
        desktop.DesktopError,
        dock.DockError,
    ) as error:
        return _fail(error)
    return 0


def run_expected(args: argparse.Namespace) -> int:
    try:
        lines = apps.expected_lines(catalog.load(), apps.read_state())
    except (catalog.CatalogError, apps.AppError) as error:
        return _fail(error)
    for line in lines:
        print(line)
    return 0

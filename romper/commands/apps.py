"""romper apps: [host] install, update, list and remove catalog apps."""

import argparse
import json
import os
import pwd
import sys

from romper import apps, catalog
from romper.provision import services


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "apps",
        help="[host] Install, update, list and remove the catalog's apps.",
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

    expected = actions.add_parser(
        "expected",
        help="[host] Print the host-diff allow lines for the installed apps.",
    )
    expected.set_defaults(run=run_expected)


def _fail(error: Exception) -> int:
    print(f"romper: {error}", file=sys.stderr)
    return 1


def _desktop_user() -> bool:
    return pwd.getpwuid(os.geteuid()).pw_name == apps.USER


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


def run_install(args: argparse.Namespace) -> int:
    services.become_root()
    try:
        installer = apps.Installer()
        ids = list(installer.recipes) if args.all else args.ids
        if not ids:
            return _fail(ValueError("name the apps to install, or pass --all"))
        changed = installer.install(ids, update=args.update)
    except (catalog.CatalogError, apps.AppError, OSError) as error:
        return _fail(error)
    print(
        f"{'Updated' if args.update else 'Installed'}: {', '.join(changed) or 'nothing'}"
    )
    return 0


def run_remove(args: argparse.Namespace) -> int:
    services.become_root()
    try:
        installer = apps.Installer()
        for app_id in args.ids:
            installer.remove(app_id)
    except (catalog.CatalogError, apps.AppError, OSError) as error:
        return _fail(error)
    print(f"Removed: {', '.join(args.ids)}")
    return 0


def run_expected(args: argparse.Namespace) -> int:
    try:
        lines = apps.expected_lines(catalog.load(), apps.read_state())
    except (catalog.CatalogError, apps.AppError) as error:
        return _fail(error)
    for line in lines:
        print(line)
    return 0

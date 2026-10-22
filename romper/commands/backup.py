"""[host] Manage encrypted backups and restore into a separate folder."""

import argparse
import json
import re
import sys
from dataclasses import replace
from pathlib import Path

from romper import backup, config
from romper.provision import host, services


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "backup", help="[host] Back up, inspect and restore the romper home."
    )
    actions = parser.add_subparsers(dest="action", metavar="ACTION", required=True)
    descriptions = {
        "now": "Create an encrypted snapshot unless paused.",
        "list": "List romper snapshots.",
        "sources": "Discover source machines, including legacy snapshots, without changing snapshots.",
        "status": "Show backup and monthly check state.",
        "restore": "Restore SNAPSHOT PATH into a unique ~/restored/ folder.",
        "prune": "Apply retention and prune unused repository data.",
        "pause": "Pause both host schedules and backup mutations.",
        "resume": "Resume both host schedules.",
        "restore-check": "Restore a sample and compare its checksum.",
        "configure": "Prepare credentials and the repository during setup.",
        "save-key": "Interactively save the generated key once.",
        "schedule": "Reconcile owned timers with the saved pause state.",
        "calendar": "Print the configured systemd calendar for the installer.",
        "unit-paths": "Print the local repository write grant for owned backup units.",
    }
    for name, description in descriptions.items():
        action = actions.add_parser(
            name, help="[host] " + description, description="[host] " + description
        )
        action.add_argument("--config", type=Path, default=host.SETTINGS)
        action.add_argument("--json", action="store_true", help="print JSON")
        action.add_argument(
            "--local-root",
            type=Path,
            help="isolated development tree with home/, state/ and secrets/; local repository only, no sudo or timers",
        )
        if name == "restore":
            action.add_argument("snapshot", metavar="SNAPSHOT")
            action.add_argument("path", metavar="PATH")
        if name in {"list", "restore"}:
            action.add_argument(
                "--source-machine",
                metavar="MACHINE",
                help="read snapshots from an explicit source shown by backup sources; never used for retention",
            )
        if name == "prune":
            action.add_argument(
                "--repo",
                help="explicit throwaway or alternate repository to prune with this policy and key",
            )
        action.set_defaults(run=run)


def run(args: argparse.Namespace) -> int:
    try:
        if args.local_root is None:
            services.become_root()
        settings = config.load_backup(args.config)
        if settings is None:
            if args.action == "configure":
                print("Backup is not configured; schedules were not enabled.")
                return 0
            raise backup.BackupError(
                "backup is not configured; add [backup] to the host configuration"
            )
        source_machine = getattr(args, "source_machine", None)
        if source_machine is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", source_machine
        ):
            raise backup.BackupError(
                "source machine must be a nonempty label from backup sources"
            )
        if args.action == "calendar":
            print(settings.schedule)
            return 0
        if args.action == "unit-paths":
            print("[Service]")
            if settings.repository.startswith("/"):
                value = (
                    settings.repository.replace("\\", "\\\\")
                    .replace('"', '\\"')
                    .replace("%", "%%")
                )
                print(f'ReadWritePaths="{value}"')
            return 0
        paths = (
            backup.Paths.isolated(args.local_root)
            if args.local_root
            else backup.Paths()
        )
        repository = getattr(args, "repo", None)
        if repository is not None:
            alternate = config.backup_section({"backup": {"repository": repository}})
            settings = replace(settings, repository=alternate.repository)
        operation = backup.Backup(settings, paths)
        with operation.lock():
            if args.action == "restore":
                result = operation.restore(
                    args.snapshot, args.path, source_machine=source_machine
                )
            elif args.action in {"pause", "resume"}:
                result = operation.pause(args.action == "pause")
            elif args.action == "list":
                result = operation.snapshots(source_machine=source_machine)
            elif args.action == "schedule":
                if paths.local:
                    raise backup.BackupError("local mode has no systemd schedules")
                operation.schedules()
                result = {"paused": operation.paused}
            else:
                result = getattr(operation, args.action.replace("-", "_"))()
        print(
            json.dumps(result, indent=2)
            if args.json or isinstance(result, (dict, list))
            else result
        )
        return 0
    except (
        backup.BackupError,
        config.ConfigError,
        host.HostError,
        services.ServiceError,
        OSError,
        ValueError,
    ):
        error = sys.exception()
        message = (
            str(error)
            if isinstance(
                error, (backup.BackupError, config.ConfigError, services.ServiceError)
            )
            else "backup operation failed; check file permissions and configuration"
        )
        print(f"romper: {message}", file=sys.stderr)
        return 1

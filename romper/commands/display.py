import json
import subprocess
import sys
from dataclasses import asdict

from romper import desktop
from romper.display import DESKTOP_KIND, DisplayManager
from romper.provision import services


def register(subparsers):
    parser = subparsers.add_parser(
        "display", help="[host] Manage isolated desktop displays."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("start", "stop", "list", "status"):
        command = actions.add_parser(
            action, help=f"[host] {action.capitalize()} desktop displays."
        )
        if action == "start":
            command.add_argument("display", nargs="?")
            command.add_argument("--stream-port", type=int)
        elif action == "stop":
            command.add_argument("display")
        elif action == "status":
            command.add_argument("display", nargs="?", default=":77")
        command.add_argument("--json", action="store_true")
        command.set_defaults(run=run)


def run(args):
    try:
        services.become_root()
        manager = DisplayManager()
        if args.action == "start":
            result = asdict(manager.start(args.display, stream_port=args.stream_port))
        elif args.action == "stop":
            # The desktop surface stops desktop displays alone: a run's
            # display belongs to its run.
            manager.stop(args.display, kind=DESKTOP_KIND)
            result = {"stopped": args.display}
        elif args.action == "status":
            result = asdict(manager.status(args.display))
        else:
            result = [asdict(item) for item in manager.list()]
        print(json.dumps(result))
        return 0
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        desktop.DesktopError,
        services.ServiceError,
    ):
        print(
            "romper: display operation failed; check the display and its service in a private terminal",
            file=sys.stderr,
        )
        return 1

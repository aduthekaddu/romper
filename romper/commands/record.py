import json
import os
import subprocess
import sys
from dataclasses import asdict

from romper import desktop
from romper.provision import services
from romper.record import Recorder


def register(subparsers):
    parser = subparsers.add_parser("record", help="[host] Record desktop sessions.")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("start", "stop", "list"):
        command = actions.add_parser(
            action, help=f"[host] {action.capitalize()} desktop recordings."
        )
        if action == "start":
            command.add_argument("--display", default=":77")
            command.add_argument("--duration", type=int)
        if action == "stop":
            command.add_argument("recording_id")
        command.add_argument("--json", action="store_true")
        command.set_defaults(run=run)


def run(args):
    try:
        services.become_root()
        if services.ENV.exists():
            os.environ.update(
                {
                    key: value
                    for key, value in services.read_env().items()
                    if key.startswith("ROMPER_RECORD_")
                }
            )
        recorder = Recorder.configured()
        if args.action == "start":
            result = asdict(recorder.start(args.display, duration=args.duration))
        elif args.action == "stop":
            result = asdict(recorder.stop(args.recording_id))
        else:
            result = [asdict(item) for item in recorder.list()]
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
            "romper: recording operation failed; check the recording and its service in a private terminal",
            file=sys.stderr,
        )
        return 1

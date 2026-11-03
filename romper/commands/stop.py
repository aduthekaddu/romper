"""romper stop: [host] stop streaming; the desktop session keeps running."""

import sys

from romper import apps
from romper.commands import fast_lane
from romper.provision import host, services


def register(subparsers) -> None:
    help_text = "[host] Stop both streams and keep them off across reboots. The desktop session keeps running."
    parser = subparsers.add_parser("stop", help=help_text, description=help_text)
    parser.set_defaults(run=run)


def run(args) -> int:
    try:
        services.become_root()
        with apps.host_lock():
            try:
                fast_lane.stop()
            finally:
                services.Services({}).stop()
    except (
        apps.AppError,
        OSError,
        ValueError,
        host.HostError,
        services.ServiceError,
    ) as error:
        print(f"romper: {error}", file=sys.stderr)
        return 1
    print("Streaming stopped. The desktop session is still running.")
    return 0

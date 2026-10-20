"""romper stop: [host] stop streaming; the desktop session keeps running."""

import os
import sys

from romper.provision import services


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "stop",
        help="[host] Stop streaming and keep it off across reboots. "
        "The desktop session keeps running.",
    )
    parser.set_defaults(run=run)


def run(args) -> int:
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", "--", sys.argv[0], *sys.argv[1:]])
    try:
        services.Services({}).stop()
    except services.ServiceError as error:
        print(f"romper: {error}", file=sys.stderr)
        return 1
    print("Streaming stopped. The desktop session is still running.")
    return 0

"""romper start: [host] start streaming the desktop."""

import sys

from romper.provision import services


def register(subparsers) -> None:
    help_text = "[host] Start the main stream and keep it on across reboots."
    parser = subparsers.add_parser("start", help=help_text, description=help_text)
    parser.set_defaults(run=run)


def run(args) -> int:
    try:
        services.become_root()
        started = services.Services(services.read_env()).start()
    except (OSError, services.ServiceError) as error:
        print(f"romper: {error}", file=sys.stderr)
        return 1
    print("Running: " + ", ".join(started))
    if services.TUNNEL not in started:
        print("No Cloudflare tunnel yet; run ./setup HOST from your Mac to add it.")
    return 0

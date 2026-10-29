import getpass
import sys
import warnings
from pathlib import Path

from romper.commands.usage import print_summary
from romper.sync import SyncError, sync_url, synchronize
from romper.usage.parsers import collect


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "sync", help="[mac] Sync local usage over Tailscale."
    )
    parser.add_argument("endpoint", metavar="HTTPS_ENDPOINT")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.set_defaults(run=run)


def run(args) -> int:
    try:
        sync_url(args.endpoint)
        if not sys.stdin.isatty():
            raise SyncError("sync needs a private terminal")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            bearer = getpass.getpass("Usage-sync token: ")
        batch = collect(args.home)
        report = synchronize(args.endpoint, bearer, batch)
        print_summary(report)
        return 0
    except (OSError, ValueError, KeyError, EOFError, getpass.GetPassWarning):
        print(
            "romper: sync failed; check the Tailscale endpoint and usage-sync token in a private terminal",
            file=sys.stderr,
        )
        return 1

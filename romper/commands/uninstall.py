"""romper uninstall: [mac] remove romper from a host."""

import argparse
import sys
from pathlib import Path

from romper.provision import ssh


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "uninstall",
        help="[mac] Remove romper's units, firewall table, files and root access "
        "from HOST.",
        description="Remove romper's units, nftables table, /opt/romper, and the "
        "sudoers and polkit files from HOST. The romper, romper-tunnel and "
        "romper-run accounts, the romper home, the packages romper installed and "
        "Tailscale stay as they are.",
    )
    parser.add_argument("host", metavar="HOST", help="SSH destination, as user@host")
    parser.add_argument(
        "--cloudflare",
        action="store_true",
        help="also delete the Access app, tunnel and DNS record romper created "
        "(never ones it reused), then remove romper's files in /etc/romper "
        "and its folders if empty. Other files stay. The Zero Trust team and the "
        "one-time PIN login stay.",
    )
    parser.set_defaults(run=run)


def run(args: argparse.Namespace) -> int:
    repo = Path(__file__).resolve().parents[2]
    try:
        remote = ssh.Remote(args.host)
        return ssh.uninstall(
            remote, repo, cloudflare=args.cloudflare, tty=sys.stdin.isatty()
        )
    except ssh.RemoteError as error:
        print(f"romper: {error}", file=sys.stderr)
        return 1

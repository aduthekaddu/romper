"""romper node: the steps ./setup runs, on the Mac and then on the host."""

import argparse
import json
import shlex
import sys
from pathlib import Path

from romper import config
from romper.provision import cloudflare, host, ssh, tailscale


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "node",
        help="Install romper on a host (./setup runs these steps).",
        description="Install romper on a host. ./setup HOST runs these steps for you.",
    )
    actions = parser.add_subparsers(title="actions", metavar="ACTION", required=True)

    install = actions.add_parser(
        "install", help="[mac] Copy romper to HOST over SSH and run its installer."
    )
    install.add_argument("host", metavar="HOST", help="SSH destination, as user@host")
    install.add_argument("--config", type=Path, default=Path("romper.toml"))
    install.set_defaults(run=run_install)

    env = actions.add_parser(
        "env", help="[host] Print the host's settings as shell variables."
    )
    env.add_argument("--config", type=Path, default=host.SETTINGS)
    env.set_defaults(run=run_env)

    access = actions.add_parser(
        "cloudflare",
        help="[host] Create or check the Access app, tunnel and DNS record.",
    )
    access.add_argument("--config", type=Path, default=host.SETTINGS)
    mode = access.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="read the Access app and tunnel ingress back as JSON; change nothing",
    )
    mode.add_argument(
        "--delete",
        action="store_true",
        help="delete the Cloudflare resources romper created instead",
    )
    access.set_defaults(run=run_cloudflare)

    tail = actions.add_parser(
        "tailscale", help="[host] Reuse Tailscale, or install it and join the tailnet."
    )
    tail.add_argument("--version", required=True, help="Tailscale version to install")
    tail.add_argument("--keyring-sha256", required=True)
    tail.set_defaults(run=run_tailscale)


def _fail(error: Exception) -> int:
    print(f"romper: {error}", file=sys.stderr)
    return 1


def run_install(args: argparse.Namespace) -> int:
    repo = Path(__file__).resolve().parents[2]
    try:
        remote = ssh.Remote(args.host)
        return ssh.install(remote, repo, args.config, tty=sys.stdin.isatty())
    except (ssh.RemoteError, config.ConfigError) as error:
        return _fail(error)


def run_env(args: argparse.Namespace) -> int:
    try:
        settings = config.load(args.config)
    except config.ConfigError as error:
        return _fail(error)
    for key, value in settings.env().items():
        print(f"{key}={shlex.quote(value)}")
    return 0


def run_cloudflare(args: argparse.Namespace) -> int:
    try:
        if args.delete:
            # Deleting needs only the saved record and the token, not settings.
            state = host.read_json(cloudflare.STATE)
            token = host.secret(cloudflare.API_TOKEN, "Cloudflare API token")
            deleted = cloudflare.delete_created(cloudflare.Api(token), state)
            print("Deleted from Cloudflare: " + (", ".join(deleted) or "nothing"))
            print(
                "Kept the Zero Trust team and the one-time PIN login, which "
                "other Access apps on the account may use."
            )
            return 0
        settings = config.load(args.config)
        if args.check:
            token = host.secret(cloudflare.API_TOKEN, "Cloudflare API token")
            api = cloudflare.Api(token)
            facts = cloudflare.Provisioner(api, settings).check()
            print(json.dumps(facts, indent=2))
            return 0
        token = host.secret(
            cloudflare.API_TOKEN,
            f"Cloudflare API token with {cloudflare.TOKEN_PERMISSIONS}",
        )
        state = cloudflare.Provisioner(cloudflare.Api(token), settings).run()
    except (config.ConfigError, host.HostError, cloudflare.CloudflareError) as error:
        return _fail(error)
    print(f"Cloudflare Access protects https://{settings.hostname}")
    print(f"Tunnel {state['tunnel_name']} requires the Access app's token.")
    return 0


def run_tailscale(args: argparse.Namespace) -> int:
    pins = tailscale.Pins(args.version, args.keyring_sha256)

    def ask_key() -> str:
        return host.secret("tailscale-auth-key", "Tailscale auth key")

    try:
        state = tailscale.ensure(pins, ask_key)
    except (host.HostError, tailscale.TailscaleError) as error:
        return _fail(error)
    how = "installed" if state["installed_by_romper"] else "reused as it is"
    print(f"Tailscale {how}: {state['tailnet_host'] or 'no tailnet name yet'}")
    return 0

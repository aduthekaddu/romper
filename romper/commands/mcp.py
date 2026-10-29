"""[host] Control the computer-use MCP service and its named clients."""

import json
import subprocess
import sys
from pathlib import Path

from romper import config
from romper.mcp.serve import McpServe
from romper.mcp.tokens import SCOPES, Tokens
from romper.provision import host, services


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "mcp", help="[host] Run and publish the computer-use MCP service."
    )
    actions = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
    for action, help_text in {
        "serve": "Run the authenticated desktop MCP server.",
        "publish": "Publish only romper's private Tailscale HTTPS entry.",
        "unpublish": "Remove only romper's recorded Tailscale entry.",
        "status": "Show the endpoint and named clients.",
    }.items():
        command = actions.add_parser(
            action, help="[host] " + help_text, description="[host] " + help_text
        )
        command.add_argument("--config", type=Path, default=host.SETTINGS)
        if action != "serve":
            command.add_argument("--json", action="store_true", help="print JSON")
        command.set_defaults(run=run_mcp)
    token = subparsers.add_parser("token", help="[host] Add or revoke a named client.")
    clients = token.add_subparsers(dest="action", required=True, metavar="ACTION")
    add = clients.add_parser(
        "add", help="[host] Show one new bearer in a private terminal."
    )
    add.add_argument("name", metavar="NAME")
    add.add_argument("--scope", choices=SCOPES, default="mcp")
    add.set_defaults(run=run_token)
    revoke = clients.add_parser(
        "revoke", help="[host] Revoke access on the next HTTP request."
    )
    revoke.add_argument("name", nargs="?", metavar="NAME")
    revoke.add_argument("--all", action="store_true", help="revoke every MCP client")
    revoke.set_defaults(run=run_token)


def run_token(args) -> int:
    try:
        if args.action == "add" and not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ValueError(
                "add tokens in a private terminal; redirected output is refused"
            )
        if args.action == "revoke" and (bool(args.name) == args.all):
            raise ValueError("name one client or pass --all")
        services.become_root()
        tokens = Tokens()
        if args.action == "add":
            bearer = tokens.add(args.name, scope=args.scope)
            print(bearer)
        elif args.all:
            print(f"Revoked {tokens.revoke_all()} clients.")
        else:
            print("Revoked." if tokens.revoke(args.name) else "Already revoked.")
        return 0
    except (OSError, ValueError, services.ServiceError):
        print(
            "romper: token operation failed; use a private terminal and check the client name and permissions",
            file=sys.stderr,
        )
        if args.action == "add" and not sys.stdout.isatty():
            print("romper: token add needs a private terminal", file=sys.stderr)
        return 1


def run_mcp(args) -> int:
    try:
        services.become_root()
        publish = McpServe()
        if args.action == "unpublish":
            publish.remove()
            print(
                json.dumps({"published": False})
                if args.json
                else "Removed romper's MCP serve entry."
            )
        elif args.action == "status":
            settings = config.load(args.config)
            print(
                json.dumps(
                    publish.status()
                    | {
                        "clients": Tokens().names(),
                        "mcp_port": settings.mcp_port,
                        "mcp_https_port": settings.mcp_https_port,
                    }
                )
            )
        else:
            settings = config.load(args.config)
            if args.action == "publish":
                endpoint = publish.ensure(settings.mcp_https_port)
                print(
                    json.dumps({"published": True, "endpoint": endpoint})
                    if args.json
                    else endpoint
                )
            else:
                from romper.mcp.server import serve

                serve(settings, publish.hostname())
        return 0
    except (
        OSError,
        ValueError,
        host.HostError,
        services.ServiceError,
        subprocess.SubprocessError,
    ):
        print(
            "romper: MCP operation failed; check HTTPS readiness, host configuration and the service journal in a private terminal",
            file=sys.stderr,
        )
        return 1

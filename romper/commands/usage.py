import argparse
import json
import os
import sqlite3
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from romper.provision import host, services
from romper.usage.model import AGENTS
from romper.usage.store import DATABASE, Ledger


def _monthly(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("enter a nonnegative monthly price") from None
    if not amount.is_finite() or not 0 <= amount <= 1_000_000:
        raise argparse.ArgumentTypeError("enter a monthly price from 0 to 1000000")
    return amount


def register(subparsers) -> None:
    parser = subparsers.add_parser("usage", help="[host] Refresh and read usage.")
    actions = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
    refresh = actions.add_parser("refresh", help="[host] Read local agent records.")
    refresh.add_argument("--home", type=Path, default=Path("/home/romper"))
    show = actions.add_parser("show", help="[host] Show combined usage.")
    show.add_argument("--period", choices=("hour", "day", "month"), default="day")
    for name in ("start", "end", "machine", "model"):
        show.add_argument("--" + name)
    show.add_argument("--agent", choices=AGENTS)
    show.add_argument("--json", action="store_true")
    serve = actions.add_parser("serve", help="[host] Serve the read-only usage page.")
    serve.add_argument("--port", type=int)
    plan = actions.add_parser("plan", help="[host] Set an agent's monthly plan price.")
    plan.add_argument("agent", choices=AGENTS)
    plan.add_argument("monthly_usd", type=_monthly)
    for command in (refresh, show, serve, plan):
        command.add_argument("--database", type=Path, default=DATABASE)
        command.set_defaults(run=run)
    statusline = actions.add_parser(
        "statusline", help="[host] Capture Claude's quota from status-line stdin."
    )
    statusline.add_argument("--home", type=Path, default=Path.home())
    statusline.set_defaults(run=run)


def print_summary(report: dict) -> None:
    totals = report["totals"]
    counts = [totals[key] for key in ("input", "output", "cache_read", "cache_write")]
    if any(type(value) is not int or value < 0 for value in counts):
        raise ValueError("invalid usage summary")
    print(
        f"Input {counts[0]:,} | Output {counts[1]:,} | "
        f"Cache read {counts[2]:,} | Cache write {counts[3]:,}"
    )
    cost = totals["cost_usd"]
    priced = Decimal(totals["priced_usd"])
    if not priced.is_finite() or priced < 0:
        raise ValueError("invalid usage cost")
    if cost is None:
        print(f"API equivalent unknown. Priced subtotal ${priced:.4f}.")
    else:
        amount = Decimal(cost)
        if not amount.is_finite() or amount < 0:
            raise ValueError("invalid usage cost")
        print(f"API equivalent ${amount:.4f}.")


def _writer(path: Path) -> Ledger:
    if path.resolve() == DATABASE.resolve():
        services.become_root()
        if not (host.owned(DATABASE.parent) and host.owned(DATABASE)):
            raise ValueError("usage ledger has not been installed")
    return Ledger(path)


def run(args) -> int:
    try:
        if args.action == "refresh":
            result = _writer(args.database).refresh(args.home)
            print(
                f"Usage refreshed. Added {result['inserted']}, "
                f"updated {result['updated']}, unchanged {result['unchanged']}."
            )
        elif args.action == "plan":
            _writer(args.database).set_plan(args.agent, args.monthly_usd)
            print("Monthly plan price saved.")
        elif args.action == "statusline":
            from romper.sync import MAX_BYTES
            from romper.usage.quota import capture_claude

            payload = sys.stdin.buffer.read(MAX_BYTES + 1)
            if len(payload) > MAX_BYTES:
                raise ValueError("status-line input exceeds limit")
            capture_claude(payload, args.home)
        elif args.action == "show":
            if args.database.resolve() == DATABASE.resolve() and not os.access(
                args.database, os.R_OK
            ):
                services.become_root()
            result = Ledger(args.database, read_only=True).report(
                **{
                    key: getattr(args, key)
                    for key in ("period", "start", "end", "machine", "agent", "model")
                }
            )
            if args.json:
                print(json.dumps(result))
            else:
                print_summary(result)
        else:
            import uvicorn

            from romper.web.server import create_app

            port = (
                args.port
                if args.port is not None
                else int(os.environ.get("ROMPER_WEB_PORT", "8783"))
            )
            if not 1024 <= port <= 65535:
                raise ValueError("invalid web port")
            uvicorn.run(
                create_app(args.database),
                host="127.0.0.1",
                port=port,
                log_level="warning",
                access_log=False,
                server_header=False,
            )
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        InvalidOperation,
        sqlite3.Error,
        services.ServiceError,
    ):
        print(
            "romper: usage operation failed; check the ledger and arguments",
            file=sys.stderr,
        )
        return 1

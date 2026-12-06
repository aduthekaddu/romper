"""[host] Manage explicit local-root fixture coding runs."""

import argparse
import json
import os
import sys
from pathlib import Path

from romper.runs import (
    RunError,
    load_local_config,
    open_local_root,
    valid_repo_slug,
)
from romper.runs.audit import RunsAudit, digest_text


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "run", help="[host] Manage local fixture coding runs."
    )
    actions = parser.add_subparsers(dest="action", metavar="ACTION", required=True)
    create = actions.add_parser(
        "create",
        help="[host] Create a local fixture run.",
        description="[host] Create a local fixture run.",
    )
    create.add_argument(
        "--repo", required=True, metavar="SLUG", help="approved repository slug"
    )
    create.add_argument(
        "--agent",
        required=True,
        choices=("codex",),
        help="worker adapter",
    )
    create.add_argument("--prompt", required=True, help="prompt text")
    create.add_argument(
        "--wait",
        action="store_true",
        required=True,
        help="wait for the local fixture run to complete",
    )
    create.add_argument(
        "--config",
        type=Path,
        required=True,
        help="local-root TOML config file",
    )
    create.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    create.add_argument("--json", action="store_true", help="print JSON")
    create.set_defaults(run=run)


def _emit_error(error: RunError, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"error": error.code, "message": error.message}))
    else:
        print(f"romper: {error.message}", file=sys.stderr)
    return 1


def run(args: argparse.Namespace) -> int:
    root_fd: int | None = None
    try:
        root_fd, resolved_root = open_local_root(args.local_root)
        settings = load_local_config(
            root_fd, args.local_root, resolved_root, args.config
        )
        audit = RunsAudit(root_fd)
        approved = args.repo == settings.slug
        try:
            if approved:
                audit.record_create(
                    repo=settings.slug,
                    agent=args.agent,
                    prompt=args.prompt,
                )
            else:
                audit_repo = (
                    args.repo if valid_repo_slug(args.repo) else digest_text(args.repo)
                )
                audit.record_denied_create(
                    repo=audit_repo,
                    agent=args.agent,
                    prompt=args.prompt,
                    reason="repo_not_allowed",
                )
        except (OSError, ValueError):
            raise RunError(
                "audit_unavailable",
                "audit log could not be written safely",
            ) from None
        if approved:
            raise RunError(
                "fixture_unavailable",
                "local fixture execution is not enabled yet",
            )
        raise RunError("repo_not_allowed", "repository is not allowed")
    except RunError as error:
        return _emit_error(error, as_json=args.json)
    except (OSError, ValueError):
        return _emit_error(
            RunError("run_failed", "local run operation failed"),
            as_json=args.json,
        )
    finally:
        if root_fd is not None:
            os.close(root_fd)

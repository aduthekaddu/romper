"""[host] Manage explicit local-root fixture coding runs."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from romper.runs import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    RunError,
    daemon,
    load_local_config,
    valid_idempotency_key,
    valid_repo_slug,
    valid_run_id,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.layout import RunsLayout
from romper.runs.manager import LocalRunManager
from romper.runs.store import (
    EVENTS_DEFAULT_LIMIT,
    EVENTS_MAX_CURSOR,
    EVENTS_MAX_LIMIT,
    RUN_STATES,
    RunStore,
)
from romper.runs.worktree import DiffTooLargeError, read_snapshot_diff


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "run", help="[host] Manage local fixture coding runs."
    )
    actions = parser.add_subparsers(dest="action", metavar="ACTION", required=True)

    create = actions.add_parser(
        "create",
        help="[host] Create a local fixture run.",
        description=(
            "[host] Queue a local fixture run for the daemon that serves this "
            "local root. With no daemon the run is refused and nothing is "
            "stored, so start 'romper run daemon' for the root first."
        ),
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
        "--idempotency-key",
        metavar="KEY",
        help=(
            f"optional replay key (1-{MAX_IDEMPOTENCY_KEY_LENGTH} printable "
            "non-whitespace ASCII characters); an identical request returns the "
            "run that holds the key in its current state and never starts "
            "another; with --wait it returns only a completed run and exits "
            "nonzero for any other state; a different request exits nonzero"
        ),
    )
    create.add_argument(
        "--wait",
        action="store_true",
        help=(
            "wait for the run to settle; exits 0 only for a completed run, "
            "and otherwise prints the run with the code that ended it"
        ),
    )
    create.add_argument(
        "--config",
        type=Path,
        required=True,
        help=(
            "local-root TOML config; each [runs.repos.SLUG] table sets path and "
            "base_ref, a full refs/heads/ or refs/tags/ name that runs start from"
        ),
    )
    create.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    create.add_argument("--json", action="store_true", help="print JSON")
    create.set_defaults(run=run)

    show = actions.add_parser(
        "show",
        help="[host] Show a local fixture run.",
        description="[host] Show a local fixture run.",
    )
    show.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    show.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    show.add_argument("--json", action="store_true", help="print JSON")
    show.set_defaults(run=run)

    events = actions.add_parser(
        "events",
        help="[host] Page through a local fixture run's events.",
        description="[host] Print one page of a local fixture run's events in seq order.",
    )
    events.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    events.add_argument(
        "--after-seq",
        metavar="N",
        default="0",
        help="only events after this seq; pass the last page's next_cursor (default 0)",
    )
    events.add_argument(
        "--limit",
        metavar="N",
        default=str(EVENTS_DEFAULT_LIMIT),
        help=(
            f"at most N events, 1 to {EVENTS_MAX_LIMIT} "
            f"(default {EVENTS_DEFAULT_LIMIT})"
        ),
    )
    events.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    events.add_argument("--json", action="store_true", help="print JSON")
    events.set_defaults(run=run)

    list_parser = actions.add_parser(
        "list",
        help="[host] List local fixture runs.",
        description="[host] List local fixture runs, newest first.",
    )
    list_parser.add_argument(
        "--repo", metavar="SLUG", help="only runs of this approved repository"
    )
    list_parser.add_argument(
        "--state", choices=RUN_STATES, help="only runs in this state"
    )
    list_parser.add_argument(
        "--config", type=Path, help="local-root TOML config file, needed with --repo"
    )
    list_parser.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    list_parser.add_argument("--json", action="store_true", help="print JSON")
    list_parser.set_defaults(run=run)

    stop = actions.add_parser(
        "stop",
        help="[host] Stop a local fixture run.",
        description="[host] Stop a local fixture run.",
    )
    stop.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    stop.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    stop.add_argument("--json", action="store_true", help="print JSON")
    stop.set_defaults(run=run)

    diff = actions.add_parser(
        "diff",
        help="[host] Show a local fixture run's patch from its trusted snapshot.",
        description=(
            "[host] Show a settled local fixture run's patch from its trusted "
            "snapshot store, never the worker checkout. A patch over 8 MiB is "
            "refused."
        ),
    )
    diff.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    diff.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    diff.add_argument("--json", action="store_true", help="print JSON")
    diff.set_defaults(run=run)

    daemon_parser = actions.add_parser(
        "daemon",
        help="[host] Run the local fixture runs that create queues.",
        description=(
            "[host] Own the local fixture runs under one local root until it is "
            "asked to stop. While it runs, create queues each run for it, and it "
            "starts queued runs oldest first. It sends READY=1 to NOTIFY_SOCKET "
            "when set, and on SIGTERM it sends STOPPING=1, settles the runs it "
            "owns and exits 0. A second daemon on the same root is refused."
        ),
    )
    daemon_parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="local-root TOML config naming the approved repositories",
    )
    daemon_parser.add_argument(
        "--local-root",
        type=Path,
        required=True,
        help="private temporary local root directory",
    )
    daemon_parser.add_argument(
        "--json", action="store_true", help="print a refusal as JSON"
    )
    daemon_parser.set_defaults(run=run)


def _emit_error(error: RunError, *, as_json: bool) -> int:
    if as_json:
        payload: dict[str, object] = {
            "error": error.code,
            "message": error.message,
        }
        if error.run is not None:
            # Q12: a refusal that knows the run prints all of it, so the
            # caller needs no second command.
            payload.update(error.run)
        if error.run_id is not None:
            payload["run_id"] = error.run_id
        if error.state is not None:
            payload["state"] = error.state
        if isinstance(error, DiffTooLargeError):
            payload["files"] = error.files
        print(json.dumps(payload))
    else:
        print(f"romper: {error.message}", file=sys.stderr)
    return 1


def _summary(result: dict[str, object]) -> str:
    return (
        f"{result['run_id']} {result['state']} (snapshot={result['snapshot_status']})"
    )


def _emit_result(result: dict[str, object], *, as_json: bool) -> int:
    print(json.dumps(result) if as_json else _summary(result))
    return 0


def _parse_count(text: str) -> int | None:
    """Parse ASCII digits only. RunStore.events_page holds the range rules;
    19 digits reach past both of its bounds."""
    if re.fullmatch(r"[0-9]{1,19}", text) is None:
        return None
    return int(text)


def _emit_events(page: dict[str, object], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(page))
        return 0
    for event in page["events"]:
        print(
            f"{event['seq']} {event['created_at']} {event['type']} "
            f"{json.dumps(event['payload'])}"
        )
    if page["has_more"]:
        print(
            f"romper: more events follow; pass --after-seq {page['next_cursor']}",
            file=sys.stderr,
        )
    return 0


def run(args: argparse.Namespace) -> int:
    layout: RunsLayout | None = None
    try:
        if args.action == "show":
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            layout = RunsLayout.local(args.local_root)
            result = LocalRunManager(layout).show(args.run_id)
            return _emit_result(result, as_json=args.json)

        if args.action == "events":
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            after_seq = _parse_count(args.after_seq)
            if after_seq is None:
                raise RunError(
                    "invalid_cursor",
                    f"--after-seq must be a whole number from 0 to {EVENTS_MAX_CURSOR}",
                )
            limit = _parse_count(args.limit)
            if limit is None:
                raise RunError(
                    "invalid_limit",
                    f"--limit must be a whole number from 1 to {EVENTS_MAX_LIMIT}",
                )
            layout = RunsLayout.local(args.local_root)
            page = RunStore(layout).events_page(
                args.run_id, after_seq=after_seq, limit=limit
            )
            return _emit_events(page, as_json=args.json)

        if args.action == "list":
            if args.repo is not None and args.config is None:
                raise RunError("config_required", "--repo needs --config")
            layout = RunsLayout.local(args.local_root)
            if args.config is not None:
                repos = load_local_config(layout, args.local_root, args.config).repos
                if args.repo is not None and args.repo not in repos:
                    raise RunError("repo_not_allowed", "repository is not allowed")
            runs = LocalRunManager(layout).list_runs(repo=args.repo, state=args.state)
            if args.json:
                print(json.dumps({"runs": runs}))
            else:
                for listed in runs:
                    print(_summary(listed))
            return 0

        if args.action == "stop":
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            layout = RunsLayout.local(args.local_root)
            manager = LocalRunManager(layout)
            repo = str(manager.show(args.run_id)["repo"])
            try:
                RunsAudit(layout).record_stop(run_id=args.run_id, repo=repo)
            except (OSError, ValueError):
                raise RunError(
                    "audit_unavailable",
                    "audit log could not be written safely",
                ) from None
            result = manager.stop(args.run_id)
            return _emit_result(result, as_json=args.json)

        if args.action == "diff":
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            layout = RunsLayout.local(args.local_root)
            shown = LocalRunManager(layout).show(args.run_id)
            result = read_snapshot_diff(layout, shown)
            if args.json:
                print(json.dumps(result))
            else:
                sys.stdout.buffer.write(str(result["patch"]).encode("utf-8"))
            return 0

        if args.action == "daemon":
            layout = RunsLayout.local(args.local_root)
            return daemon.serve(
                layout, load_local_config(layout, args.local_root, args.config)
            )

        if args.action != "create":
            raise RunError("unsupported_action", "unsupported run action")

        layout = RunsLayout.local(args.local_root)
        repo = load_local_config(layout, args.local_root, args.config).repos.get(
            args.repo
        )
        audit = RunsAudit(layout)
        key_valid = args.idempotency_key is None or valid_idempotency_key(
            args.idempotency_key
        )
        try:
            if repo is None:
                audit_repo = (
                    args.repo if valid_repo_slug(args.repo) else digest_text(args.repo)
                )
                audit.record_denied_create(
                    repo=audit_repo,
                    agent=args.agent,
                    prompt=args.prompt,
                    reason="repo_not_allowed",
                    idempotency_key=args.idempotency_key,
                )
                audit_time = ""
            elif not key_valid:
                audit.record_denied_create(
                    repo=repo.slug,
                    agent=args.agent,
                    prompt=args.prompt,
                    reason="invalid_idempotency_key",
                    idempotency_key=args.idempotency_key,
                )
                audit_time = ""
            else:
                audit_time = audit.record_create(
                    repo=repo.slug,
                    agent=args.agent,
                    prompt=args.prompt,
                    idempotency_key=args.idempotency_key,
                )
        except (OSError, ValueError):
            raise RunError(
                "audit_unavailable",
                "audit log could not be written safely",
            ) from None
        if repo is None:
            raise RunError("repo_not_allowed", "repository is not allowed")
        if not key_valid:
            raise RunError(
                "invalid_idempotency_key",
                f"idempotency key must be 1 to {MAX_IDEMPOTENCY_KEY_LENGTH} "
                "printable non-whitespace ASCII characters",
            )

        result = LocalRunManager(layout).create(
            repo=repo,
            agent=args.agent,
            prompt=args.prompt,
            audit_time=audit_time,
            idempotency_key=args.idempotency_key,
            wait=args.wait,
        )
        return _emit_result(result, as_json=args.json)
    except RunError as error:
        return _emit_error(error, as_json=args.json)
    except (OSError, ValueError):
        return _emit_error(
            RunError("run_failed", "local run operation failed"),
            as_json=args.json,
        )
    finally:
        if layout is not None:
            os.close(layout.root_fd)

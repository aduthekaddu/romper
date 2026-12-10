"""[host] Manage the host's fixture coding runs, or one local root's."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from romper.runs import (
    MAX_IDEMPOTENCY_KEY_LENGTH,
    RunError,
    RunsConfig,
    daemon,
    load_host_config,
    load_local_config,
    valid_idempotency_key,
    valid_repo_slug,
    valid_run_id,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.layout import RunsLayout, RunsMode
from romper.runs.manager import LocalRunManager
from romper.runs.store import (
    EVENTS_DEFAULT_LIMIT,
    EVENTS_MAX_CURSOR,
    EVENTS_MAX_LIMIT,
    RUN_STATES,
    RunStore,
)
from romper.runs.tokens import SCOPES, RunsTokens
from romper.runs.worktree import DiffTooLargeError, read_snapshot_diff

LOCAL_ROOT_HELP = (
    "private temporary local root directory; with no --local-root the command "
    "manages the host's own runs and needs root"
)
CONFIG_HELP = (
    "local-root TOML config naming the approved repositories; it needs "
    "--local-root, because a host reads /etc/romper/romper.toml instead"
)


def _add_local_root(parser) -> None:
    parser.add_argument("--local-root", type=Path, help=LOCAL_ROOT_HELP)


def register(subparsers) -> None:
    parser = subparsers.add_parser("run", help="[host] Manage fixture coding runs.")
    actions = parser.add_subparsers(dest="action", metavar="ACTION", required=True)

    create = actions.add_parser(
        "create",
        help="[host] Create a fixture run.",
        description=(
            "[host] Queue a fixture run for the daemon that serves these runs. "
            "With no daemon the run is refused and nothing is stored, so start "
            "'romper run daemon' first. The worker is the bundled Codex "
            "fixture, never a vendor CLI."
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
        help=(
            f"{CONFIG_HELP}. Each [runs.repos.SLUG] table sets path and "
            "base_ref, a full refs/heads/ or refs/tags/ name that runs start from"
        ),
    )
    _add_local_root(create)
    create.add_argument("--json", action="store_true", help="print JSON")
    create.set_defaults(run=run)

    show = actions.add_parser(
        "show",
        help="[host] Show a fixture run.",
        description="[host] Show a fixture run.",
    )
    show.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    _add_local_root(show)
    show.add_argument("--json", action="store_true", help="print JSON")
    show.set_defaults(run=run)

    events = actions.add_parser(
        "events",
        help="[host] Page through a fixture run's events.",
        description="[host] Print one page of a fixture run's events in seq order.",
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
    _add_local_root(events)
    events.add_argument("--json", action="store_true", help="print JSON")
    events.set_defaults(run=run)

    list_parser = actions.add_parser(
        "list",
        help="[host] List fixture runs.",
        description="[host] List fixture runs, newest first.",
    )
    list_parser.add_argument(
        "--repo", metavar="SLUG", help="only runs of this approved repository"
    )
    list_parser.add_argument(
        "--state", choices=RUN_STATES, help="only runs in this state"
    )
    list_parser.add_argument(
        "--config", type=Path, help=f"{CONFIG_HELP}, needed with --repo"
    )
    _add_local_root(list_parser)
    list_parser.add_argument("--json", action="store_true", help="print JSON")
    list_parser.set_defaults(run=run)

    stop = actions.add_parser(
        "stop",
        help="[host] Stop a fixture run.",
        description="[host] Stop a fixture run.",
    )
    stop.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    _add_local_root(stop)
    stop.add_argument("--json", action="store_true", help="print JSON")
    stop.set_defaults(run=run)

    diff = actions.add_parser(
        "diff",
        help="[host] Show a fixture run's patch from its trusted snapshot.",
        description=(
            "[host] Show a settled fixture run's patch from its trusted "
            "snapshot store, never the worker checkout. A patch over 8 MiB is "
            "refused."
        ),
    )
    diff.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    _add_local_root(diff)
    diff.add_argument("--json", action="store_true", help="print JSON")
    diff.set_defaults(run=run)

    daemon_parser = actions.add_parser(
        "daemon",
        help="[host] Run the fixture runs that create queues.",
        description=(
            "[host] Own the fixture runs of one local root, or of the host, "
            "until it is asked to stop. While it runs, create queues each run "
            "for it, and it starts queued runs oldest first. It sends READY=1 "
            "to NOTIFY_SOCKET when set, and on SIGTERM it sends STOPPING=1, "
            "settles the runs it owns and exits 0. A second daemon on the same "
            "runs is refused. A host run's worker runs as the romper-run "
            "account, inside the installed sandbox, in its own systemd scope."
        ),
    )
    daemon_parser.add_argument("--config", type=Path, help=CONFIG_HELP)
    _add_local_root(daemon_parser)
    daemon_parser.add_argument(
        "--json", action="store_true", help="print a refusal as JSON"
    )
    daemon_parser.set_defaults(run=run)

    _register_token(actions)


def _register_token(actions) -> None:
    """`run token add|list|revoke`: the bearer tokens that reach the run
    service, in their own store. A run token drives no desktop tool, and a
    desktop MCP token reaches no run."""
    token = actions.add_parser(
        "token",
        help="[host] Add, list or revoke a run service token.",
        description=(
            "[host] Manage the bearer tokens that reach the run service. They "
            "are a store of their own: a run token drives no desktop tool, and "
            "a desktop MCP token reaches no run."
        ),
    )
    token_actions = token.add_subparsers(
        dest="token_action", metavar="TOKEN_ACTION", required=True
    )

    add = token_actions.add_parser(
        "add",
        help="[host] Show one new run token in a private terminal.",
        description=(
            "[host] Write one token record and print its bearer once. The "
            "record keeps only the bearer's SHA-256 digest, so a lost bearer is "
            "replaced, never read back. Redirected input or output is refused, "
            "so no file and no log captures the bearer. A name that is already "
            "taken is refused and the record it names is left alone."
        ),
    )
    add.add_argument("name", metavar="NAME", help="client name")
    add.add_argument(
        "--scope",
        required=True,
        metavar="LIST",
        help=f"comma list of scopes, each one of {', '.join(sorted(SCOPES))}",
    )
    add.add_argument(
        "--repo",
        required=True,
        metavar="LIST",
        help=(
            "comma list of approved repository slugs this token may reach; "
            "there is no wildcard"
        ),
    )
    add.add_argument("--config", type=Path, help=CONFIG_HELP)
    _add_local_root(add)
    add.add_argument("--json", action="store_true", help="print a refusal as JSON")
    add.set_defaults(run=run)

    listing = token_actions.add_parser(
        "list",
        help="[host] List run tokens with their scopes and repositories.",
        description=(
            "[host] List each run token by name with its scopes and its "
            "repositories, never a digest. A record that breaks the format is "
            "left out of the list and authenticates nothing."
        ),
    )
    _add_local_root(listing)
    listing.add_argument("--json", action="store_true", help="print JSON")
    listing.set_defaults(run=run)

    revoke = token_actions.add_parser(
        "revoke",
        help="[host] Revoke a run token on its next request.",
        description=(
            "[host] Remove one run token record, or every one with --all. The "
            "desktop's MCP tokens live in another store and are untouched."
        ),
    )
    revoke.add_argument("name", nargs="?", metavar="NAME", help="client name")
    revoke.add_argument("--all", action="store_true", help="revoke every run token")
    _add_local_root(revoke)
    revoke.add_argument("--json", action="store_true", help="print JSON")
    revoke.set_defaults(run=run)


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


def _check_mode(args: argparse.Namespace) -> None:
    """Which runs this command manages, and whether it may manage them.

    With --local-root the caller owns everything under that root. Without one
    the runs are the host's: the paths, owners and modes are root's alone, so
    anyone else is refused before a single path is opened.
    """
    if args.local_root is not None:
        return
    if os.geteuid() != 0:
        raise RunError(
            "requires_root",
            "a run command without --local-root manages the host's runs and "
            "needs root; pass --local-root to manage a local root instead",
        )
    if getattr(args, "config", None) is not None:
        raise RunError(
            "local_root_required",
            "--config names a local-root config, so it needs --local-root; the "
            "host's own settings are the only config a host run reads",
        )


def _open_layout(args: argparse.Namespace) -> RunsLayout:
    if args.local_root is None:
        return RunsLayout.host()
    return RunsLayout.local(args.local_root)


def _load_config(args: argparse.Namespace, layout: RunsLayout) -> RunsConfig:
    if args.local_root is None:
        return load_host_config(layout)
    if args.config is None:
        raise RunError("config_required", "--local-root needs --config")
    return load_local_config(layout, args.local_root, args.config)


def _comma_list(value: str) -> list[str]:
    """A comma list as it was written. An empty part is kept, so a trailing
    comma is refused by the rule for the item rather than dropped."""
    return value.split(",")


def _open_tokens(layout: RunsLayout) -> RunsTokens:
    """This layout's run token store. A local root's state directory is the
    caller's own, so it is created private here; a host's secrets directory
    belongs to the installer and is never created by a command."""
    if layout.mode is RunsMode.LOCAL:
        os.close(layout.open_state_dir(create=True))
    return RunsTokens(layout.tokens_dir)


def _run_token(args: argparse.Namespace, layout: RunsLayout) -> int:
    tokens = _open_tokens(layout)
    if args.token_action == "list":
        grants = tokens.grants()
        if args.json:
            print(
                json.dumps(
                    {
                        "tokens": [
                            {
                                "name": grant.name,
                                "scopes": sorted(grant.scopes),
                                "repos": sorted(grant.repos),
                            }
                            for grant in grants
                        ]
                    }
                )
            )
            return 0
        for grant in grants:
            print(
                f"{grant.name} scopes={','.join(sorted(grant.scopes))} "
                f"repos={','.join(sorted(grant.repos))}"
            )
        return 0

    if args.token_action == "revoke":
        revoked = tokens.revoke_all() if args.all else int(tokens.revoke(args.name))
        print(
            json.dumps({"revoked": revoked})
            if args.json
            else f"Revoked {revoked} run tokens."
        )
        return 0

    repos = _comma_list(args.repo)
    approved = _load_config(args, layout).repos
    if not all(repo in approved for repo in repos):
        # Not configured and not asked for both answer the same way, so this
        # refusal tells the caller nothing about the host's repositories.
        raise RunError("repo_not_allowed", "repository is not allowed")
    # The only copy of the bearer, on the terminal that asked for it. The
    # record holds its digest, so this line is never printed again.
    print(tokens.add(args.name, scopes=_comma_list(args.scope), repos=repos))
    return 0


def run(args: argparse.Namespace) -> int:
    layout: RunsLayout | None = None
    try:
        _check_mode(args)
        if args.action == "show":
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            layout = _open_layout(args)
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
            layout = _open_layout(args)
            page = RunStore(layout).events_page(
                args.run_id, after_seq=after_seq, limit=limit
            )
            return _emit_events(page, as_json=args.json)

        if args.action == "list":
            if (
                args.repo is not None
                and args.local_root is not None
                and args.config is None
            ):
                raise RunError("config_required", "--repo needs --config")
            layout = _open_layout(args)
            if args.repo is not None or args.config is not None:
                repos = _load_config(args, layout).repos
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
            layout = _open_layout(args)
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
            layout = _open_layout(args)
            shown = LocalRunManager(layout).show(args.run_id)
            result = read_snapshot_diff(layout, shown)
            if args.json:
                print(json.dumps(result))
            else:
                sys.stdout.buffer.write(str(result["patch"]).encode("utf-8"))
            return 0

        if args.action == "daemon":
            layout = _open_layout(args)
            return daemon.serve(layout, _load_config(args, layout))

        if args.action == "token":
            if args.token_action == "add" and not (
                sys.stdin.isatty() and sys.stdout.isatty()
            ):
                raise RunError(
                    "terminal_required",
                    "run token add shows the bearer once, so it needs a private "
                    "terminal on both input and output",
                )
            if args.token_action == "revoke" and bool(args.name) == args.all:
                raise RunError("invalid_request", "name one run token or pass --all")
            layout = _open_layout(args)
            return _run_token(args, layout)

        if args.action != "create":
            raise RunError("unsupported_action", "unsupported run action")

        layout = _open_layout(args)
        repo = _load_config(args, layout).repos.get(args.repo)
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
            layout.close()

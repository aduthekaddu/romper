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
    check_idempotency_key,
    credentials,
    daemon,
    egress,
    load_host_config,
    load_local_config,
    readiness,
    valid_idempotency_key,
    valid_repo_slug,
    valid_run_id,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.layout import (
    HOST_SECRETS_DIR,
    HOST_SETTINGS,
    RunsLayout,
    RunsMode,
)
from romper.runs.manager import CREATE_WAIT_TIMEOUT_SECONDS, LocalRunManager
from romper.runs.store import (
    EVENTS_DEFAULT_LIMIT,
    EVENTS_MAX_CURSOR,
    EVENTS_MAX_LIMIT,
    RUN_STATES,
    RunStore,
)
from romper.runs.tokens import SCOPES, RunsTokens
from romper.runs.transitions import Action
from romper.runs.worktree import DiffTooLargeError, read_snapshot_diff

LOCAL_ROOT_HELP = (
    "private temporary local root directory; with no --local-root the command "
    "manages the host's own runs and needs root"
)
CONFIG_HELP = (
    "local-root TOML config naming the approved repositories; it needs "
    "--local-root, because a host reads /etc/romper/romper.toml instead"
)
TURN_KEY_HELP = (
    f"optional replay key (1-{MAX_IDEMPOTENCY_KEY_LENGTH} printable "
    "non-whitespace ASCII characters); an identical request returns what the "
    "first one asked for, in its current state, and asks for nothing twice, "
    "whatever state the run has reached since; the same key with any other "
    "request exits nonzero"
)


def _add_local_root(parser) -> None:
    parser.add_argument("--local-root", type=Path, help=LOCAL_ROOT_HELP)


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "run",
        help="[host] Manage fixture coding runs.",
        description=(
            "[host] Manage fixture coding runs. Every action reads the run "
            "store that this root's run daemon builds, so a root whose daemon "
            "has never run is refused and nothing is created."
        ),
    )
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
            f"wait up to {CREATE_WAIT_TIMEOUT_SECONDS:.0f} s for the run to "
            "settle and print it; exits 0 only for a completed run, and "
            "otherwise prints the run as JSON, with or without --json, and "
            "exits 1 with the code that ended the wait: run_stopped, "
            "run_interrupted, the failure code, wait_timeout or daemon_unavailable"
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

    interrupt = actions.add_parser(
        "interrupt",
        help="[host] End a fixture run's active turn.",
        description=(
            "[host] End the turn a fixture run is running. Waits up to 60 s for "
            "the turn to settle: exits 0 once it is interrupted, with its "
            "reason, and otherwise prints the code that ended it. Turns queued "
            "behind it still run. With no daemon it is refused and nothing is "
            "stored."
        ),
    )
    interrupt.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    _add_local_root(interrupt)
    interrupt.add_argument("--json", action="store_true", help="print JSON")
    interrupt.set_defaults(run=run)

    for name, summary, what in (
        (
            "resume",
            "[host] Run one more turn of a fixture run.",
            (
                "Run one more turn of a settled fixture run, from the "
                "snapshot its last verified turn left. A run that settled "
                "without a verified snapshot cannot be resumed and is refused."
            ),
        ),
        (
            "message",
            "[host] Send a prompt to a fixture run as one more turn.",
            (
                "Send a prompt to a fixture run as one more turn. An active "
                "run queues it behind the turns it already has. A settled "
                "run resumes from the snapshot its last verified turn left."
            ),
        ),
    ):
        turn = actions.add_parser(
            name,
            help=summary,
            description=(
                f"[host] {what} The daemon that serves these runs claims the "
                "turn, so with no daemon it is refused and nothing is stored."
            ),
        )
        turn.add_argument("run_id", metavar="RUN_ID", help="run identifier")
        turn.add_argument("--prompt", required=True, help="prompt text")
        turn.add_argument(
            "--wait",
            action="store_true",
            help=(
                "wait for the run to settle; exits 0 only for a completed "
                "run, and otherwise prints the run with the code that ended it"
            ),
        )
        if name == "message":
            turn.add_argument(
                "--delivery",
                choices=("queue", "steer"),
                default="queue",
                help="queue a turn (default), or steer the running turn",
            )
        turn.add_argument("--idempotency-key", metavar="KEY", help=TURN_KEY_HELP)
        _add_local_root(turn)
        turn.add_argument("--json", action="store_true", help="print JSON")
        turn.set_defaults(run=run)

    steer = actions.add_parser(
        "steer",
        help="[host] Send more input to a fixture run's running turn.",
        description=(
            "[host] Send more input to the turn a fixture run is running, in "
            "the same worker. Waits up to 15 s for the worker's answer: exits "
            "0 once the steer is delivered, and otherwise prints the steer "
            "with steer_rejected and its reason, or wait_timeout. With no "
            "daemon it is refused and nothing is stored."
        ),
    )
    steer.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    steer.add_argument("--prompt", required=True, help="prompt text")
    steer.add_argument("--idempotency-key", metavar="KEY", help=TURN_KEY_HELP)
    _add_local_root(steer)
    steer.add_argument("--json", action="store_true", help="print JSON")
    steer.set_defaults(run=run)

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

    credential = actions.add_parser(
        "credential",
        help="[host] Hold one coding agent's run-only credential.",
        description=(
            "[host] Store, show or clear the run-only credential of one coding "
            "agent. 'set' reads one line at a prompt without echo and keeps it "
            f"in {HOST_SECRETS_DIR}, which root alone can read; it is never "
            "printed, logged or passed in a command line. "
            "'status' prints api_key, account or absent, never the value. "
            "'clear' stores an empty credential, so no later worker or "
            "readiness probe receives the one it replaces; a turn already "
            "running keeps the copy it holds until it ends, so stop the runs or "
            "revoke the key at the provider for an immediate cut."
        ),
    )
    credential.add_argument(
        "operation",
        metavar="OPERATION",
        choices=("set", "status", "clear"),
        help="set, status or clear",
    )
    credential.add_argument(
        "agent", metavar="AGENT", help=f"coding agent ({', '.join(credentials.AGENTS)})"
    )
    credential.add_argument("--json", action="store_true", help="print JSON")
    # A credential belongs to the host alone, so there is no local-root mode.
    credential.set_defaults(run=run, local_root=None)

    agents = actions.add_parser(
        "agents",
        help="[host] Show whether each coding agent could run here.",
        description=(
            "[host] Print, for each coding agent, the worker its runs would "
            "use, the version of the binary behind it, which kind of "
            "credential this host holds, and either ready or every "
            "prerequisite that is missing. An agent whose worker is the "
            "bundled fixture is always ready: it needs no binary and no "
            "credential. One on its own CLI needs a romper adapter for it, "
            "the pinned binary with the digest the pin names, a stored "
            "credential, a worker egress plan the loaded firewall rules "
            "enforce, and a handshake with the agent inside the run sandbox. "
            "Nothing here reaches the network, and no part of a credential is "
            "ever printed. 'create' asks the same question, without the "
            "handshake, before it stores a run."
        ),
    )
    _add_local_root(agents)
    agents.add_argument("--config", type=Path, help=CONFIG_HELP)
    agents.add_argument("--json", action="store_true", help="print JSON")
    agents.set_defaults(run=run)

    egress_plan = actions.add_parser(
        "egress-plan",
        help="[host] Print the worker egress plan this host has.",
        description=(
            "[host] Print, as JSON, what the firewall opens and refuses for a "
            "coding run worker on this host: the resolvers whose port 53 is "
            "open inside the refused ranges, this host's own on-link "
            "prefixes, the host resolvers a worker may use when none is "
            "listed, and the digest of the four lists the firewall enforces. "
            "The installer calls it with --nft while it builds romper's "
            "table. Nothing is stored: the loaded ruleset is the only record "
            "of the plan it enforces."
        ),
    )
    egress_plan.add_argument(
        "--nft",
        action="store_true",
        help=(
            "print the nftables block the installer loads instead of the JSON: "
            "the digest, the four named sets, and the rules that follow them"
        ),
    )
    egress_plan.set_defaults(run=run, local_root=None, json=False)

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
    # Q12: a refusal that knows the run prints all of it as JSON in either
    # mode, so the caller needs no second command.
    if as_json or error.run is not None:
        payload: dict[str, object] = {
            "error": error.code,
            "message": error.message,
        }
        if error.run is not None:
            payload.update(error.run)
        if error.run_id is not None:
            payload["run_id"] = error.run_id
        if error.state is not None:
            payload["state"] = error.state
        if isinstance(error, DiffTooLargeError):
            payload["files"] = error.files
        print(json.dumps(payload))
        if not as_json:
            print(f"romper: {error.code}: {error.message}", file=sys.stderr)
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


def _emit_credential(
    agent: str, credential: credentials.Credential, *, as_json: bool
) -> int:
    """What a credential command prints: the kind, never the value."""
    if as_json:
        print(json.dumps({"agent": agent, "credential": credential.status}))
    else:
        print(f"{agent} {credential.status}")
    return 0


def _run_credential(args: argparse.Namespace, layout: RunsLayout) -> int:
    """set, status or clear for one agent's run credential."""
    if args.operation == "status":
        return _emit_credential(
            args.agent,
            credentials.read_credential(layout, args.agent),
            as_json=args.json,
        )
    # Refuse an unsafe store before anything is typed, so a value is never
    # asked for when it could not be stored safely.
    credentials.check_store(layout)
    key = (
        credentials.parse_credential_line(
            credentials.read_secret_line(f"{args.agent} API key (not shown): ")
        )
        if args.operation == "set"
        else None
    )
    kind = "api_key" if key is not None else "none"
    try:
        RunsAudit(layout).record_credential(
            operation=args.operation, agent=args.agent, kind=kind
        )
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None
    stored = (
        credentials.set_api_key(layout, args.agent, key)
        if key is not None
        else credentials.clear_credential(layout, args.agent)
    )
    return _emit_credential(args.agent, stored, as_json=args.json)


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
        if args.all:
            revoked = tokens.revoke_all()
            text = f"Revoked {revoked} run tokens."
        else:
            revoked = int(tokens.revoke(args.name))
            text = "Revoked." if revoked else "Already revoked."
        print(json.dumps({"revoked": revoked}) if args.json else text)
        return 0

    # Every comma part is kept, so a trailing comma is refused as an empty
    # scope or an empty slug rather than dropped.
    repos = args.repo.split(",")
    approved = _load_config(args, layout).repos
    if not all(repo in approved for repo in repos):
        # Not configured and not asked for both answer the same way, so this
        # refusal tells the caller nothing about the host's repositories.
        raise RunError("repo_not_allowed", "repository is not allowed")
    # The only copy of the bearer, on the terminal that asked for it. The
    # record holds its digest, so this line is never printed again.
    print(tokens.add(args.name, scopes=args.scope.split(","), repos=repos))
    return 0


def run(args: argparse.Namespace) -> int:
    layout: RunsLayout | None = None
    try:
        _check_mode(args)
        if args.action == "credential":
            # Before the value is asked for or read, so no part of this
            # process can be dumped or read by another of this user's.
            credentials.harden_credential_process()
            credentials.check_agent(args.agent)
            layout = _open_layout(args)
            return _run_credential(args, layout)

        if args.action == "agents":
            layout = _open_layout(args)
            reports = readiness.report(layout, _load_config(args, layout))
            if args.json:
                print(json.dumps({"agents": [one.as_json() for one in reports]}))
            else:
                for one in reports:
                    print(one.headline())
                    for reason in one.reasons:
                        print(f"  {reason.code}: {reason.message}")
            return 0

        if args.action == "egress-plan":
            # No run layout: the firewall step loads the plan before the host
            # has a run state directory, and the plan reads neither.
            plan = egress.host_plan(HOST_SETTINGS)
            if args.nft:
                print(egress.render_nft(plan, run_uid=egress.run_account_uid()))
            else:
                print(json.dumps(plan.as_json()))
            return 0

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

        if args.action in ("stop", "interrupt"):
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            layout = _open_layout(args)
            manager = LocalRunManager(layout)
            repo = str(manager.show(args.run_id)["repo"])
            try:
                audit_time = RunsAudit(layout).record_control(
                    action=args.action, run_id=args.run_id, repo=repo
                )
            except (OSError, ValueError):
                raise RunError(
                    "audit_unavailable",
                    "audit log could not be written safely",
                ) from None
            if args.action == "stop":
                return _emit_result(manager.stop(args.run_id), as_json=args.json)
            result = manager.interrupt(args.run_id, audit_time=audit_time)
            turn = result["turn"]
            assert isinstance(turn, dict)
            print(
                json.dumps(result)
                if args.json
                else f"{args.run_id} turn {turn['seq']} {turn['state']} "
                f"{turn['reason']}"
            )
            return 0

        if args.action in ("resume", "message", "steer"):
            steering = args.action == "steer" or (
                args.action == "message" and args.delivery == "steer"
            )
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            layout = _open_layout(args)
            manager = LocalRunManager(layout)
            repo = str(manager.show(args.run_id)["repo"])
            key = args.idempotency_key
            invalid_key = key is not None and not valid_idempotency_key(key)
            try:
                audit_time = RunsAudit(layout).record_turn(
                    action="steer" if steering else args.action,
                    run_id=args.run_id,
                    repo=repo,
                    prompt=args.prompt,
                    idempotency_key=key,
                    reason="invalid_idempotency_key" if invalid_key else None,
                )
            except (OSError, ValueError):
                raise RunError(
                    "audit_unavailable",
                    "audit log could not be written safely",
                ) from None
            # The record goes first, so even a request refused before the
            # daemon is probed leaves one.
            if invalid_key:
                check_idempotency_key(key)
            if steering:
                result = manager.steer(
                    run_id=args.run_id,
                    prompt=args.prompt,
                    audit_time=audit_time,
                    idempotency_key=key,
                )
                steer = result["steer"]
                assert isinstance(steer, dict)
                print(
                    json.dumps(result)
                    if args.json
                    else f"{args.run_id} steer {steer['seq']} {steer['state']}"
                )
                return 0
            result = manager.queue_turn(
                action=Action(args.action),
                run_id=args.run_id,
                prompt=args.prompt,
                audit_time=audit_time,
                wait=args.wait,
                idempotency_key=key,
            )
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
        config = _load_config(args, layout)
        repo = config.repos.get(args.repo)
        audit = RunsAudit(layout)
        key_valid = args.idempotency_key is None or valid_idempotency_key(
            args.idempotency_key
        )
        # The worker this run would use, checked before anything is stored, so
        # a run that could never start is refused where it was asked for.
        not_ready: RunError | None = None
        if repo is not None and key_valid:
            try:
                readiness.check_ready_to_create(layout, config, args.agent)
            except RunError as error:
                not_ready = error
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
            elif not_ready is not None:
                audit.record_denied_create(
                    repo=repo.slug,
                    agent=args.agent,
                    prompt=args.prompt,
                    reason=not_ready.code,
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
            check_idempotency_key(args.idempotency_key)
        if not_ready is not None:
            raise not_ready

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

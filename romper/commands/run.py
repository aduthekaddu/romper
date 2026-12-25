"""[host] Manage the host's fixture coding runs, or one local root's."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from romper import config as host_config
from romper.provision import host
from romper.runs import (
    CODEX_WORKER,
    LOCAL_CLI,
    MAX_IDEMPOTENCY_KEY_LENGTH,
    RunError,
    RunsConfig,
    artifacts,
    credentials,
    daemon,
    egress,
    load_host_config,
    load_local_config,
    operations,
    parse_agents_table,
    parse_count,
    read_host_settings,
    readiness,
    valid_run_id,
    webhooks,
)
from romper.runs.adapters import ADAPTERS
from romper.runs.adapters.base import BoundData, credential_target
from romper.runs.audit import RunsAudit
from romper.runs.errors import error_body
from romper.runs.layout import (
    HOST_SECRETS_DIR,
    HOST_SETTINGS,
    HOST_TOKENS_DIR,
    HOST_WEBHOOK_KEY,
    RunsLayout,
    RunsMode,
)
from romper.runs.manager import CREATE_WAIT_TIMEOUT_SECONDS, LocalRunManager
from romper.runs.serve import STATE as SERVE_STATE
from romper.runs.serve import RunsServe
from romper.runs.store import (
    EVENTS_DEFAULT_LIMIT,
    EVENTS_MAX_CURSOR,
    EVENTS_MAX_LIMIT,
    RUN_STATES,
    RUNS_PAGE_LIMIT,
    RunStore,
)
from romper.runs.tokens import SCOPES, RunsTokens
from romper.runs.transitions import Action
from romper.runs.worktree import read_snapshot_diff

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
        help="[host] Create a run.",
        description=(
            "[host] Queue a run for the daemon that serves these runs. "
            "With no daemon the run is refused and nothing is stored, so start "
            "'[host] romper run daemon' first. The agent's worker setting "
            "selects romper's bundled fixture, one of the pinned vendor CLIs, "
            "or a command this root pins itself; '[host] romper run agents' "
            "says which of them this host can run."
        ),
    )
    create.add_argument(
        "--repo", required=True, metavar="SLUG", help="approved repository slug"
    )
    create.add_argument(
        "--agent",
        required=True,
        metavar="AGENT",
        help="built-in or configured agent",
    )
    create.add_argument("--prompt", required=True, help="prompt text")
    create.add_argument(
        "--gui",
        action="store_true",
        help=(
            "give this run a private X display of its own, for a worker that "
            "needs a screen. Refused with gui_unavailable unless this root's "
            "config sets [runs.gui] enabled = true"
        ),
    )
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
    show.add_argument(
        "--config",
        type=Path,
        help=f"{CONFIG_HELP}, used for queue limits in JSON (defaults if omitted)",
    )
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
        help="[host] Send more input to a running turn.",
        description=(
            "[host] Send more input to a running turn in the same worker. "
            "An adapter without live steering returns steer_unsupported. "
            "Waits up to 15 s for the worker's answer: exits "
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

    artifacts_parser = actions.add_parser(
        "artifacts",
        help="[host] List the files a run left, and copy them out.",
        description=(
            "[host] List the artifacts a run left, newest last. A GUI run's "
            "turn leaves one recording. With --out the bytes of every finished "
            "artifact are written into that directory under the artifact's own "
            "name; a name already there refuses and nothing is overwritten."
        ),
    )
    artifacts_parser.add_argument("run_id", metavar="RUN_ID", help="run identifier")
    artifacts_parser.add_argument(
        "--out",
        type=Path,
        metavar="DIR",
        help="existing directory to write each finished artifact's bytes into",
    )
    _add_local_root(artifacts_parser)
    artifacts_parser.add_argument("--json", action="store_true", help="print JSON")
    artifacts_parser.set_defaults(run=run)

    credential = actions.add_parser(
        "credential",
        help="[host] Hold one coding agent's run-only credential.",
        description=(
            "[host] Store, show or clear the run-only credential of one coding "
            "agent. 'set' reads it at a prompt without echo and keeps it "
            "(an API key for Codex or a JSON account file for a configured file channel) "
            f"in {HOST_SECRETS_DIR}, which root alone can read; it is never "
            "printed, logged or passed in a command line. "
            "'login' signs the agent's own CLI in inside the run sandbox with "
            "a device code and keeps what it wrote. Use a separate account for "
            "it, one you use for nothing else: a worker holds that account's "
            "refresh token while its turn runs and can send it anywhere it can "
            "reach, so a run that goes wrong costs you the whole account until "
            "you revoke it. "
            "'status' prints api_key, account or absent, never the value. "
            "'clear' stores an empty credential, so no later worker or "
            "readiness probe receives the one it replaces; a turn already "
            "running keeps the copy it holds until it ends, so stop the runs or "
            "revoke the key or the login at the provider for an immediate cut."
        ),
    )
    credential.add_argument(
        "operation",
        metavar="OPERATION",
        choices=("set", "login", "status", "clear"),
        help="set, login, status or clear",
    )
    credential.add_argument("agent", metavar="AGENT", help="run agent name")
    credential.add_argument("--json", action="store_true", help="print JSON")
    # A credential belongs to the host alone, so there is no local-root mode,
    # and a login reads the host's own settings for the binary it signs in.
    credential.set_defaults(run=run, local_root=None, config=None)

    agents = actions.add_parser(
        "agents",
        help="[host] Show whether each coding agent could run here.",
        description=(
            "[host] Print, for each coding agent, the worker its runs would "
            "use, the version of the binary behind it, which kind of "
            "credential this host holds, what that worker can do, how many of "
            "its runs may hold a slot and hold one now, the checks that "
            "passed, and either ready or every prerequisite that is missing. "
            "A check the report could not run is absent from the verified "
            "list rather than counted as passed. An agent whose worker is the "
            "bundled fixture is always ready: it needs no binary and no "
            "credential. One on its own CLI needs a romper adapter for it, "
            "the pinned binary with the digest the pin names, a stored "
            "credential, a worker egress plan the loaded firewall rules "
            "enforce, and a handshake with the agent inside the run sandbox. "
            "An account login probe uses the worker's network. An API key "
            "probe uses an empty network namespace. The report prints the "
            "credential kind. 'create' asks the same question, without the "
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
        help="[host] Drive queued runs.",
        description=(
            "[host] Drive the runs of one local root, or of the host, "
            "until it is asked to stop. While it runs, create queues each run "
            "for it, and it starts queued runs oldest first. It sends READY=1 "
            "to NOTIFY_SOCKET once those runs are settled and the run "
            "service answers on its private socket, and on SIGTERM it sends "
            "STOPPING=1, closes every open event stream, settles the runs it "
            "owns and exits 0. A second daemon on the same runs is refused. A "
            "host run's worker runs as the romper-run account, inside the "
            "installed sandbox, in its own systemd scope."
        ),
    )
    daemon_parser.add_argument("--config", type=Path, help=CONFIG_HELP)
    _add_local_root(daemon_parser)
    daemon_parser.add_argument(
        "--json", action="store_true", help="print a refusal as JSON"
    )
    daemon_parser.set_defaults(run=run)

    _register_serve(actions)
    _register_token(actions)
    _register_webhook(actions)


def _register_serve(actions) -> None:
    """`run serve enable|disable|status`: the one tailnet door the run service
    has. `run publish` is Slice 4's word for publishing a run's work, so the
    lifecycle of the service's own entry is named after Serve itself."""
    serve = actions.add_parser(
        "serve",
        help="[host] Publish the run service on the tailnet.",
        description=(
            "[host] Publish, remove or report romper's own Tailscale Serve "
            "entry for the run service. The entry targets the daemon's "
            "private socket, which only root and the Tailscale daemon can "
            f"reach, and the one romper owns is recorded in {SERVE_STATE}: a "
            "port another entry holds is refused, and nothing romper did not "
            "publish is ever changed or removed. Serve answers on the tailnet "
            "addresses alone, and the service is not on the Cloudflare Tunnel."
        ),
    )
    serve_actions = serve.add_subparsers(
        dest="serve_action", required=True, metavar="ACTION"
    )
    for action, help_text in {
        "enable": "Publish romper's own Tailscale HTTPS entry for the runs.",
        "disable": "Remove only the entry romper recorded.",
        "status": "Report the endpoint and whether it is published.",
    }.items():
        one = serve_actions.add_parser(
            action, help="[host] " + help_text, description="[host] " + help_text
        )
        one.add_argument("--json", action="store_true", help="print JSON")
        one.set_defaults(run=run, local_root=None)


def _register_webhook(actions) -> None:
    """`run webhook key rotate` and `run webhook status`: the signing key the
    outgoing deliveries carry, and how the outbox stands. The destination
    itself is config, never an argument: nothing a client or a worker says can
    name where a delivery goes."""
    webhook = actions.add_parser(
        "webhook",
        help="[host] Manage the outgoing webhook key, or read the outbox.",
        description=(
            "[host] Manage the signing key romper's outgoing event deliveries "
            f"carry, in {HOST_WEBHOOK_KEY}, and read how the outbox stands. "
            "The destination, the events and any allowed address come from "
            "[runs.webhooks] in the host's own settings."
        ),
    )
    webhook_actions = webhook.add_subparsers(
        dest="webhook_action", metavar="WEBHOOK_ACTION", required=True
    )
    key = webhook_actions.add_parser(
        "key",
        help="[host] Rotate the webhook signing key.",
        description="[host] Rotate the webhook signing key.",
    )
    key_actions = key.add_subparsers(
        dest="key_action", metavar="KEY_ACTION", required=True
    )
    rotate = key_actions.add_parser(
        "rotate",
        help="[host] Show one new webhook signing key in a private terminal.",
        description=(
            "[host] Write a new signing key and print it once. Every later "
            "delivery is signed with it, so the receiver has to be given this "
            "key before the next event goes out. Redirected input or output is "
            "refused, so no file and no log captures the key."
        ),
    )
    _add_local_root(rotate)
    rotate.add_argument("--json", action="store_true", help="print a refusal as JSON")
    rotate.set_defaults(run=run)

    status = webhook_actions.add_parser(
        "status",
        help="[host] Report the delivery counts and the last failure.",
        description=(
            "[host] Report whether a destination and a key are configured, how "
            "many deliveries are pending, delivered and failed, and why the "
            "last failure failed. Never the key, and never the destination's "
            "own path."
        ),
    )
    _add_local_root(status)
    status.add_argument("--config", type=Path, help=CONFIG_HELP)
    status.add_argument("--json", action="store_true", help="print JSON")
    status.set_defaults(run=run)


def _register_token(actions) -> None:
    """`run token add|list|revoke`: the bearer tokens that reach the run
    service, in their own store. A run token drives no desktop tool, and a
    desktop MCP token reaches no run."""
    token = actions.add_parser(
        "token",
        help="[host] Add, list or revoke a run service token.",
        description=(
            "[host] Manage the bearer tokens that reach the run service. One "
            f"record per token lives in {HOST_TOKENS_DIR}, a store of its own: "
            "a run token drives no desktop tool, and a desktop MCP token "
            "reaches no run."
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
        print(json.dumps(error_body(error)))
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


def _serve_https_port() -> int:
    """The Serve port the host's own settings name for the run service."""
    try:
        return host_config.load(HOST_SETTINGS).runs_https_port
    except host_config.ConfigError:
        raise RunError(
            "invalid_config",
            f"{HOST_SETTINGS} could not be read, so the run service has no "
            "Serve port to publish on",
        ) from None


def _run_serve(args: argparse.Namespace) -> int:
    """Publish, remove or report the run service's own Serve entry.

    Every failure Tailscale or the record can raise answers one way, with no
    host name, port or path in the message: what went wrong is in the
    operator's own terminal, not in a line a script may carry away.
    """
    publish = RunsServe()
    try:
        if args.serve_action == "disable":
            publish.remove()
            print(
                json.dumps({"published": False})
                if args.json
                else "Removed romper's runs Serve entry."
            )
            return 0
        https_port = _serve_https_port()
        if args.serve_action == "status":
            print(json.dumps(publish.status() | {"https_port": https_port}))
            return 0
        endpoint = publish.ensure(https_port)
        print(
            json.dumps({"published": True, "endpoint": endpoint})
            if args.json
            else endpoint
        )
        return 0
    except (host.HostError, subprocess.SubprocessError) as error:
        raise RunError(
            "serve_unavailable",
            "the run service's Tailscale Serve entry could not be read or "
            "changed; check Tailscale and the recorded entry in a private "
            "terminal",
        ) from error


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


def _run_artifacts(args: argparse.Namespace, layout: RunsLayout) -> int:
    """List one run's artifacts, and with --out write the bytes of each
    finished one into the directory the caller named.

    The bytes are read from the root-only file the store names and written
    under the artifact's own name, so nothing a run or a worker chose decides
    a path here. A name already in that directory refuses before anything is
    written, because an artifact is evidence and a second copy of a run's
    recording would quietly replace the first.
    """
    listed = operations.read_artifacts(layout, run_id=args.run_id, caller=LOCAL_CLI)
    entries = listed["artifacts"]
    assert isinstance(entries, list)
    if args.out is None:
        if args.json:
            print(json.dumps(listed))
        else:
            for one in entries:
                assert isinstance(one, dict)
                print(
                    f"{one['artifact_id']} {one['kind']} {one['state']} "
                    f"{one['bytes'] if one['bytes'] is not None else '-'}"
                )
        return 0
    if not args.out.is_dir() or args.out.is_symlink():
        raise RunError("invalid_request", "--out must name an existing directory")
    finished = [one for one in entries if one["state"] == artifacts.STATE_COMPLETE]
    for one in finished:
        target = args.out / artifacts.artifact_name(one["artifact_id"])
        if os.path.lexists(target):
            raise RunError("invalid_request", f"{target} is already there")
    written: list[str] = []
    for one in finished:
        fetched = operations.read_artifact_file(
            layout,
            run_id=args.run_id,
            artifact_id=str(one["artifact_id"]),
            caller=LOCAL_CLI,
        )
        target = args.out / fetched.name
        with fetched.handle as source:
            try:
                fd = os.open(
                    target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
            except FileExistsError:
                raise RunError(
                    "invalid_request", f"{target} is already there"
                ) from None
            with os.fdopen(fd, "wb") as handle:
                shutil.copyfileobj(source, handle)
        written.append(str(target))
    result = {**listed, "written": written}
    if args.json:
        print(json.dumps(result))
    else:
        for path in written:
            print(path)
    return 0


def _emit_credential(
    agent: str, credential: credentials.Credential, *, as_json: bool
) -> int:
    """What a credential command prints: the kind, never the value."""
    if as_json:
        print(json.dumps({"agent": agent, "credential": credential.status}))
    else:
        print(f"{agent} {credential.status}")
    return 0


def _run_credential(
    args: argparse.Namespace,
    layout: RunsLayout,
    target: BoundData | None = None,
) -> int:
    """set, status or clear for one agent's run credential."""
    if args.operation == "status":
        return _emit_credential(
            args.agent,
            credentials.read_credential(layout, args.agent),
            as_json=args.json,
        )
    # Refuse an unsafe store before anything is typed or signed in, so a
    # credential is never asked for when it could not be stored safely.
    credentials.check_store(layout)
    if args.operation == "login":
        return _run_login(args, layout)
    if args.operation == "set" and args.agent != CODEX_WORKER:
        if target is None:
            raise RunError(
                "credential_channel_absent", "this adapter declares no credential file"
            )
        previous = credentials.read_credential(layout, args.agent)
        typed = credentials.read_secret(
            f"{args.agent} account JSON, or Ctrl-D on an empty line to stop "
            "(not shown): ",
            whole=credentials.whole_account,
        )
        try:
            auth = credentials.parse_login_result(typed)
        except RunError:
            raise RunError("invalid_credential", "enter one JSON object") from None
        credentials.bound_files(
            credentials.Credential(
                kind=credentials.CredentialKind.ACCOUNT,
                generation=previous.generation,
                auth=auth,
            ),
            target,
        )
        _audit_credential(args, layout, "account")
        stored = credentials.set_account(
            layout, args.agent, auth, expect_generation=previous.generation
        )
        return _emit_credential(args.agent, stored, as_json=args.json)
    key = (
        credentials.parse_credential_line(
            credentials.read_secret(f"{args.agent} API key (not shown): ")
        )
        if args.operation == "set"
        else None
    )
    _audit_credential(args, layout, "api_key" if key is not None else "none")
    stored = (
        credentials.set_api_key(layout, args.agent, key)
        if key is not None
        else credentials.clear_credential(layout, args.agent)
    )
    return _emit_credential(args.agent, stored, as_json=args.json)


def _audit_credential(args: argparse.Namespace, layout: RunsLayout, kind: str) -> None:
    try:
        RunsAudit(layout).record_credential(
            operation=args.operation, agent=args.agent, kind=kind
        )
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None


def _open_tokens(layout: RunsLayout) -> RunsTokens:
    """This layout's run token store. A local root's state directory is the
    caller's own, so it is created private here; a host's secrets directory
    belongs to the installer and is never created by a command."""
    if layout.mode is RunsMode.LOCAL:
        os.close(layout.open_state_dir(create=True))
    return RunsTokens(layout.tokens_dir)


def _run_webhook(args: argparse.Namespace, layout: RunsLayout) -> int:
    """Rotate the key, or report how the outbox stands."""
    if args.webhook_action == "key":
        # The only copy of the key, on the terminal that asked for it. The
        # file holds it for the sender alone and nothing prints it again.
        try:
            print(webhooks.rotate_key(layout.webhook_key))
        except OSError:
            raise RunError(
                "webhook_unavailable",
                f"{layout.webhook_key} could not be written, so the webhook "
                "signing key is unchanged",
            ) from None
        return 0
    destination = _load_config(args, layout).webhooks
    summary = RunStore(layout).webhook_summary() | {
        "configured": destination is not None,
        "signed": webhooks.read_key(layout.webhook_key) is not None,
        "events": [] if destination is None else sorted(destination.events),
    }
    if args.json:
        print(json.dumps(summary))
        return 0
    print(
        f"configured={summary['configured']} signed={summary['signed']} "
        f"pending={summary['pending']} delivered={summary['delivered']} "
        f"failed={summary['failed']} last_reason={summary['last_reason']}"
    )
    return 0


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


def _run_login(args: argparse.Namespace, layout: RunsLayout) -> int:
    """Sign one agent's own CLI in inside the run sandbox, and store what it
    wrote as that agent's credential.

    The agent's own words reach the operator on stderr, filtered, so the URL
    and the code arrive, nothing else can, and this command's own one line of
    result still stands alone on stdout for a caller that reads it. The
    account file the login ends with never reaches either stream, the audit or
    an argv.
    """
    signed_in = readiness.run_login(
        layout, _load_config(args, layout), args.agent, output=sys.stderr.buffer
    )
    _audit_credential(args, layout, "account")
    stored = credentials.set_account(
        layout,
        args.agent,
        signed_in.auth,
        expect_generation=signed_in.generation,
    )
    return _emit_credential(args.agent, stored, as_json=args.json)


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
            target = None
            # A stored credential can be read and cleared whatever the settings
            # say: an agent taken out of them leaves its credential behind.
            kept = args.operation in ("status", "clear") and (
                credentials.read_credential(layout, args.agent).generation > 0
            )
            if args.agent != CODEX_WORKER and not kept:
                if args.operation == "login":
                    raise RunError(
                        "invalid_credential", "device login is only available for Codex"
                    )
                settings = read_host_settings(layout.settings, layout.trusted_uid)
                agents = (
                    parse_agents_table(settings["runs"]) if "runs" in settings else {}
                )
                agent = agents.get(args.agent)
                if agent is None:
                    raise RunError("unknown_agent", "the run agent is not configured")
                declared = credential_target(ADAPTERS[agent.worker], agent)
                if isinstance(declared, BoundData):
                    target = declared
            return _run_credential(args, layout, target)

        if args.action == "agents":
            layout = _open_layout(args)
            config = _load_config(args, layout)
            # The same functions the route and the tool call, so the three
            # surfaces answer one question with one answer.
            if args.json:
                print(
                    json.dumps(operations.read_agents(layout, config, caller=LOCAL_CLI))
                )
            else:
                for one in operations.agent_reports(layout, config, caller=LOCAL_CLI):
                    for line in one.lines():
                        print(line)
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
            if args.json:
                result = RunStore(layout).show_run(
                    args.run_id,
                    load_queue_config=lambda: (
                        RunsConfig(repos={}, sandbox=None)
                        if args.local_root is not None and args.config is None
                        else _load_config(args, layout)
                    ),
                )
            else:
                result = LocalRunManager(layout).show(args.run_id)
            return _emit_result(result, as_json=args.json)

        if args.action == "events":
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            after_seq = parse_count(args.after_seq)
            if after_seq is None:
                raise RunError(
                    "invalid_cursor",
                    f"--after-seq must be a whole number from 0 to {EVENTS_MAX_CURSOR}",
                )
            limit = parse_count(args.limit)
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
            page = RunStore(layout).list_runs(repo=args.repo, state=args.state)
            if args.json:
                print(json.dumps({"runs": page.runs}))
            else:
                for listed in page.runs:
                    print(_summary(listed))
            if page.has_more:
                print(
                    f"romper: only the newest {RUNS_PAGE_LIMIT} runs are shown",
                    file=sys.stderr,
                )
            return 0

        if args.action in ("stop", "interrupt"):
            layout = _open_layout(args)
            if args.action == "stop":
                return _emit_result(
                    operations.stop(
                        layout, run_id=args.run_id, caller=LOCAL_CLI, wait=True
                    ),
                    as_json=args.json,
                )
            result = operations.interrupt(
                layout, run_id=args.run_id, caller=LOCAL_CLI, wait=True
            )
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
            layout = _open_layout(args)
            if steering:
                result = operations.steer(
                    layout,
                    run_id=args.run_id,
                    prompt=args.prompt,
                    idempotency_key=args.idempotency_key,
                    wait=True,
                    caller=LOCAL_CLI,
                )
                steer = result["steer"]
                assert isinstance(steer, dict)
                print(
                    json.dumps(result)
                    if args.json
                    else f"{args.run_id} steer {steer['seq']} {steer['state']}"
                )
                return 0
            result = operations.queue_turn(
                layout,
                action=Action(args.action),
                run_id=args.run_id,
                prompt=args.prompt,
                idempotency_key=args.idempotency_key,
                wait=args.wait,
                caller=LOCAL_CLI,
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

        if args.action == "artifacts":
            if not valid_run_id(args.run_id):
                raise RunError("invalid_run_id", "run id is invalid")
            layout = _open_layout(args)
            return _run_artifacts(args, layout)

        if args.action == "serve":
            # No layout and no store: Serve is about the host's own door, and
            # the service behind it owns the runs.
            return _run_serve(args)

        if args.action == "daemon":
            layout = _open_layout(args)
            return daemon.serve(layout, _load_config(args, layout))

        if args.action == "webhook":
            if args.webhook_action == "key" and not (
                sys.stdin.isatty() and sys.stdout.isatty()
            ):
                raise RunError(
                    "terminal_required",
                    "run webhook key rotate shows the key once, so it needs a "
                    "private terminal on both input and output",
                )
            layout = _open_layout(args)
            return _run_webhook(args, layout)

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
        created = operations.create(
            layout,
            _load_config(args, layout),
            repo=args.repo,
            agent=args.agent,
            prompt=args.prompt,
            idempotency_key=args.idempotency_key,
            wait=args.wait,
            gui=args.gui,
            caller=LOCAL_CLI,
        )
        return _emit_result(created.run, as_json=args.json)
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

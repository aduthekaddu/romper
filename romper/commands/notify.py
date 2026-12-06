import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

from romper import config, desktop, notify
from romper.provision import host, services

TOPIC_FILE = "ntfy-topic"
TOKEN_FILE = "ntfy-token"
HOOK_STATES = {True: "wired", False: "not wired", None: "unknown"}


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "notify", help="[host] Send phone pushes for agent events."
    )
    actions = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
    actions.add_parser("configure", help="[host] Ask for each missing ntfy secret.")
    actions.add_parser("serve", help="[host] Run the relay for romper-notify.service.")
    hook = actions.add_parser(
        "hook", help="[host] Read an agent event from stdin and send it to the relay."
    )
    hook.add_argument("agent", choices=sorted(notify.AGENT_NAMES))
    hook.add_argument("payload", nargs="?", help="Legacy Codex notify payload.")
    status = actions.add_parser("status", help="[host] Show the relay and hook wiring.")
    status.add_argument("--home", type=Path)
    recent = actions.add_parser(
        "recent", help="[host] List recent pushes on the topic."
    )
    recent.add_argument("--since", default="10m")
    for command in (status, recent):
        command.add_argument("--json", action="store_true")
    for command in actions.choices.values():
        command.set_defaults(run=run)


def _settings() -> config.Config:
    settings = config.load(host.SETTINGS)
    if settings.notify is None:
        raise ValueError("add a [notify] section to romper.toml, then rerun setup")
    return settings


def _read(name: str) -> str:
    return (host.SECRETS / name).read_text(encoding="utf-8").strip()


def _target(settings: config.Config) -> notify.Target:
    token = _read(TOKEN_FILE) if settings.notify.token else None
    return notify.Target(
        settings.notify.server, notify.check_topic(_read(TOPIC_FILE)), token
    )


def _configure() -> None:
    settings = _settings()
    topic = host.secret(TOPIC_FILE, "ntfy topic")
    try:
        notify.check_topic(topic)
    except ValueError:
        (host.SECRETS / TOPIC_FILE).unlink()
        raise
    if settings.notify.token:
        host.secret(TOKEN_FILE, "ntfy access token")
    print("Notifications configured.")


def _serve() -> None:
    settings = _settings()
    relay = notify.Relay(
        notify.SOCKET,
        allowed={0, pwd.getpwnam(desktop.USER).pw_uid},
        limiter=notify.Limiter(),
        deliver=notify.deliverer(_target(settings)),
        hostname=settings.hostname,
        details=settings.notify.details,
    )
    relay.bind()
    print("romper notify relay is listening", file=sys.stderr, flush=True)
    relay.serve()


def _relay_state() -> str:
    result = subprocess.run(
        [
            "systemctl",
            "show",
            "romper-notify.service",
            "--property=LoadState,ActiveState",
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    values = dict(
        line.partition("=")[::2] for line in result.stdout.splitlines() if "=" in line
    )
    if values.get("LoadState") != "loaded":
        return "not-installed"
    return values.get("ActiveState", "unknown")


def _status(args) -> None:
    try:
        romper = pwd.getpwnam(desktop.USER).pw_uid
    except KeyError:
        romper = None
    if os.geteuid() not in (0, romper):
        services.become_root()
    home = args.home or desktop.HOME
    result = {"relay": _relay_state(), "hooks": dict(notify.wiring(home))}
    if args.json:
        print(json.dumps(result))
        return
    print(f"Relay: {result['relay']}")
    for agent, wired in result["hooks"].items():
        print(f"{notify.AGENT_NAMES[agent]} hook: {HOOK_STATES[wired]}")


def _recent(args) -> None:
    messages = notify.recent(_target(_settings()), args.since)
    if args.json:
        print(json.dumps(messages))
        return
    for message in messages:
        print(f"{message['time']}  {message['title']}  {message['click']}")
    if not messages:
        print("No pushes in that window.")


def _hook(args) -> None:
    if args.agent == "codex" and args.payload is not None:
        raw = args.payload
    elif sys.stdin.isatty():
        return
    else:
        raw = sys.stdin.buffer.read(notify.MAX_PAYLOAD + 1)
    event = notify.hook_event(args.agent, raw)
    if event is not None:
        notify.send(event)


def run(args) -> int:
    if args.action == "hook":
        # A broken relay must never fail or stall the agent that ran the hook.
        try:
            _hook(args)
        except (OSError, ValueError):
            return 0
        return 0
    try:
        if args.action == "status":
            _status(args)
            return 0
        services.become_root()
        if args.action == "configure":
            _configure()
        elif args.action == "serve":
            _serve()
        else:
            _recent(args)
        return 0
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        host.HostError,
        services.ServiceError,
        notify.NotifyError,
    ) as error:
        print(f"romper: notify {args.action} failed: {error}", file=sys.stderr)
        return 1

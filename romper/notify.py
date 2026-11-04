"""Turn agent waiting events into phone pushes through a root relay that alone holds the topic."""

import json
import os
import re
import shlex
import socket
import stat
import struct
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SOCKET = Path("/run/romper-notify/notify.sock")
MACHINE = "host"
MAX_LINE = 2048
SAID_MAX = 120
TRANSCRIPT_TAIL = 256 * 1024
MAX_PAYLOAD = 1 << 20
INTERVAL = 30.0
TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")
SINCE = re.compile(r"[1-9][0-9]{0,3}[smhd]")
TOOL = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
SESSION = re.compile(r"[0-9a-f]{4}")
PERMISSION = re.compile(r"needs your permission to use (\S+)$")
INPUT_KEYS = ("command", "file_path", "path", "url", "pattern", "query", "description")
AGENT_NAMES = {
    "claude": "Claude Code",
    "codex": "Codex",
    "grok": "Grok Build",
    "opencode": "OpenCode",
    "hermes": "Hermes Agent",
    "cursor-agent": "Cursor Agent",
    "agy": "Antigravity",
    "custom": "Custom agent",
}
EVENT_ACTIONS = {
    "permission": "needs permission",
    "idle": "is waiting for you",
    "turn-done": "finished a turn",
    "failed": "failed",
}
TITLES = {
    (agent, kind): f"{name} {action}"
    for agent, name in AGENT_NAMES.items()
    for kind, action in EVENT_ACTIONS.items()
}
TITLES["codex", "turn-done"] = "Codex is waiting for you"
CLAUDE_KINDS = {
    "permission_prompt": "permission",
    "idle_prompt": "idle",
    "elicitation_dialog": "idle",
}
HOOK_CONFIGS = {
    "claude": Path(".claude/settings.json"),
    "codex": Path(".codex/config.toml"),
    "grok": Path(".grok/config.toml"),
    "cursor-agent": Path(".cursor/hooks.json"),
    "agy": Path(".gemini/config/hooks.json"),
}


class NotifyError(RuntimeError):
    pass


def clean(text: str, limit: int = SAID_MAX) -> str:
    flat = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _valid_text(value: str, limit: int) -> bool:
    return 0 < len(value) <= limit and all(ch.isprintable() for ch in value)


@dataclass(frozen=True)
class Event:
    agent: str
    kind: str
    tool: str | None = None
    project: str | None = None
    session: str | None = None
    said: str | None = None

    def __post_init__(self):
        if (self.agent, self.kind) not in TITLES:
            raise ValueError("event is not in the message table")
        if (
            (self.tool is not None and not TOOL.fullmatch(self.tool))
            or (
                self.project is not None
                and (not _valid_text(self.project, 64) or "/" in self.project)
            )
            or (self.session is not None and not SESSION.fullmatch(self.session))
            or (self.said is not None and not _valid_text(self.said, SAID_MAX))
        ):
            raise ValueError("event detail is outside its pattern")

    def line(self) -> bytes:
        fields = {k: v for k, v in vars(self).items() if v is not None}
        return json.dumps(fields, ensure_ascii=False).encode() + b"\n"


@dataclass(frozen=True)
class Push:
    title: str
    message: str
    click: str


@dataclass(frozen=True)
class Target:
    server: str
    topic: str
    token: str | None


def _json(raw: bytes | str) -> dict | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _project(cwd: object) -> str | None:
    if not isinstance(cwd, str) or not cwd.strip("/"):
        return None
    name = clean(os.path.basename(cwd.rstrip("/")), 64)
    return name or None


def _session(value: object) -> str | None:
    digits = re.sub(r"[^0-9a-f]", "", value.lower()) if isinstance(value, str) else ""
    return digits[:4] if len(digits) >= 4 else None


def _said(text: object) -> str | None:
    return (clean(text) or None) if isinstance(text, str) else None


def _transcript_tail(path: object) -> list[dict]:
    if not isinstance(path, str):
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - TRANSCRIPT_TAIL))
            lines = handle.read().splitlines()
    except OSError:
        return []
    return [row for line in lines if (row := _json(line))]


def _blocks(row: dict) -> list[dict]:
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return (
        [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    )


def _pending_input(rows: list[dict], tool: str | None) -> str | None:
    for row in reversed(rows):
        if row.get("type") != "assistant":
            continue
        for block in reversed(_blocks(row)):
            if block.get("type") != "tool_use" or block.get("name") != tool:
                continue
            given = block.get("input") if isinstance(block.get("input"), dict) else {}
            for key in INPUT_KEYS:
                if isinstance(given.get(key), str):
                    return _said(given[key])
            return None
    return None


def _last_reply(rows: list[dict]) -> str | None:
    for row in reversed(rows):
        if row.get("type") != "assistant":
            continue
        texts = [b.get("text") for b in _blocks(row) if b.get("type") == "text"]
        texts = [text for text in texts if isinstance(text, str) and text.strip()]
        if texts:
            return _said(texts[-1])
    return None


def claude_event(raw: bytes | str) -> Event | None:
    payload = _json(raw)
    if not payload or payload.get("hook_event_name") != "Notification":
        return None
    notification = payload.get("notification_type")
    kind = CLAUDE_KINDS.get(notification) if isinstance(notification, str) else None
    if not kind:
        return None
    message = payload.get("message")
    match = PERMISSION.search(message) if isinstance(message, str) else None
    tool = match[1] if match and TOOL.fullmatch(match[1]) else None
    rows = _transcript_tail(payload.get("transcript_path"))
    said = _pending_input(rows, tool) if kind == "permission" else _last_reply(rows)
    return Event(
        "claude",
        kind,
        tool=tool if kind == "permission" else None,
        project=_project(payload.get("cwd")),
        session=_session(payload.get("session_id")),
        said=said,
    )


def codex_event(raw: bytes | str) -> Event | None:
    payload = _json(raw)
    if not payload or payload.get("type") != "agent-turn-complete":
        return None
    return Event(
        "codex",
        "turn-done",
        project=_project(payload.get("cwd")),
        session=_session(payload.get("thread-id")),
        said=_said(payload.get("last-assistant-message")),
    )


def hook_event(agent: str, raw: bytes | str) -> Event | None:
    if len(raw) > MAX_PAYLOAD:
        return None
    payload = _json(raw)
    if payload is None:
        return None
    if agent == "claude" and payload.get("hook_event_name") == "Notification":
        return claude_event(raw)
    if agent == "codex" and payload.get("type") == "agent-turn-complete":
        return codex_event(raw)
    if "agent" in payload or "kind" not in payload:
        return None
    return _event({"agent": agent, **payload})


def push_for(event: Event, hostname: str, details: bool = False) -> Push:
    title = TITLES[event.agent, event.kind]
    if not details:
        return Push(title, MACHINE, f"https://{hostname}/")
    if event.tool:
        title = f"{title} to use {event.tool}"
    where = " ".join(
        part for part in (event.project, event.session and f"#{event.session}") if part
    )
    lines = [f"{where} on {MACHINE}" if where else MACHINE]
    if event.said:
        lines.append(event.said)
    return Push(title, "\n".join(lines), f"https://{hostname}/")


class Limiter:
    def __init__(
        self, interval: float = INTERVAL, clock: Callable[[], float] = time.monotonic
    ):
        self.interval = interval
        self.clock = clock
        self.last: dict[str, float] = {}

    def allow(self, event: Event) -> bool:
        now = self.clock()
        previous = self.last.get(event.agent)
        if previous is not None and now - previous < self.interval:
            return False
        self.last[event.agent] = now
        return True


def check_topic(topic: str) -> str:
    if not TOPIC.fullmatch(topic):
        raise ValueError("the ntfy topic may hold only letters, digits, - and _")
    return topic


def _request(target: Target, url: str, **kwargs) -> urllib.request.Request:
    request = urllib.request.Request(url, **kwargs)
    if target.token:
        request.add_header("Authorization", f"Bearer {target.token}")
    return request


def _open(urlopen, request) -> bytes:
    try:
        with urlopen(request, timeout=10) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        raise NotifyError(f"ntfy answered HTTP {error.code}") from None
    except (urllib.error.URLError, OSError):
        raise NotifyError("ntfy could not be reached") from None


def publish(push: Push, target: Target, urlopen=urllib.request.urlopen) -> None:
    body = {
        "topic": target.topic,
        "title": push.title,
        "message": push.message,
        "click": push.click,
    }
    request = _request(
        target,
        f"{target.server}/",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    _open(urlopen, request)


def recent(target: Target, since: str, urlopen=urllib.request.urlopen) -> list[dict]:
    if not SINCE.fullmatch(since):
        raise ValueError("since must look like 30s, 10m, 2h or 1d")
    url = f"{target.server}/{target.topic}/json?poll=1&since={since}"
    body = _open(urlopen, _request(target, url))
    messages = []
    for line in body.splitlines():
        row = _json(line)
        if row and row.get("event") == "message" and type(row.get("time")) is int:
            messages.append(
                {
                    "time": datetime.fromtimestamp(row["time"], UTC).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "title": str(row.get("title", "")),
                    "click": str(row.get("click", "")),
                }
            )
    return messages


def peer_uid(conn: socket.socket) -> int:
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", raw)[1]


def decode(line: bytes) -> Event:
    return _event(_json(line))


def _event(payload: dict | None) -> Event:
    if (
        payload is None
        or not {"agent", "kind"} <= set(payload) <= set(Event.__dataclass_fields__)
        or not all(isinstance(value, str) for value in payload.values())
    ):
        raise ValueError("relay input is not an event")
    return Event(**payload)


class Relay:
    def __init__(
        self,
        path: Path,
        *,
        allowed: set[int],
        limiter: Limiter,
        deliver: Callable[[Push], None],
        hostname: str,
        details: bool = False,
        peer: Callable[[socket.socket], int] = peer_uid,
    ):
        self.path = path
        self.allowed = allowed
        self.limiter = limiter
        self.deliver = deliver
        self.hostname = hostname
        self.details = details
        self.peer = peer
        self.server: socket.socket | None = None

    def bind(self) -> None:
        self.path.unlink(missing_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.path))
        os.chmod(self.path, 0o660)
        server.listen(16)
        server.settimeout(0.2)
        self.server = server

    def handle(self, conn: socket.socket) -> dict:
        if self.peer(conn) not in self.allowed:
            return {"accepted": False, "reason": "forbidden"}
        conn.settimeout(2)
        data = b""
        while b"\n" not in data and len(data) <= MAX_LINE:
            chunk = conn.recv(MAX_LINE + 1)
            if not chunk:
                break
            data += chunk
        line = data.split(b"\n", 1)[0]
        if len(line) > MAX_LINE:
            return {"accepted": False, "reason": "invalid"}
        try:
            event = decode(line)
        except ValueError:
            return {"accepted": False, "reason": "invalid"}
        if not self.limiter.allow(event):
            return {"accepted": False, "reason": "rate-limited"}
        push = push_for(event, self.hostname, self.details)
        threading.Thread(target=self.deliver, args=(push,), daemon=True).start()
        return {"accepted": True}

    def serve(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        try:
            while not stop.is_set():
                try:
                    conn, _ = self.server.accept()
                except TimeoutError:
                    continue
                with conn:
                    try:
                        reply = self.handle(conn)
                        conn.sendall(json.dumps(reply).encode() + b"\n")
                    except OSError:
                        continue
        finally:
            self.server.close()
            self.path.unlink(missing_ok=True)


def send(event: Event, path: Path | None = None, timeout: float = 3.0) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path or SOCKET))
        client.sendall(event.line())
        reply = client.makefile("rb").readline(MAX_LINE)
    return _json(reply) or {"accepted": False, "reason": "no reply"}


def deliverer(target: Target) -> Callable[[Push], None]:
    def deliver(push: Push) -> None:
        try:
            publish(push, target)
        except NotifyError as error:
            print(f"push failed: {error}", file=sys.stderr, flush=True)

    return deliver


def _hook_settings(home: Path, path: Path) -> dict | None:
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(home, directory)
        stack.callback(os.close, parent)
        for component in path.parts[:-1]:
            parent = os.open(component, directory, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(MAX_PAYLOAD + 1)
    if len(raw) > MAX_PAYLOAD:
        return None
    return tomllib.loads(raw.decode()) if path.suffix == ".toml" else _json(raw) or {}


def _hook_commands(events: object) -> Iterator[list[str]]:
    if not isinstance(events, dict) or events.get("enabled") is False:
        return
    for groups in events.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            hooks = group.get("hooks", [group])
            if not isinstance(hooks, list):
                continue
            for hook in hooks:
                if (
                    isinstance(hook, dict)
                    and hook.get("type", "command") == "command"
                    and hook.get("enabled") is not False
                    and hook.get("disabled") is not True
                    and isinstance(command := hook.get("command"), str)
                ):
                    try:
                        yield shlex.split(command)
                    except ValueError:
                        continue


def _configured_hook(home: Path, agent: str, path: Path) -> bool | None:
    try:
        settings = _hook_settings(home, path)
    except (FileNotFoundError, ValueError, RecursionError):
        return False
    except OSError:
        return None
    if settings is None:
        return None
    expected = [
        [program, "notify", "hook", agent]
        for program in ("romper", "/opt/romper/bin/romper")
    ]
    if agent == "codex":
        return settings.get("notify") in expected
    hooks = settings.get("hooks")
    if agent == "agy":
        event_tables = settings.values()
    elif agent == "claude":
        # romper's Claude reader accepts only Notification payloads.
        notification = hooks.get("Notification") if isinstance(hooks, dict) else None
        event_tables = [{"Notification": notification}]
    else:
        event_tables = [hooks]
    return any(
        command in expected
        for events in event_tables
        for command in _hook_commands(events)
    )


def wiring(home: Path) -> Mapping[str, bool | None]:
    return {
        agent: _configured_hook(home, agent, HOOK_CONFIGS[agent])
        if agent in HOOK_CONFIGS
        else None
        for agent in AGENT_NAMES
        if agent != "custom"
    }

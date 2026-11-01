"""Turn agent waiting events into phone pushes through a root relay that alone holds the topic."""

import json
import os
import re
import shlex
import socket
import struct
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SOCKET = Path("/run/romper-notify/notify.sock")
MACHINE = "host"
MAX_LINE = 512
MAX_PAYLOAD = 1 << 20
INTERVAL = 30.0
TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")
SINCE = re.compile(r"[1-9][0-9]{0,3}[smhd]")
TITLES = {
    ("claude", "permission"): "Claude Code needs permission",
    ("claude", "idle"): "Claude Code is waiting for you",
    ("codex", "turn-done"): "Codex is waiting for you",
}
CLAUDE_KINDS = {
    "permission_prompt": "permission",
    "idle_prompt": "idle",
    "elicitation_dialog": "idle",
}
HOOK_COMMANDS = {
    agent: [
        ["romper", "notify", "hook", agent],
        ["/opt/romper/bin/romper", "notify", "hook", agent],
    ]
    for agent in ("claude", "codex")
}


class NotifyError(RuntimeError):
    pass


@dataclass(frozen=True)
class Event:
    agent: str
    kind: str

    def __post_init__(self):
        if (self.agent, self.kind) not in TITLES:
            raise ValueError("event is not in the message table")

    def line(self) -> bytes:
        return json.dumps({"agent": self.agent, "kind": self.kind}).encode() + b"\n"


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
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def claude_event(raw: bytes | str) -> Event | None:
    payload = _json(raw)
    if not payload or payload.get("hook_event_name") != "Notification":
        return None
    kind = CLAUDE_KINDS.get(payload.get("notification_type"))
    return Event("claude", kind) if kind else None


def codex_event(raw: bytes | str) -> Event | None:
    payload = _json(raw)
    if not payload or payload.get("type") != "agent-turn-complete":
        return None
    return Event("codex", "turn-done")


def push_for(event: Event, hostname: str) -> Push:
    return Push(TITLES[event.agent, event.kind], MACHINE, f"https://{hostname}/")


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
    request = _request(
        target,
        f"{target.server}/{target.topic}",
        data=push.message.encode(),
        method="POST",
        headers={"Title": push.title, "Click": push.click},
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
    payload = _json(line)
    if (
        payload is None
        or set(payload) != {"agent", "kind"}
        or not all(isinstance(value, str) for value in payload.values())
    ):
        raise ValueError("relay input is not an event")
    return Event(payload["agent"], payload["kind"])


class Relay:
    def __init__(
        self,
        path: Path,
        *,
        allowed: set[int],
        limiter: Limiter,
        deliver: Callable[[Push], None],
        hostname: str,
        peer: Callable[[socket.socket], int] = peer_uid,
    ):
        self.path = path
        self.allowed = allowed
        self.limiter = limiter
        self.deliver = deliver
        self.hostname = hostname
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
        push = push_for(event, self.hostname)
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


def _claude_wired(path: Path) -> bool:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        groups = settings["hooks"]["Notification"]
        commands = [hook["command"] for group in groups for hook in group["hooks"]]
        return any(shlex.split(c) in HOOK_COMMANDS["claude"] for c in commands)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _codex_wired(path: Path) -> bool:
    try:
        settings = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return settings.get("notify") in HOOK_COMMANDS["codex"]


def wiring(home: Path) -> Mapping[str, bool]:
    return {
        "claude": _claude_wired(home / ".claude" / "settings.json"),
        "codex": _codex_wired(home / ".codex" / "config.toml"),
    }

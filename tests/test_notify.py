import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import urllib.error
from pathlib import Path

import pytest

from romper import config, notify
from romper.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "notify"
HOSTNAME = "romper.example.com"
TARGET = notify.Target("https://ntfy.example.com", "TOPIC-proof-1", None)
ROMPER = 4242
ACCESS = {
    "access": {"hostname": HOSTNAME, "zone": "example.com", "email": "you@example.com"}
}


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.mark.parametrize(
    ("name", "kind"),
    [("claude-permission.json", "permission"), ("claude-idle.json", "idle")],
)
def test_claude_waiting_notifications_become_events(name, kind):
    event = notify.claude_event(fixture(name))
    assert (event.agent, event.kind) == ("claude", kind)


@pytest.mark.parametrize(
    "payload",
    [
        fixture("claude-other.json"),
        b"not json",
        b"[]",
        json.dumps({"hook_event_name": "Stop", "notification_type": "idle_prompt"}),
    ],
)
def test_claude_payloads_that_do_not_wait_send_nothing(payload):
    assert notify.claude_event(payload) is None


def test_codex_turn_complete_becomes_an_event():
    event = notify.codex_event(fixture("codex-turn-complete.json").decode())
    assert (event.agent, event.kind) == ("codex", "turn-done")


@pytest.mark.parametrize(
    "payload", [fixture("codex-other.json").decode(), "not json", "[]", ""]
)
def test_codex_payloads_that_do_not_wait_send_nothing(payload):
    assert notify.codex_event(payload) is None


def test_events_outside_the_message_table_are_rejected():
    with pytest.raises(ValueError):
        notify.Event("codex", "other")


@pytest.mark.parametrize(
    ("event", "title"),
    [
        (notify.Event("claude", "permission"), "Claude Code needs permission"),
        (notify.Event("claude", "idle"), "Claude Code is waiting for you"),
        (notify.Event("codex", "turn-done"), "Codex is waiting for you"),
    ],
)
def test_push_text_comes_from_the_message_table(event, title):
    assert notify.push_for(event, HOSTNAME) == notify.Push(
        title, "host", f"https://{HOSTNAME}/"
    )


def _strings(value) -> list[str]:
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return [value] if isinstance(value, str) else []


@pytest.mark.parametrize(
    "name", ["claude-permission.json", "claude-idle.json", "codex-turn-complete.json"]
)
def test_pushes_never_carry_payload_text(name):
    raw = fixture(name)
    payload = json.loads(raw)
    event = notify.claude_event(raw) or notify.codex_event(raw.decode())
    push = notify.push_for(event, HOSTNAME)
    for field in (push.title, push.message, push.click):
        for value in _strings(payload):
            if len(value) > 4:
                assert value not in field, f"{value!r} reached a push"


def _claude_payload(name: str, **changes) -> bytes:
    payload = json.loads(fixture(name)) | changes
    return json.dumps(payload).encode()


def test_claude_permission_carries_tool_project_session_and_command():
    raw = _claude_payload(
        "claude-permission.json",
        session_id="3f2a9c1e-0000-4000-8000-000000000001",
        transcript_path=str(FIXTURES / "claude-transcript-pending.jsonl"),
    )
    assert notify.claude_event(raw) == notify.Event(
        "claude",
        "permission",
        tool="Bash",
        project="project-secret-name",
        session="3f2a",
        said="rm -rf build && make all",
    )


def test_claude_idle_says_the_last_reply():
    raw = _claude_payload(
        "claude-idle.json", transcript_path=str(FIXTURES / "claude-transcript.jsonl")
    )
    said = notify.claude_event(raw).said
    assert said == "All 12 tests pass. Should I open a pull request for this change?"


def test_claude_events_still_send_without_a_transcript(tmp_path):
    raw = _claude_payload(
        "claude-idle.json", transcript_path=str(tmp_path / "gone.jsonl")
    )
    event = notify.claude_event(raw)
    assert (event.kind, event.said, event.project) == (
        "idle",
        None,
        "project-secret-name",
    )


def test_codex_turn_carries_project_session_and_last_reply():
    event = notify.codex_event(fixture("codex-turn-complete.json").decode())
    assert (event.project, event.session, event.said) == (
        "project-secret-name",
        "b5f6",
        "Rename complete with secret-reply-text.",
    )


def test_said_is_flattened_cleaned_and_capped():
    said = notify.clean("line one\n\tline\x07 two " + "x" * 300)
    assert said.startswith("line one line two x")
    assert len(said) == notify.SAID_MAX
    assert said.endswith("…")
    assert all(ch.isprintable() for ch in said)


@pytest.mark.parametrize(
    "changes",
    [
        {"tool": "Bash; rm"},
        {"project": "a/b"},
        {"project": "x" * 65},
        {"session": "zzzz"},
        {"said": "two\nlines"},
        {"said": "x" * 200},
    ],
)
def test_events_reject_details_outside_their_patterns(changes):
    with pytest.raises(ValueError):
        notify.Event("claude", "permission", **changes)


def test_the_largest_event_fits_the_relay_line_limit():
    event = notify.Event(
        "claude",
        "permission",
        tool="Bash",
        project="😀" * 64,
        session="abcd",
        said="😀" * notify.SAID_MAX,
    )
    line = event.line()
    assert len(line) <= notify.MAX_LINE
    assert notify.decode(line) == event


def test_detailed_push_names_the_tool_project_session_and_text():
    event = notify.Event(
        "claude",
        "permission",
        tool="Bash",
        project="romper",
        session="3f2a",
        said="npm test",
    )
    assert notify.push_for(event, HOSTNAME, details=True) == notify.Push(
        "Claude Code needs permission to use Bash",
        "romper #3f2a on host\nnpm test",
        f"https://{HOSTNAME}/",
    )


def test_details_stay_out_of_the_push_when_turned_off():
    event = notify.Event(
        "claude",
        "permission",
        tool="Bash",
        project="romper",
        session="3f2a",
        said="npm test",
    )
    assert notify.push_for(event, HOSTNAME) == notify.Push(
        "Claude Code needs permission", "host", f"https://{HOSTNAME}/"
    )


def test_limiter_allows_one_push_per_agent_every_30_seconds():
    now = [100.0]
    limiter = notify.Limiter(clock=lambda: now[0])
    claude = notify.Event("claude", "permission")
    assert limiter.allow(claude)
    now[0] = 129.9
    assert not limiter.allow(notify.Event("claude", "idle"))
    assert limiter.allow(notify.Event("codex", "turn-done"))
    now[0] = 130.0
    assert limiter.allow(claude)


class Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Opener:
    def __init__(self, body: bytes = b"{}", error: Exception | None = None):
        self.requests = []
        self.body = body
        self.error = error

    def __call__(self, request, timeout):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return Response(self.body)


def test_publish_posts_the_push_as_json_to_the_server():
    opener = Opener()
    push = notify.Push(
        "Codex is waiting for you", "romper #b5f6 on host\nDone ✓", "https://x/"
    )
    notify.publish(push, TARGET, urlopen=opener)
    [request] = opener.requests
    assert request.full_url == "https://ntfy.example.com/"
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {
        "topic": "TOPIC-proof-1",
        "title": "Codex is waiting for you",
        "message": "romper #b5f6 on host\nDone ✓",
        "click": "https://x/",
    }
    assert request.get_header("Authorization") is None


def test_publish_sends_the_token_only_when_set():
    opener = Opener()
    target = notify.Target(TARGET.server, TARGET.topic, "tk_proof")
    notify.publish(
        notify.push_for(notify.Event("codex", "turn-done"), HOSTNAME),
        target,
        urlopen=opener,
    )
    assert opener.requests[0].get_header("Authorization") == "Bearer tk_proof"


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError(
            "https://ntfy.example.com/TOPIC-proof-1", 403, "Forbidden", {}, None
        ),
        urllib.error.URLError("no route to ntfy.example.com/TOPIC-proof-1"),
    ],
)
def test_publish_failures_hide_the_topic_and_token(error):
    target = notify.Target(TARGET.server, TARGET.topic, "tk_proof")
    push = notify.push_for(notify.Event("codex", "turn-done"), HOSTNAME)
    with pytest.raises(notify.NotifyError) as raised:
        notify.publish(push, target, urlopen=Opener(error=error))
    assert "TOPIC-proof-1" not in str(raised.value)
    assert "tk_proof" not in str(raised.value)


def test_recent_lists_messages_from_the_poll_stream():
    opener = Opener(fixture("ntfy-poll.jsonl"))
    assert notify.recent(TARGET, "10m", urlopen=opener) == [
        {
            "time": "2026-11-01T21:53:30Z",
            "title": "Claude Code needs permission",
            "click": f"https://{HOSTNAME}/",
        },
        {
            "time": "2026-11-01T21:53:50Z",
            "title": "Codex is waiting for you",
            "click": f"https://{HOSTNAME}/",
        },
    ]
    url = opener.requests[0].full_url
    assert url == "https://ntfy.example.com/TOPIC-proof-1/json?poll=1&since=10m"


@pytest.mark.parametrize("since", ["10 m", "1;x", "", "99999m"])
def test_recent_rejects_a_bad_duration(since):
    with pytest.raises(ValueError):
        notify.recent(TARGET, since, urlopen=Opener())


@pytest.mark.parametrize("topic", ["", "has space", "a/b", "x" * 65, "TOPIC\n"])
def test_bad_topics_are_rejected(topic):
    with pytest.raises(ValueError):
        notify.check_topic(topic)


class Relay:
    def __init__(self, path: Path, peer_uid: int = ROMPER, details: bool = False):
        self.path = path
        self.peer_uid = peer_uid
        self.pushes = []
        self.delivered = threading.Event()
        self.stop = threading.Event()
        self.relay = notify.Relay(
            path,
            allowed={ROMPER},
            limiter=notify.Limiter(),
            deliver=self.deliver,
            hostname=HOSTNAME,
            details=details,
            peer=lambda conn: self.peer_uid,
        )
        self.relay.bind()
        self.thread = threading.Thread(target=self.relay.serve, args=(self.stop,))
        self.thread.start()

    def deliver(self, push):
        self.pushes.append(push)
        self.delivered.set()

    def raw(self, data: bytes) -> dict:
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(self.path))
            client.sendall(data)
            return json.loads(client.makefile("rb").readline())

    def close(self):
        self.stop.set()
        self.thread.join(5)


@pytest.fixture
def relay():
    directory = Path(tempfile.mkdtemp(prefix="rn", dir="/tmp"))
    server = Relay(directory / "notify.sock")
    yield server
    server.close()
    shutil.rmtree(directory)


@pytest.fixture
def detailed_relay():
    directory = Path(tempfile.mkdtemp(prefix="rn", dir="/tmp"))
    server = Relay(directory / "notify.sock", details=True)
    yield server
    server.close()
    shutil.rmtree(directory)


def test_relay_delivers_details_when_turned_on(detailed_relay):
    event = notify.Event(
        "codex", "turn-done", project="romper", session="b5f6", said="All done."
    )
    assert notify.send(event, detailed_relay.path) == {"accepted": True}
    assert detailed_relay.delivered.wait(2)
    assert detailed_relay.pushes == [
        notify.Push(
            "Codex is waiting for you",
            "romper #b5f6 on host\nAll done.",
            f"https://{HOSTNAME}/",
        )
    ]


def test_relay_socket_is_group_writable_only(relay):
    assert relay.path.stat().st_mode & 0o777 == 0o660


def test_relay_accepts_an_event_and_delivers_its_push(relay):
    reply = notify.send(notify.Event("claude", "permission"), relay.path)
    assert reply == {"accepted": True}
    assert relay.delivered.wait(2)
    assert relay.pushes == [
        notify.Push("Claude Code needs permission", "host", f"https://{HOSTNAME}/")
    ]


def test_relay_rate_limits_each_agent(relay):
    notify.send(notify.Event("claude", "permission"), relay.path)
    second = notify.send(notify.Event("claude", "idle"), relay.path)
    assert second == {"accepted": False, "reason": "rate-limited"}
    assert relay.delivered.wait(2)
    assert len(relay.pushes) == 1


def test_relay_refuses_other_users(relay):
    relay.peer_uid = ROMPER + 1
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(relay.path))
        with client.makefile("rb") as response:
            reply = json.loads(response.readline())
    assert reply == {"accepted": False, "reason": "forbidden"}
    assert not relay.delivered.wait(0.3)


@pytest.mark.parametrize(
    "line",
    [
        b'{"agent": "claude", "kind": "permission", "text": "x"}\n',
        b'{"agent": "claude", "kind": "permission", "tool": "Bash\\nX"}\n',
        b'{"agent": "claude", "kind": "permission", "project": 5}\n',
        b'{"agent": "claude", "kind": "other"}\n',
        b"[]\n",
        b"not json\n",
        b'{"agent": "claude", "kind": "permission", "said": "' + b"p" * 3000 + b'"}\n',
    ],
)
def test_relay_rejects_anything_but_an_event(relay, line):
    assert relay.raw(line) == {"accepted": False, "reason": "invalid"}
    assert not relay.delivered.wait(0.2)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED is Linux")
def test_peer_uid_reads_the_connected_user():
    left, right = socket.socketpair(socket.AF_UNIX)
    with left, right:
        assert notify.peer_uid(left) == os.getuid()


def _stdin(monkeypatch, data: bytes):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))


def test_hook_exits_zero_and_silent_without_a_relay(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(notify, "SOCKET", tmp_path / "missing.sock")
    _stdin(monkeypatch, fixture("claude-permission.json"))
    assert main(["notify", "hook", "claude"]) == 0
    assert capsys.readouterr() == ("", "")


def test_hook_sends_claude_events_to_the_relay(monkeypatch, capsys, relay):
    monkeypatch.setattr(notify, "SOCKET", relay.path)
    _stdin(monkeypatch, fixture("claude-idle.json"))
    assert main(["notify", "hook", "claude"]) == 0
    assert relay.delivered.wait(2)
    assert relay.pushes[0].title == "Claude Code is waiting for you"
    assert capsys.readouterr().out == ""


def test_hook_sends_claude_details_to_a_detailed_relay(
    monkeypatch, capsys, detailed_relay
):
    monkeypatch.setattr(notify, "SOCKET", detailed_relay.path)
    payload = _claude_payload(
        "claude-permission.json",
        transcript_path=str(FIXTURES / "claude-transcript-pending.jsonl"),
    )
    _stdin(monkeypatch, payload)
    assert main(["notify", "hook", "claude"]) == 0
    assert detailed_relay.delivered.wait(2)
    push = detailed_relay.pushes[0]
    assert push.title == "Claude Code needs permission to use Bash"
    assert push.message == "project-secret-name #0000 on host\nrm -rf build && make all"
    assert capsys.readouterr().out == ""


def test_hook_sends_codex_events_from_the_last_argument(monkeypatch, capsys, relay):
    monkeypatch.setattr(notify, "SOCKET", relay.path)
    payload = fixture("codex-turn-complete.json").decode()
    assert main(["notify", "hook", "codex", payload]) == 0
    assert relay.delivered.wait(2)
    assert relay.pushes[0].title == "Codex is waiting for you"
    assert capsys.readouterr().out == ""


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


@pytest.mark.parametrize(
    ("kind", "description"),
    [
        ("permission", "needs permission"),
        ("idle", "is waiting for you"),
        ("turn-done", "finished a turn"),
        ("failed", "failed"),
    ],
)
def test_each_agent_can_send_a_shared_hook_event(
    monkeypatch, capsys, kind, description
):
    sent = []
    monkeypatch.setattr(notify, "send", sent.append)
    for agent, name in AGENT_NAMES.items():
        _stdin(monkeypatch, json.dumps({"kind": kind, "said": "private"}).encode())
        assert main(["notify", "hook", agent]) == 0
        assert sent, agent
        event = notify.decode(sent.pop().line())
        assert (event.agent, event.kind) == (agent, kind)
        title = (
            "Codex is waiting for you"
            if (agent, kind) == ("codex", "turn-done")
            else f"{name} {description}"
        )
        assert notify.push_for(event, HOSTNAME) == notify.Push(
            title, "host", f"https://{HOSTNAME}/"
        )
        assert sent == []
    assert capsys.readouterr() == ("", "")


def test_limiter_handles_every_agent_independently():
    limiter = notify.Limiter(clock=lambda: 0)
    for agent in AGENT_NAMES:
        first = notify.Event(agent, "idle")
        second = notify.Event(agent, "failed")
        assert limiter.allow(first)
        assert not limiter.allow(second)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b'{"kind":"failed","agent":"codex"}', id="spoofed-agent"),
        pytest.param(b'{"kind":"idle","project":5}', id="bad-detail"),
        pytest.param(
            b'{"kind":"idle","said":"' + b"x" * (1 << 20) + b'"}',
            id="oversized-field",
        ),
        pytest.param(
            b'{"kind":"failed"}' + b" " * (1 << 20) + b"garbage",
            id="oversized-valid-prefix",
        ),
    ],
)
def test_shared_hook_rejects_invalid_payloads(monkeypatch, payload):
    sent = []
    monkeypatch.setattr(notify, "send", sent.append)
    _stdin(monkeypatch, payload)
    assert main(["notify", "hook", "custom"]) == 0
    assert sent == []


def test_hook_sends_nothing_for_other_payloads(monkeypatch, relay):
    monkeypatch.setattr(notify, "SOCKET", relay.path)
    assert main(["notify", "hook", "codex", fixture("codex-other.json").decode()]) == 0
    _stdin(monkeypatch, b"garbage")
    assert main(["notify", "hook", "claude"]) == 0
    assert not relay.delivered.wait(0.3)


def test_status_reads_the_romper_home_by_default(monkeypatch, capsys, tmp_path):
    from romper import desktop
    from romper.commands import notify as command

    monkeypatch.setattr(
        desktop,
        "HOME",
        _home(tmp_path, _claude("romper notify hook claude"), None),
    )
    monkeypatch.setattr(command, "_relay_state", lambda: "active")
    rerun = []
    monkeypatch.setattr(command.services, "become_root", lambda: rerun.append(True))
    monkeypatch.setattr(command.os, "geteuid", lambda: 4321)
    assert main(["notify", "status", "--json"]) == 0
    assert rerun == [True]
    status = json.loads(capsys.readouterr().out)
    assert status["relay"] == "active"
    assert status["hooks"]["claude"] is True
    assert status["hooks"]["codex"] is False
    assert set(status["hooks"]) == set(AGENT_NAMES) - {"custom"}


def _home(tmp_path, settings=None, codex=None) -> Path:
    if settings is not None:
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text(settings)
    if codex is not None:
        (tmp_path / ".codex").mkdir()
        (tmp_path / ".codex" / "config.toml").write_text(codex)
    return tmp_path


def _claude(command: str) -> str:
    hook = {"type": "command", "command": command, "timeout": 5}
    return json.dumps({"hooks": {"Notification": [{"hooks": [hook]}]}})


def test_wiring_finds_the_documented_hook_lines(tmp_path):
    home = _home(
        tmp_path,
        _claude("/opt/romper/bin/romper notify hook claude"),
        'model = "x"\nnotify = ["romper", "notify", "hook", "codex"]\n',
    )
    wiring = notify.wiring(home)
    assert wiring["claude"] is True
    assert wiring["codex"] is True


@pytest.mark.parametrize(
    ("agent", "relative", "settings"),
    [
        (
            "cursor-agent",
            ".cursor/hooks.json",
            '{"version":1,"hooks":{"stop":[{"command":"romper notify hook cursor-agent"}]}}',
        ),
        (
            "agy",
            ".gemini/config/hooks.json",
            '{"notify":{"Stop":[{"type":"command","command":"romper notify hook agy"}]}}',
        ),
        (
            "grok",
            ".grok/config.toml",
            '[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "romper notify hook grok"\n',
        ),
    ],
)
def test_wiring_finds_supported_global_commands_without_edits(
    tmp_path, agent, relative, settings
):
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(settings)
    assert notify.wiring(tmp_path)[agent] is True
    assert path.read_text() == settings


def test_wiring_ignores_claude_hooks_on_events_that_send_no_push(tmp_path):
    stop = {
        "hooks": {
            "Stop": [
                {"hooks": [{"type": "command", "command": "romper notify hook claude"}]}
            ]
        }
    }
    assert notify.wiring(_home(tmp_path, json.dumps(stop), None))["claude"] is False


def test_opaque_plugin_wiring_is_unknown(tmp_path):
    assert notify.wiring(tmp_path)["opencode"] is None


@pytest.mark.parametrize(
    ("settings", "codex"),
    [
        (None, None),
        ("{not json", "notify = ["),
        (_claude("romper notify hook codex"), 'notify = ["romper", "notify"]\n'),
        (json.dumps({"hooks": {"Notification": "x"}}), "[notify]\nx = 1\n"),
    ],
)
def test_wiring_is_false_for_missing_wrong_or_malformed_settings(
    tmp_path, settings, codex
):
    wiring = notify.wiring(_home(tmp_path, settings, codex))
    assert wiring["claude"] is False
    assert wiring["codex"] is False


def test_notify_settings_default_to_ntfy_sh():
    parsed = config.parse(ACCESS | {"notify": {}})
    assert parsed.notify == config.NotifyConfig("https://ntfy.sh", False, False)
    assert parsed.env()["ROMPER_NOTIFY_CONFIGURED"] == "true"


def test_notify_is_off_without_its_section():
    parsed = config.parse(ACCESS)
    assert parsed.notify is None
    assert parsed.env()["ROMPER_NOTIFY_CONFIGURED"] == "false"


def test_notify_server_drops_a_trailing_slash_and_keeps_the_token_flag():
    parsed = config.parse(
        ACCESS
        | {
            "notify": {
                "server": "https://ntfy.example.com/",
                "token": True,
                "details": True,
            }
        }
    )
    assert parsed.notify == config.NotifyConfig("https://ntfy.example.com", True, True)


@pytest.mark.parametrize(
    "section",
    [
        {"server": "http://ntfy.sh"},
        {"server": "https://you@example.com"},
        {"server": "https://ntfy.sh/topic"},
        {"server": "https://ntfy.sh?x=1"},
        {"server": "ntfy.sh"},
        {"server": 5},
        {"token": "yes"},
        {"details": "yes"},
        {"topic": "x"},
    ],
)
def test_bad_notify_settings_are_rejected(section):
    with pytest.raises(config.ConfigError):
        config.parse(ACCESS | {"notify": section})

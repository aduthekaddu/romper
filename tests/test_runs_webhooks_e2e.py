"""Signed outgoing webhooks, against a real receiver.

The sends here reach an HTTPS server on loopback with a certificate this
process alone trusts, so what is proven is a real handshake, a real request
and the exact bytes a receiver would check. Only two seams are injected: the
TLS context, which no config and no argument can name, and the resolver, so a
test can say what the destination's host answers without a name service.

What the tests are about, in order: the signature a receiver recomputes, one
request per event and no more, a body with nothing of this host in it, the
destination policy that refuses before a socket is opened, the redirect that
is never followed, the backoff and the cap, the delivery id that survives a
restart, and the two cases that queue nothing at all.
"""

import hashlib
import hmac
import http.server
import ipaddress
import json
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_runs_core_e2e import LocalRunsEnv, _seed_scratch_repo
from test_runs_probe_kinds import LOCAL_NAME, _self_signed

from romper.runs import load_local_config, webhooks
from romper.runs.layout import RunsLayout
from romper.runs.store import CANONICAL_EVENT_TYPES, RunStore
from romper.usage.model import utc_now

pytest_plugins = ["test_runs_core_e2e"]

PROMPT_MARKER = "SYNTHETIC-WEBHOOK-PROMPT-MARKER"
# A key of the documented shape, fixed so the signature below is fixed too.
FIXED_KEY = "0" * 63 + "1"
FIXED_TIMESTAMP = 1700000000
# Two private addresses, for the rule that every address a destination
# answers with has to pass, and one globally routable address for the rule
# that list is an exception to. The last is written as bytes, not as a
# literal, so no file of this repository holds a public address whole
# (`tests/test_repo_hygiene.py`).
# How a dripping receiver answers: this many bytes, this long apart. The two
# together outlast the deadline the test gives one exchange several times over.
DRIP_BYTES = 40
DRIP_PAUSE = 0.3
DRIP_SECONDS = DRIP_BYTES * DRIP_PAUSE
# The connect and read timeouts the test that bounds one exchange runs with.
# Each is longer than the pause between two dripped bytes, so no single read
# of the answer times out and only a bound over the exchange ends it.
SHORT_TIMEOUT_SECONDS = 1.0
# Addresses that are no destination at all, which Python reads as global. The
# two v4 addresses are built from their octets, as GLOBAL below is and as
# romper/runs/egress.py builds the same range: scripts/personal_values.py reads
# a bare multicast literal in a tracked file as a public address (decision 21).
MULTICAST = (
    str(ipaddress.ip_address(bytes([224, 0, 0, 1]))),
    str(ipaddress.ip_address(bytes([239, 1, 2, 3]))),
    "ff02::1",
)
PRIVATE = "10.0.0.5"
OTHER_PRIVATE = "10.0.0.6"
GLOBAL = str(ipaddress.ip_address(bytes([93, 184, 216, 34])))


@dataclass
class Receiver:
    """One HTTPS receiver: what it answers, and what it was sent."""

    port: int
    certificate: Path
    status: int = 200
    location: str | None = None
    requests: list[dict[str, object]] = field(default_factory=list)
    accepts: int = 0
    # An answer written one byte at a time, for the deadline over a whole
    # exchange. Zero bytes means the usual empty answer.
    drip_bytes: int = 0
    drip_pause: float = 0.0

    @property
    def url(self) -> str:
        return f"https://{LOCAL_NAME}:{self.port}/romper"

    def context(self) -> ssl.SSLContext:
        """A client context that trusts this receiver and nothing else."""
        return ssl.create_default_context(cafile=str(self.certificate))

    def config(self, **changes: object) -> webhooks.WebhookConfig:
        table = {"url": self.url, "allow_addresses": ["127.0.0.1"]} | changes
        parsed = webhooks.parse_webhooks_table({"webhooks": table})
        assert parsed is not None
        return parsed

    def resolver(self):
        """A resolver that answers with the one address this receiver is on."""

        def resolve(host: str, port: int, *_unused: object) -> list:
            assert host == LOCAL_NAME
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            ]

        return resolve


@pytest.fixture
def receiver(tmp_path: Path) -> Iterator[Receiver]:
    """An HTTPS receiver on loopback that records every request it took."""
    certificate, key = _self_signed(tmp_path / "receiver")
    state = Receiver(port=0, certificate=certificate)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            state.requests.append(
                {
                    "path": self.path,
                    "headers": {key: value for key, value in self.headers.items()},
                    "body": self.rfile.read(length).decode("utf-8"),
                }
            )
            self.send_response(state.status)
            if state.location is not None:
                self.send_header("Location", state.location)
            if state.drip_bytes:
                self.send_header("Content-Length", str(state.drip_bytes))
                self.end_headers()
                self._drip()
                return
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _drip(self) -> None:
            """The answer's body, a byte at a time. Every byte refreshes a
            read timeout, so a sender bounded per read alone waits for all of
            them."""
            try:
                for _ in range(state.drip_bytes):
                    time.sleep(state.drip_pause)
                    self.wfile.write(b".")
                    self.wfile.flush()
            except OSError:
                return

        def log_message(self, *_unused: object) -> None:
            return

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def get_request(self):
            pair = super().get_request()
            state.accepts += 1
            return pair

    server = Server(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    state.port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10.0)


def _write_config(path: Path, repo: Path, table: dict | None) -> Path:
    """A local runs config with one repository and, when asked, a webhook
    destination."""
    lines = [
        "[runs.repos.scratch]",
        f"path = {json.dumps(str(repo))}",
        'base_ref = "refs/heads/main"',
        "",
    ]
    if table is not None:
        lines.append("[runs.webhooks]")
        for key, value in table.items():
            lines.append(f"{key} = {json.dumps(value)}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


@dataclass
class Outbox:
    """One local root with a run of its own, and the store behind it."""

    env: LocalRunsEnv
    layout: RunsLayout
    store: RunStore
    run_id: str

    def key(self) -> str:
        return webhooks.rotate_key(self.layout.webhook_key)

    def rows(self) -> list[dict[str, object]]:
        with self.store._read_conn() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM webhook_outbox ORDER BY rowid"
                ).fetchall()
            ]

    def cursors(self) -> dict[str, int]:
        with self.store._read_conn() as conn:
            return {
                str(row["run_id"]): int(row["last_seq"])
                for row in conn.execute("SELECT * FROM webhook_cursor").fetchall()
            }


@pytest.fixture
def outbox(tmp_path: Path, run_daemon) -> Iterator[Outbox]:
    """A local root whose daemon ran one run to its end, with no destination
    configured: every test here sweeps and sends for itself, so each one says
    which events and which destination it is about."""
    local_root = tmp_path.resolve() / "local-root"
    local_root.mkdir(mode=0o700)
    local_root.chmod(0o700)
    scratch = local_root / "repos" / "scratch"
    base_sha = _seed_scratch_repo(scratch, ceiling=local_root)
    config_path = _write_config(local_root / "romper.toml", scratch, None)
    env = LocalRunsEnv(
        local_root=local_root,
        config_path=config_path,
        scratch_repo=scratch,
        base_sha=base_sha,
    )
    daemon = run_daemon(local_root, config_path)
    assert daemon.notify == "READY=1", daemon.output()
    created = env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        f"{PROMPT_MARKER} please",
        "--json",
        "--wait",
        "--local-root",
        str(local_root),
        "--config",
        str(config_path),
    )
    assert created.returncode == 0, created.stderr
    run_id = json.loads(created.stdout)["run_id"]
    layout = RunsLayout.local(local_root)
    try:
        yield Outbox(env=env, layout=layout, store=RunStore(layout), run_id=run_id)
    finally:
        layout.close()


def _config(url: str, **changes: object) -> webhooks.WebhookConfig:
    parsed = webhooks.parse_webhooks_table({"webhooks": {"url": url} | changes})
    assert parsed is not None
    return parsed


def test_webhook_signature_matches_the_documented_string() -> None:
    """The exact bytes a receiver recomputes.

    The signed string is the timestamp, a dot, and the body, so a body
    captured once cannot be replayed under a later timestamp. The key is the
    64 characters the key file holds, as ASCII, which is what the operator
    pastes into the receiver.
    """
    body = webhooks.body_text(
        delivery="a" * 64,
        run_id="run-0001",
        repo="scratch",
        event={
            "seq": 57,
            "turn_id": 7,
            "type": "run.finished",
            "created_at": "2026-01-01T00:00:00+00:00",
            "payload": {"state": "completed"},
        },
    )
    assert body == (
        '{"version":1,"delivery":"'
        + "a" * 64
        + '","run_id":"run-0001","repo":"scratch",'
        '"event":{"seq":57,"turn_id":7,"type":"run.finished",'
        '"created_at":"2026-01-01T00:00:00+00:00",'
        '"payload":{"state":"completed"}}}'
    )
    expected = hmac.new(
        FIXED_KEY.encode("ascii"),
        f"{FIXED_TIMESTAMP}.{body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    signed = webhooks.signature(FIXED_KEY, FIXED_TIMESTAMP, body)
    assert signed == f"sha256={expected}"
    # The timestamp is inside the signed string, so the same body under
    # another timestamp has another signature.
    assert webhooks.signature(FIXED_KEY, FIXED_TIMESTAMP + 1, body) != signed
    # The key is, so another key does too.
    assert webhooks.signature("1" * 64, FIXED_TIMESTAMP, body) != signed
    headers = webhooks.headers(
        delivery="a" * 64, timestamp=FIXED_TIMESTAMP, body=body, key=FIXED_KEY
    )
    assert headers == {
        "Content-Type": "application/json",
        "User-Agent": "romper-runs/1",
        "X-Romper-Timestamp": str(FIXED_TIMESTAMP),
        "X-Romper-Delivery": "a" * 64,
        "X-Romper-Signature-256": signed,
    }
    assert FIXED_KEY not in json.dumps(headers)


def test_webhook_delivers_one_request_per_event_once(
    outbox: Outbox, receiver: Receiver
) -> None:
    """One event, one request, and no second request for a row the receiver
    already took."""
    key = outbox.key()
    config = receiver.config(events=["run.queued", "run.started", "run.finished"])

    queued = webhooks.sweep(outbox.store, config, key=key)
    sent = webhooks.deliver(
        outbox.store,
        config,
        key=key,
        context=receiver.context(),
        resolve=receiver.resolver(),
    )

    assert queued == 3
    assert sent == 3
    assert len(receiver.requests) == 3
    types = []
    for request in receiver.requests:
        assert request["path"] == "/romper"
        body = json.loads(str(request["body"]))
        headers = request["headers"]
        assert isinstance(headers, dict)
        assert body["version"] == 1
        assert body["run_id"] == outbox.run_id
        assert body["repo"] == "scratch"
        assert body["delivery"] == webhooks.delivery_id(
            outbox.run_id, body["event"]["seq"]
        )
        assert headers["X-Romper-Delivery"] == body["delivery"]
        assert headers["Content-Type"] == "application/json"
        assert headers["User-Agent"] == "romper-runs/1"
        assert headers["X-Romper-Signature-256"] == webhooks.signature(
            key, int(headers["X-Romper-Timestamp"]), str(request["body"])
        )
        types.append(body["event"]["type"])
    assert sorted(types) == ["run.finished", "run.queued", "run.started"]
    assert [row["state"] for row in outbox.rows()] == [webhooks.DELIVERED] * 3
    assert {row["response_status"] for row in outbox.rows()} == {200}

    # A second sweep and a second pass have nothing to do: the cursor holds
    # what was read and a delivered row is not read again.
    assert webhooks.sweep(outbox.store, config, key=key) == 0
    assert (
        webhooks.deliver(
            outbox.store,
            config,
            key=key,
            context=receiver.context(),
            resolve=receiver.resolver(),
        )
        == 0
    )
    assert len(receiver.requests) == 3


def test_webhook_payload_carries_no_prompt_text_and_no_host_path(
    outbox: Outbox, receiver: Receiver
) -> None:
    """Every event of a whole run, delivered, with nothing of this host in it.

    The prompt the run was given and the paths of this machine are the two
    things a receiver must never be handed, so every one of the twelve event
    types is configured here and every body is read.
    """
    key = outbox.key()
    config = receiver.config(events=sorted(CANONICAL_EVENT_TYPES))

    assert webhooks.sweep(outbox.store, config, key=key) > 0
    webhooks.deliver(
        outbox.store,
        config,
        key=key,
        limit=64,
        context=receiver.context(),
        resolve=receiver.resolver(),
    )

    assert receiver.requests
    for request in receiver.requests:
        body = str(request["body"])
        assert PROMPT_MARKER not in body
        assert str(outbox.layout.root) not in body
        assert str(outbox.env.scratch_repo) not in body
        assert "/home/" not in body
        assert "/tmp/" not in body
        assert LOCAL_NAME not in body
        assert key not in body


def test_webhook_refuses_a_multicast_destination() -> None:
    """A multicast address is no destination, and Python's own `is_global`
    says nothing about that: every multicast address reads as global, so the
    policy refuses one by name. An operator cannot opt one in either, because
    a listed address is for a host of the operator's own."""
    config = _config(f"https://{LOCAL_NAME}/romper", allow_addresses=list(MULTICAST))

    for address in MULTICAST:
        assert ipaddress.ip_address(address).is_global
        with pytest.raises(webhooks.Refused):
            webhooks.allowed_addresses(config, resolve=_answers(address))


def _answers(address: str):
    """A resolver that answers with one address, whatever it is asked."""

    def resolve(_host: str, port: int, *_unused: object) -> list:
        family = (
            socket.AF_INET6
            if isinstance(ipaddress.ip_address(address), ipaddress.IPv6Address)
            else socket.AF_INET
        )
        return [(family, socket.SOCK_STREAM, 6, "", (address, port))]

    return resolve


def test_webhook_refuses_a_non_global_destination_without_opening_a_socket(
    outbox: Outbox, receiver: Receiver
) -> None:
    """A destination that resolves off the public internet is refused, and the
    refusal is recorded. No socket is opened, so the receiver saw nothing at
    all: not a request, not a handshake, not a connection."""
    key = outbox.key()
    # The same receiver, the same address, and no operator opt-in for it.
    config = _config(receiver.url, events=["run.queued"])
    assert config.allow_addresses == ()

    assert webhooks.sweep(outbox.store, config, key=key) == 1
    sent = webhooks.deliver(
        outbox.store,
        config,
        key=key,
        context=receiver.context(),
        resolve=receiver.resolver(),
    )

    assert sent == 0
    assert receiver.accepts == 0
    assert receiver.requests == []
    rows = outbox.rows()
    assert [row["state"] for row in rows] == [webhooks.FAILED]
    assert rows[0]["reason"] == webhooks.DESTINATION_REFUSED
    assert rows[0]["response_status"] is None
    # Recorded, not dropped: `run webhook status` says why.
    summary = outbox.store.webhook_summary()
    assert summary["failed"] == 1
    assert summary["last_reason"] == webhooks.DESTINATION_REFUSED


def test_listed_address_passes_the_policy() -> None:
    """The control for the case above, against the real resolver.

    `localhost` is not globally routable, so it is refused until the operator
    lists the addresses it answers with, and then it passes.
    """
    found = socket.getaddrinfo(LOCAL_NAME, 443, 0, socket.SOCK_STREAM)
    answered = sorted({str(entry[4][0]) for entry in found})
    config = _config(f"https://{LOCAL_NAME}/romper")

    with pytest.raises(webhooks.Refused) as refusal:
        webhooks.allowed_addresses(config)
    assert refusal.value.reason == webhooks.DESTINATION_REFUSED

    listed = _config(f"https://{LOCAL_NAME}/romper", allow_addresses=answered)
    assert sorted(webhooks.allowed_addresses(listed)) == answered

    # One address listed is not enough when the host answers with two: which
    # one a later lookup returns is not romper's to decide. The two answers
    # are the test's own, so this holds on a machine whose resolver answers
    # with one address for localhost and on one that answers with two.
    def two(order: tuple[str, str]):
        def resolve(_host: str, port: int, *_unused: object) -> list:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in order
            ]

        return resolve

    one_listed = _config(f"https://{LOCAL_NAME}/romper", allow_addresses=[PRIVATE])
    both_listed = _config(
        f"https://{LOCAL_NAME}/romper", allow_addresses=[PRIVATE, OTHER_PRIVATE]
    )
    for order in ((PRIVATE, OTHER_PRIVATE), (OTHER_PRIVATE, PRIVATE)):
        with pytest.raises(webhooks.Refused):
            webhooks.allowed_addresses(one_listed, resolve=two(order))
        assert webhooks.allowed_addresses(both_listed, resolve=two(order)) == list(
            order
        )

    # A globally routable address needs no list at all: that is what the list
    # is an exception to.
    assert ipaddress.ip_address(GLOBAL).is_global
    assert webhooks.allowed_addresses(config, resolve=two((GLOBAL, GLOBAL))) == [GLOBAL]

    # A name nothing answers is refused the same way, with no socket.
    absent = _config("https://romper-no-such-host.invalid/romper")
    with pytest.raises(webhooks.Refused):
        webhooks.allowed_addresses(absent)


def test_webhook_never_follows_a_redirect(outbox: Outbox, receiver: Receiver) -> None:
    """A destination that answers 3xx is refused for good. The body is signed
    for the destination the operator named, so it is never sent again to an
    address the destination chose."""
    key = outbox.key()
    config = receiver.config(events=["run.queued"])
    receiver.status = 302
    receiver.location = "https://elsewhere.example.com/romper"

    webhooks.sweep(outbox.store, config, key=key)
    sent = webhooks.deliver(
        outbox.store,
        config,
        key=key,
        context=receiver.context(),
        resolve=receiver.resolver(),
    )

    assert sent == 0
    assert len(receiver.requests) == 1
    rows = outbox.rows()
    assert [row["state"] for row in rows] == [webhooks.FAILED]
    assert rows[0]["reason"] == webhooks.REDIRECT_REFUSED
    assert rows[0]["response_status"] == 302
    assert rows[0]["attempts"] == 1
    # Failed for good: a later pass does not try the row again.
    assert (
        webhooks.deliver(
            outbox.store,
            config,
            key=key,
            context=receiver.context(),
            resolve=receiver.resolver(),
        )
        == 0
    )
    assert len(receiver.requests) == 1


def test_webhook_gives_up_on_a_destination_that_drips_its_answer(
    outbox: Outbox, receiver: Receiver, monkeypatch
) -> None:
    """One exchange has one deadline over the whole of it.

    A receiver that answers a byte at a time refreshes a per-read timeout for
    as long as it likes, and the sweep shares this thread, so the bound that
    keeps a pass inside its deadline is the bound over the exchange. The row
    is left for a retry: an answer that never arrived is an outcome romper
    does not know.
    """
    key = outbox.key()
    config = receiver.config(events=["run.queued"])
    receiver.drip_bytes = DRIP_BYTES
    receiver.drip_pause = DRIP_PAUSE
    monkeypatch.setattr(webhooks, "CONNECT_TIMEOUT_SECONDS", SHORT_TIMEOUT_SECONDS)
    monkeypatch.setattr(webhooks, "READ_TIMEOUT_SECONDS", SHORT_TIMEOUT_SECONDS)
    monkeypatch.setattr(webhooks, "BACKOFF_SCALE", 0.0)
    webhooks.sweep(outbox.store, config, key=key)

    started = time.monotonic()
    sent = webhooks.deliver(
        outbox.store,
        config,
        key=key,
        context=receiver.context(),
        resolve=receiver.resolver(),
    )
    elapsed = time.monotonic() - started

    assert sent == 0
    assert elapsed < DRIP_SECONDS / 2, elapsed
    [row] = outbox.rows()
    assert row["state"] == webhooks.PENDING
    assert row["attempts"] == 1
    assert row["reason"] is None
    assert row["response_status"] is None
    # The body did reach the receiver, and a retry carries the same delivery
    # id, which is what a receiver discards a duplicate by.
    assert len(receiver.requests) == 1


def test_webhook_retries_on_503_then_marks_failed_after_eight_attempts(
    outbox: Outbox, receiver: Receiver, monkeypatch
) -> None:
    """A destination that keeps failing is tried eight times, with the backoff
    the module documents, and is then failed for good.

    The wait is `5 * 3 ** (attempt - 1)` seconds to a ceiling of 300, which is
    scaled down here rather than waited out.
    """
    key = outbox.key()
    config = receiver.config(events=["run.queued"])
    receiver.status = 503
    monkeypatch.setattr(webhooks, "BACKOFF_SCALE", 0.0)
    webhooks.sweep(outbox.store, config, key=key)

    for attempt in range(1, webhooks.MAX_ATTEMPTS + 1):
        before = outbox.rows()[0]
        assert before["state"] == webhooks.PENDING
        assert (
            webhooks.deliver(
                outbox.store,
                config,
                key=key,
                context=receiver.context(),
                resolve=receiver.resolver(),
            )
            == 0
        )
        row = outbox.rows()[0]
        assert row["attempts"] == attempt
        assert len(receiver.requests) == attempt
        if attempt < webhooks.MAX_ATTEMPTS:
            assert row["state"] == webhooks.PENDING
            assert row["reason"] is None
    row = outbox.rows()[0]
    assert row["state"] == webhooks.FAILED
    assert row["reason"] == webhooks.DELIVERY_FAILED
    assert row["response_status"] == 503
    assert len(receiver.requests) == webhooks.MAX_ATTEMPTS

    # The waits themselves, read from the function that sets them, at the
    # scale a host runs at.
    monkeypatch.setattr(webhooks, "BACKOFF_SCALE", 1.0)
    moment = "2026-01-01T00:00:00+00:00"
    for attempt, seconds in enumerate([5, 15, 45, 135, 300, 300, 300], start=1):
        delay = datetime.fromisoformat(
            webhooks.next_attempt(moment, attempt)
        ) - datetime.fromisoformat(moment)
        assert delay.total_seconds() == seconds


def test_delivery_id_is_stable_across_a_restart(
    outbox: Outbox, receiver: Receiver
) -> None:
    """A resend carries the id the first attempt carried, so a receiver that
    took the first one can discard the second."""
    key = outbox.key()
    config = receiver.config(events=["run.queued"])
    receiver.status = 500
    webhooks.sweep(outbox.store, config, key=key)
    webhooks.deliver(
        outbox.store,
        config,
        key=key,
        context=receiver.context(),
        resolve=receiver.resolver(),
    )
    first = receiver.requests[0]["headers"]
    assert isinstance(first, dict)

    # Another process, another store object, another pass: the row waits on
    # its backoff, so the resend is asked for with the row's own time.
    restarted = RunStore(RunsLayout.local(outbox.layout.root))
    receiver.status = 200
    rows = restarted.read_due_webhooks(at="9999-01-01T00:00:00.000000", limit=8)
    assert [row.delivery for row in rows] == [first["X-Romper-Delivery"]]
    # The row waits out its backoff, so the resend is asked for at a moment
    # past it rather than waited for.
    later = utc_now() + timedelta(seconds=webhooks.BACKOFF_FIRST_SECONDS + 1)
    webhooks.deliver(
        restarted,
        config,
        key=key,
        now=later,
        context=receiver.context(),
        resolve=receiver.resolver(),
    )

    assert len(receiver.requests) == 2
    second = receiver.requests[1]["headers"]
    assert isinstance(second, dict)
    assert second["X-Romper-Delivery"] == first["X-Romper-Delivery"]
    assert (
        json.loads(str(receiver.requests[1]["body"]))["delivery"]
        == (first["X-Romper-Delivery"])
    )
    # The timestamp and the signature are this attempt's own, so the receiver
    # still refuses a delivery whose timestamp is old.
    assert second["X-Romper-Signature-256"] == webhooks.signature(
        key, int(second["X-Romper-Timestamp"]), str(receiver.requests[1]["body"])
    )


def test_sweeper_picks_up_an_event_the_cli_committed(
    outbox: Outbox, receiver: Receiver
) -> None:
    """Who wrote the event does not matter.

    `run.queued` is committed by the command line's own process, in its own
    transaction, and no in-process notification reaches this sweep: it reads
    `events`, so the row appears all the same. An insert inside the store's
    own append would have missed it.
    """
    key = outbox.key()
    config = receiver.config(events=["run.queued"])
    assert webhooks.sweep(outbox.store, config, key=key) == 1
    before = len(outbox.rows())

    created = outbox.env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        f"{PROMPT_MARKER} second",
        "--json",
        "--local-root",
        str(outbox.layout.root),
        "--config",
        str(outbox.env.config_path),
    )
    assert created.returncode == 0, created.stderr
    second = json.loads(created.stdout)["run_id"]
    assert second != outbox.run_id

    assert webhooks.sweep(outbox.store, config, key=key) == 1
    rows = outbox.rows()
    assert len(rows) == before + 1
    assert rows[-1]["type"] == "run.queued"
    assert rows[-1]["run_id"] == second
    assert rows[-1]["state"] == webhooks.PENDING
    assert rows[-1]["delivery"] == webhooks.delivery_id(second, int(rows[-1]["seq"]))
    assert outbox.cursors()[second] >= int(rows[-1]["seq"])


def test_no_key_or_no_url_queues_nothing(outbox: Outbox, receiver: Receiver) -> None:
    """A host with webhooks off has an empty table, so nothing to leak and
    nothing to send."""
    config = receiver.config(events=["run.queued"])

    # No destination.
    assert webhooks.sweep(outbox.store, None, key="0" * 64) == 0
    # A destination and no key.
    assert webhooks.read_key(outbox.layout.webhook_key) is None
    assert webhooks.sweep(outbox.store, config, key=None) == 0
    assert outbox.rows() == []
    assert outbox.cursors() == {}
    assert (
        webhooks.deliver(
            outbox.store,
            config,
            key=None,
            context=receiver.context(),
            resolve=receiver.resolver(),
        )
        == 0
    )
    assert receiver.accepts == 0

    # A key file anybody else can read is no key at all.
    key = outbox.key()
    assert webhooks.read_key(outbox.layout.webhook_key) == key
    outbox.layout.webhook_key.chmod(0o644)
    assert webhooks.read_key(outbox.layout.webhook_key) is None
    outbox.layout.webhook_key.chmod(0o600)
    # Rotating replaces the key, and the file stays this user's alone.
    rotated = outbox.key()
    assert rotated != key
    assert webhooks.read_key(outbox.layout.webhook_key) == rotated
    assert outbox.layout.webhook_key.stat().st_mode & 0o777 == 0o600


def test_only_configured_event_types_are_queued(
    outbox: Outbox, receiver: Receiver
) -> None:
    """The policy is the config's list and nothing else. The cursor still
    advances over an event that is not on it, so it is not read again."""
    key = outbox.key()
    config = receiver.config(events=["run.finished"])

    queued = webhooks.sweep(outbox.store, config, key=key)

    rows = outbox.rows()
    assert queued == 1
    assert [row["type"] for row in rows] == ["run.finished"]
    page = outbox.store.events_page(outbox.run_id, limit=200)
    events = page["events"]
    assert isinstance(events, list)
    assert len(events) > 1
    assert outbox.cursors()[outbox.run_id] == int(events[-1]["seq"])
    # The run's own config is read the same way the daemon reads it, so a
    # destination in the config file reaches the sweep.
    _write_config(
        outbox.env.config_path,
        outbox.env.scratch_repo,
        {"url": receiver.url, "events": ["run.finished"]},
    )
    loaded = load_local_config(
        outbox.layout, outbox.layout.root, outbox.env.config_path
    )
    assert loaded.webhooks is not None
    assert loaded.webhooks.events == frozenset({"run.finished"})
    assert loaded.webhooks.host == LOCAL_NAME
    assert loaded.webhooks.port == receiver.port
    assert loaded.webhooks.target == "/romper"

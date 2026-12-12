"""Outgoing webhooks: one event, one signed request, one destination.

A run never waits on a webhook. An event is committed by whoever made it, a
sweep in the daemon queues it, and a sender thread tries the destination with
a bounded timeout and a capped retry. Nothing a client sends can name the
destination: the URL comes from the root-owned config alone.

Three rules make the outward request safe to make as root:

- The destination is `https://`, its host is the configured host, and every
  address it resolves to is globally routable or one the operator listed. A
  destination that fails this is recorded as refused without a socket being
  opened, so a URL that resolves inside the tailnet or onto this machine
  reaches nothing.
- The socket is connected to one address that passed, and TLS is wrapped over
  that socket with the configured host as `server_hostname`, so the
  certificate still has to name the host while the connection cannot be moved
  by a second lookup.
- `http.client` follows no redirect. A `3xx` is recorded as refused, because a
  signed body must not be replayed at an address the destination chose.

The signature covers a timestamp and the body together, so a captured
delivery cannot be replayed under a fresh timestamp, and the delivery id is
derived from the run and the event's own sequence number, so a resend after a
crash is the same id the receiver already saw.
"""

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from romper.runs import RunError
from romper.runs.usage import at
from romper.token_files import read_private
from romper.usage.model import identity, utc_now

if TYPE_CHECKING:
    from romper.runs.store import RunStore

# The events a host delivers when the config names none. A webhook is a
# doorbell: a client that wants every step reads the stream or the page.
DEFAULT_EVENTS = ("run.queued", "run.started", "run.finished")
# The body's own version, so a receiver can refuse a shape it does not know.
PAYLOAD_VERSION = 1
# What the sender calls itself, and the three headers a receiver checks.
USER_AGENT = "romper-runs/1"
TIMESTAMP_HEADER = "X-Romper-Timestamp"
DELIVERY_HEADER = "X-Romper-Delivery"
SIGNATURE_HEADER = "X-Romper-Signature-256"
SIGNATURE_PREFIX = "sha256="

# The signing key: 32 random bytes as 64 lower-case hex characters. The file
# holds that text, the operator copies that text into the receiver, and the
# HMAC key is those 64 characters as ASCII, so the key romper signs with is
# byte for byte the key the receiver was given.
KEY_BYTES = 32
KEY_TEXT = re.compile(r"[0-9a-f]{64}")
MAX_KEY_FILE_BYTES = 128

# How a row of the outbox stands, and why it stopped where it did.
PENDING = "pending"
DELIVERED = "delivered"
FAILED = "failed"
DESTINATION_REFUSED = "destination_refused"
REDIRECT_REFUSED = "redirect_refused"
DELIVERY_FAILED = "delivery_failed"
REJECTED_PREFIX = "rejected_"

# How long one connection and one answer may take. A destination that hangs
# costs one pass of the sender thread and nothing else.
CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 10.0


def send_seconds() -> float:
    """How long one whole exchange may take: connect, handshake, request and
    answer together.

    Each read has its own timeout, which a destination that answers a byte at
    a time refreshes for as long as it likes, so the bound that holds is this
    one over all of them. It is the two timeouts added, because an exchange
    that needs longer than a full connect and a full answer is an exchange
    this pass is not waiting for.
    """
    return CONNECT_TIMEOUT_SECONDS + READ_TIMEOUT_SECONDS


# The answer's own bytes are read and dropped, so a destination cannot fill
# this process by answering with a river.
MAX_RESPONSE_BYTES = 4096
# How many rows one pass may send, how long a pass may spend, and how many
# times one row is tried before it is failed for good. The backoff is
# `5 * 3 ** (attempt - 1)` seconds to a ceiling of 300, with no jitter, so a
# test can predict every wait; BACKOFF_SCALE is what a test lowers.
MAX_PASS_ROWS = 32
PASS_SECONDS = 5.0
MAX_ATTEMPTS = 8
BACKOFF_FIRST_SECONDS = 5.0
BACKOFF_FACTOR = 3
BACKOFF_MAX_SECONDS = 300.0
BACKOFF_SCALE = 1.0
# The statuses worth another attempt. Every other 4xx is the destination
# saying no to this body, which a later attempt would not change.
RETRY_STATUSES = frozenset({408, 429})
# How far back a settled run is still swept, so a run that finished while the
# daemon was down has its last events queued on the next start.
SETTLED_WINDOW_SECONDS = 600
# How many events of one run one sweep reads.
SWEEP_EVENT_LIMIT = 500


@dataclass(frozen=True)
class WebhookConfig:
    """The one destination a host delivers to, as `[runs.webhooks]` names it.

    The URL is split once, here, so no sender parses it again and no second
    reading of it can disagree with the host this config checked.
    """

    url: str
    host: str
    port: int
    target: str
    events: frozenset[str]
    allow_addresses: tuple[str, ...]

    def accepts(self, event_type: str) -> bool:
        return event_type in self.events


class Refused(Exception):
    """The destination may not be contacted. No socket was opened."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Delivery:
    """One pending row, with the event it carries and the run it belongs to."""

    delivery: str
    run_id: str
    repo: str
    seq: int
    type: str
    attempts: int
    event: dict[str, object]


def parse_webhooks_table(runs: object) -> WebhookConfig | None:
    """Check the shape of an optional `[runs.webhooks]` table and return it.

    Reads no file and opens no socket, so a config is checked the same way on
    the owner's Mac as on the host.
    """
    from romper.runs.store import CANONICAL_EVENT_TYPES

    if not isinstance(runs, dict) or "webhooks" not in runs:
        return None
    table = runs["webhooks"]
    if not isinstance(table, dict) or not set(table) <= {
        "url",
        "events",
        "allow_addresses",
    }:
        raise RunError(
            "invalid_config",
            "[runs.webhooks] may set only url, events and allow_addresses",
        )
    url = table.get("url")
    if not isinstance(url, str):
        raise RunError("invalid_config", "[runs.webhooks] url must be an https URL")
    split = urlsplit(url)
    if (
        split.scheme != "https"
        or not split.hostname
        or split.username is not None
        or split.password is not None
        or split.query
        or split.fragment
    ):
        raise RunError(
            "invalid_config",
            "[runs.webhooks] url must be https with a host and no userinfo, "
            "query or fragment",
        )
    try:
        port = split.port or 443
    except ValueError:
        raise RunError(
            "invalid_config", "[runs.webhooks] url must name a valid port"
        ) from None
    events = table.get("events", list(DEFAULT_EVENTS))
    if (
        not isinstance(events, list)
        or not events
        or not all(event in CANONICAL_EVENT_TYPES for event in events)
        or len(set(events)) != len(events)
    ):
        raise RunError(
            "invalid_config",
            "[runs.webhooks] events must be a non-empty list of distinct run "
            "event types",
        )
    listed = table.get("allow_addresses", [])
    if not isinstance(listed, list) or not all(
        isinstance(address, str) and _ip(address) is not None for address in listed
    ):
        raise RunError(
            "invalid_config",
            "[runs.webhooks] allow_addresses must be a list of IP addresses",
        )
    return WebhookConfig(
        url=url,
        host=split.hostname,
        port=port,
        target=split.path or "/",
        events=frozenset(events),
        allow_addresses=tuple(listed),
    )


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def read_key(path: Path) -> str | None:
    """The signing key, or None when there is no usable key file.

    A key file this user does not own, or that anybody else can read, is no
    key at all: webhooks stay off rather than sign with a key somebody else
    may hold.
    """
    found = read_private(path, MAX_KEY_FILE_BYTES + 1)
    if found is None:
        return None
    _, raw = found
    try:
        text = raw.decode("ascii").strip()
    except UnicodeError:
        return None
    return text if KEY_TEXT.fullmatch(text) else None


def rotate_key(path: Path) -> str:
    """Write a new signing key, replacing any key already there, and return
    it. The file is this user's alone, and the write is atomic, so a reader
    sees either the whole old key or the whole new one."""
    key = secrets.token_bytes(KEY_BYTES).hex()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.new")
    fd = os.open(
        temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600
    )
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(f"{key}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return key


def delivery_id(run_id: str, seq: int) -> str:
    """The id one event's delivery carries, now and on every resend."""
    return identity("webhook", run_id, seq)


def body_text(*, delivery: str, run_id: str, repo: str, event: dict) -> str:
    """The body of one delivery: the event as every surface prints it, the run
    it belongs to, and nothing of this host. No host name, no tailnet name and
    no path."""
    return json.dumps(
        {
            "version": PAYLOAD_VERSION,
            "delivery": delivery,
            "run_id": run_id,
            "repo": repo,
            "event": event,
        },
        separators=(",", ":"),
    )


def signature(key: str, timestamp: int, body: str) -> str:
    """The signature of one delivery: HMAC-SHA256 over the timestamp and the
    body together, so the body cannot be replayed under a later timestamp."""
    signed = f"{timestamp}.{body}".encode()
    digest = hmac.new(key.encode("ascii"), signed, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def headers(*, delivery: str, timestamp: int, body: str, key: str) -> dict[str, str]:
    """The headers one delivery carries. The key never appears in one."""
    return {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        TIMESTAMP_HEADER: str(timestamp),
        DELIVERY_HEADER: delivery,
        SIGNATURE_HEADER: signature(key, timestamp, body),
    }


def allowed_addresses(
    config: WebhookConfig, *, resolve: Callable[..., list] = socket.getaddrinfo
) -> list[str]:
    """Every address the destination's host resolves to, in the order the
    resolver gave them, once all of them have passed the policy.

    All of them, not the first: a host that answers with one address this
    policy allows and one it does not is a host the sender will not reach,
    because which one a later lookup returns is not romper's to decide.
    """
    try:
        found = resolve(config.host, config.port, 0, socket.SOCK_STREAM)
    except OSError:
        raise Refused(DESTINATION_REFUSED) from None
    addresses = []
    for entry in found:
        address = _ip(str(entry[4][0]))
        if address is None:
            raise Refused(DESTINATION_REFUSED)
        # A multicast address is no destination, and `is_global` reads every
        # one of them as global, so the policy names them itself. No opt-in
        # reaches them either: a listed address is one host of the operator's.
        if address.is_multicast:
            raise Refused(DESTINATION_REFUSED)
        if not address.is_global and str(address) not in config.allow_addresses:
            raise Refused(DESTINATION_REFUSED)
        if str(address) not in addresses:
            addresses.append(str(address))
    if not addresses:
        raise Refused(DESTINATION_REFUSED)
    return addresses


def send(
    config: WebhookConfig,
    *,
    address: str,
    body: str,
    request_headers: dict[str, str],
    context: ssl.SSLContext | None = None,
) -> int:
    """POST one body to one address that passed the policy, and answer with
    the status the destination gave.

    The socket is connected to that exact address and TLS is wrapped over it
    with the configured host as `server_hostname`, so the destination is the
    address the policy allowed and the certificate still has to name the host.

    The whole exchange is held to one deadline. A destination that drips its
    answer has the socket shut down under it and fails like any other
    unanswered send, so one row can never hold this thread past the pass it
    belongs to.
    """
    tls = ssl.create_default_context() if context is None else context
    ends = time.monotonic() + send_seconds()
    raw = socket.create_connection(
        (address, config.port), timeout=CONNECT_TIMEOUT_SECONDS
    )
    try:
        wrapped = tls.wrap_socket(raw, server_hostname=config.host)
    except BaseException:
        raw.close()
        raise
    wrapped.settimeout(READ_TIMEOUT_SECONDS)
    connection = http.client.HTTPSConnection(
        config.host, config.port, timeout=READ_TIMEOUT_SECONDS
    )
    connection.sock = wrapped
    abandoned = threading.Event()
    guard = threading.Timer(
        max(0.0, ends - time.monotonic()), _abandon, (wrapped, abandoned)
    )
    guard.daemon = True
    guard.start()
    try:
        connection.request(
            "POST", config.target, body=body.encode("utf-8"), headers=request_headers
        )
        response = connection.getresponse()
        status = response.status
        response.read(MAX_RESPONSE_BYTES)
    finally:
        guard.cancel()
        connection.close()
    if abandoned.is_set():
        # A cut-short answer is no answer: what the destination meant to say
        # is unknown, so the row is recorded as unanswered and tried again.
        raise TimeoutError("the destination did not answer inside its deadline")
    return status


def _abandon(connection: socket.socket, abandoned: threading.Event) -> None:
    """End one exchange that has run past its deadline.

    This runs on the timer's own thread, so it neither reads nor writes the
    connection: it shuts the socket down, which makes the read the sender is
    blocked in return at once. A read that ends that way returns what it has
    rather than raising, so the flag is set first and the sender reads it.
    """
    abandoned.set()
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def next_attempt(failed_at: str, attempts: int) -> str:
    """When a row that has been tried this many times may be tried again."""
    delay = min(
        BACKOFF_FIRST_SECONDS * BACKOFF_FACTOR ** max(attempts - 1, 0),
        BACKOFF_MAX_SECONDS,
    )
    return at(
        datetime.fromisoformat(failed_at) + timedelta(seconds=delay * BACKOFF_SCALE)
    )


def sweep(
    runs: "RunStore",
    config: WebhookConfig | None,
    *,
    key: str | None,
    now: datetime | None = None,
) -> int:
    """Queue the events the policy accepts that no pass has queued yet.

    With no destination or no key nothing is queued at all, so the table of a
    host with webhooks off stays empty.
    """
    if config is None or key is None:
        return 0
    moment = now or utc_now()
    return runs.sweep_webhooks(
        types=config.events,
        at=at(moment),
        settled_since=at(moment - timedelta(seconds=SETTLED_WINDOW_SECONDS)),
        limit=SWEEP_EVENT_LIMIT,
    )


def deliver(
    runs: "RunStore",
    config: WebhookConfig | None,
    *,
    key: str | None,
    now: datetime | None = None,
    deadline: float | None = None,
    limit: int = MAX_PASS_ROWS,
    context: ssl.SSLContext | None = None,
    resolve: Callable[..., list] = socket.getaddrinfo,
) -> int:
    """Send what the outbox holds, in one bounded pass, and answer with how
    many rows the destination took.

    Each row has its attempt counted and its next attempt set before the send,
    so a send that never returns leaves the row waiting its backoff instead of
    being tried again at once.

    The deadline is read between rows and each exchange carries its own, so a
    pass ends within its deadline plus one exchange however the destination
    behaves. That is what keeps the sweep this thread also runs on its tick:
    a sweep that waited longer than `SETTLED_WINDOW_SECONDS` would stop
    queueing the last events of a run that had settled meanwhile.
    """
    if config is None or key is None:
        return 0
    moment = now or utc_now()
    ends = time.monotonic() + PASS_SECONDS if deadline is None else deadline
    due = runs.read_due_webhooks(at=at(moment), limit=limit)
    delivered = 0
    for row in due:
        if time.monotonic() >= ends:
            break
        attempts = runs.start_webhook_attempt(delivery=row.delivery, at=at(utc_now()))
        if attempts is None:
            continue
        timestamp = int(utc_now().timestamp())
        body = body_text(
            delivery=row.delivery, run_id=row.run_id, repo=row.repo, event=row.event
        )
        try:
            addresses = allowed_addresses(config, resolve=resolve)
        except Refused as refusal:
            runs.fail_webhook(delivery=row.delivery, reason=refusal.reason)
            continue
        try:
            status = send(
                config,
                address=addresses[0],
                body=body,
                request_headers=headers(
                    delivery=row.delivery, timestamp=timestamp, body=body, key=key
                ),
                context=context,
            )
        except (OSError, http.client.HTTPException):
            _retry_or_fail(runs, row.delivery, attempts, status=None)
            continue
        if 200 <= status < 300:
            runs.mark_webhook_delivered(
                delivery=row.delivery, at=at(utc_now()), status=status
            )
            delivered += 1
        elif 300 <= status < 400:
            runs.fail_webhook(
                delivery=row.delivery, reason=REDIRECT_REFUSED, status=status
            )
        elif status in RETRY_STATUSES or status >= 500:
            _retry_or_fail(runs, row.delivery, attempts, status=status)
        else:
            runs.fail_webhook(
                delivery=row.delivery,
                reason=f"{REJECTED_PREFIX}{status}",
                status=status,
            )
    return delivered


def _retry_or_fail(
    runs: "RunStore", delivery: str, attempts: int, *, status: int | None
) -> None:
    """A failure worth another attempt, until the cap. The row keeps the
    backoff the attempt already set; at the cap it is failed for good, so a
    destination that never answers is recorded rather than tried for ever."""
    if attempts >= MAX_ATTEMPTS:
        runs.fail_webhook(delivery=delivery, reason=DELIVERY_FAILED, status=status)

"""Redact a worker's approval request before recording it."""

import json
import string

from romper.runs.audit import digest_text

# What a record keeps of a request's method: a name of this shape and length,
# or `UNNAMED_METHOD`. Every method the protocol defines is shorter and holds
# only these characters.
MAX_METHOD_LENGTH = 64
METHOD_CHARS = frozenset(string.ascii_letters + string.digits + "/._-")
UNNAMED_METHOD = "unknown"


def request_digest(params: object) -> dict[str, int | str]:
    """What romper keeps of a server request: its length and its digest. The
    request's own text is never stored, logged or reported (O8)."""
    return digest_text(json.dumps(params, sort_keys=True, separators=(",", ":")))


def recorded_method(method: str) -> str:
    """What a record keeps of the method a worker named: a method-shaped name,
    or a fixed word.

    The worker writes this string, and a frame holds up to a mebibyte of it.
    Without this the record is a place for a worker to store its own text
    (3C-B-3). A record whose name romper drops still says what kind of request
    it was and carries the request's digest, so a reader loses nothing it could
    act on.
    """
    if 0 < len(method) <= MAX_METHOD_LENGTH and set(method) <= METHOD_CHARS:
        return method
    return UNNAMED_METHOD

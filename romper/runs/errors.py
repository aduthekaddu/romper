"""One body and one status per run refusal, for every transport that reports
one.

The CLI prints the body. A REST route sends the body with the status, and an
MCP tool sends the body as an error result. All three read these two tables, so
a refusal says the same thing however it was asked for, and a new code cannot
reach a client with no answer: `tests/test_runs_operations_e2e.py` reads
romper's own source for codes and fails on one that is in neither table.
"""

from collections.abc import Mapping

from romper.runs import RunError

# The status a remote transport answers for a code it can produce. The ladder
# is `romper/web/server.py:private_sync_endpoint`'s, which is also the MCP
# SDK's, so the three surfaces refuse alike.
HTTP_STATUS: Mapping[str, int] = {
    # The request's own shape: what the caller sent cannot be acted on.
    "invalid_cursor": 400,
    "invalid_delivery": 400,
    "invalid_idempotency_key": 400,
    "invalid_limit": 400,
    "invalid_request": 400,
    "invalid_run_id": 400,
    "prompt_too_long": 400,
    # The caller's token does not allow the action, or does not reach this
    # repository; it may not learn whether the host has it either.
    "insufficient_scope": 403,
    "repo_not_allowed": 403,
    "run_not_found": 404,
    "artifact_not_found": 404,
    # The run's own state, or what this host gives a run, refuses the action.
    # A different request, or the same one later, is the caller's way on.
    "agent_not_ready": 409,
    "idempotency_conflict": 409,
    "invalid_transition": 409,
    "no_active_turn": 409,
    "run_active": 409,
    "run_already_completed": 409,
    "run_interrupted": 409,
    "run_not_active": 409,
    "run_not_resumable": 409,
    "run_stopped": 409,
    "run_stopping": 409,
    "artifact_unavailable": 409,
    "gui_unavailable": 409,
    "snapshot_unavailable": 409,
    "snapshot_unverified": 409,
    "steer_rejected": 409,
    "steer_unavailable": 409,
    "steer_unsupported": 409,
    "diff_too_large": 413,
    # The host's own work failed. The body carries the code and a fixed
    # message, and nothing from the request.
    "git_failed": 500,
    "invalid_repo": 500,
    "run_failed": 500,
    "snapshot_unsafe": 500,
    "worktree_changed": 500,
    # A part of the host the request needs is not there. Asking again later is
    # the caller's way on.
    "audit_unavailable": 503,
    "daemon_unavailable": 503,
    "readiness_busy": 503,
    "store_unavailable": 503,
    "too_many_streams": 503,
}

# Codes no route and no tool can answer: a refusal of a command-line argument,
# of a token or credential command, or of the daemon's own work on a run it
# owns. A transport that somehow met one answers 500 with a fixed message, as
# it does for any code with no row above.
LOCAL_ONLY: frozenset[str] = frozenset(
    {
        # Which runs a command manages, and the config it was given.
        "config_required",
        "invalid_config",
        "invalid_local_root",
        "local_root_required",
        "requires_root",
        "unsupported_action",
        # `run serve`: no route publishes or removes the service's own door.
        "serve_unavailable",
        # `run webhook`: no route rotates the signing key or reads the outbox.
        "webhook_unavailable",
        # `run token`: no route manages tokens.
        "invalid_scope",
        "invalid_token_name",
        "terminal_required",
        "token_exists",
        "token_too_large",
        # `run credential` and `run agents`: no route manages either.
        "binary_mismatch",
        "credential_changed",
        "credential_channel_absent",
        "credential_missing",
        "credential_store_unsafe",
        "credential_too_large",
        "credential_unreadable",
        "invalid_credential",
        "runtime_absent",
        "invalid_login",
        "login_failed",
        "login_timeout",
        "unknown_agent",
        "unsupported_agent",
        "worker_protocol_error",
        # The daemon's own work: claiming a run, launching a worker, driving a
        # turn, reading a scope. A client learns of these through the run's
        # state and its events, never as the answer to its own request.
        "daemon_running",
        # The display a GUI run was given: reserved, started and released by
        # the daemon alone.
        "display_unavailable",
        "egress_stale",
        "egress_unavailable",
        "not_queued",
        "not_starting",
        "run_exists",
        "sandbox_unavailable",
        "socket_unavailable",
        "scope_undrained",
        "thread_missing",
        "worker_failed",
        "worker_output_limit",
        "worker_timeout",
        "worker_unavailable",
        "worker_unresponsive",
        # Only a command that waits reaches these; no route waits.
        "stop_timeout",
        "wait_timeout",
    }
)
# What a refusal with no row answers: the host failed and says no more.
FALLBACK_STATUS = 500
# What a remote caller is told when the host's own work failed. The messages
# romper raises are written for the operator's terminal, and some of them name
# a path or a program of this host, so a client gets this text and the code.
HOST_FAILED_MESSAGE = "the host could not complete this request"


def error_body(error: RunError) -> dict[str, object]:
    """What a refusal tells its caller: the code, the fixed message, and the
    run where the refusal knows one. No prompt text, no path, nothing else
    from the request."""
    body: dict[str, object] = {"error": error.code, "message": error.message}
    if error.run is not None:
        body.update(error.run)
    if error.run_id is not None:
        body["run_id"] = error.run_id
    if error.state is not None:
        body["state"] = error.state
    # `DiffTooLargeError` carries the file list its patch was too large to
    # hold, and `NotReady` the codes of the prerequisites the agent is
    # missing. Both are read by attribute, so this module needs no import of
    # the modules that raise them.
    files = getattr(error, "files", None)
    if files is not None:
        body["files"] = files
    reasons = getattr(error, "reasons", None)
    if reasons is not None:
        body["reasons"] = reasons
    return body


def remote_body(error: RunError) -> dict[str, object]:
    """What a refusal tells a caller on another machine.

    It is `error_body` with one change: a refusal the host answers 500 for
    carries this module's own message instead of the one it was raised with.
    A 500 says that the host's own work failed, which is the one class whose
    messages are written for the operator in front of the machine; the codes
    no route is supposed to answer at all are in that class too. The command
    line keeps the full message, because that is who it was written for.
    """
    body = error_body(error)
    if error_status(error.code) == FALLBACK_STATUS:
        body["message"] = HOST_FAILED_MESSAGE
    return body


def error_status(code: str) -> int:
    """The status a remote transport answers for one code."""
    return HTTP_STATUS.get(code, FALLBACK_STATUS)

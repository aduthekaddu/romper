"""What a run token may do: one table, and one function that reads it.

A scope name appears here and in the record reader that validates it, nowhere
else. A route and a tool each name an action, and the table says which scopes
that action needs and whether the repository has to be the token's. So a new
route cannot invent a scope rule, and a changed rule changes one row.

Two refusals come out of here, both fixed text that carries nothing from the
request: `insufficient_scope` for a grant that lacks the scope, and
`repo_not_allowed` for a repository the token does not name. A repository the
host has never configured answers `repo_not_allowed` too, so a token holder
cannot learn which repositories the host has.
"""

from collections.abc import Mapping
from enum import StrEnum

from romper.runs import Caller, RunError
from romper.runs.tokens import (
    SCOPE_CREATE,
    SCOPE_READ,
    SCOPE_STEER,
    SCOPE_STOP,
)
from romper.runs.transitions import SETTLED_RUN_STATES, Action


class RunAction(StrEnum):
    """What a request asks of a run. Every route and every tool names one of
    these, and every one has a row in `ACTIONS`."""

    LIST = "list"
    # Which agents this host could run. It is a fact about the host, not
    # about one repository, so the row names no repository and the request
    # carries none.
    AGENTS = "agents"
    GET = "get"
    EVENTS = "events"
    DIFF = "diff"
    # One row for the listing and the fetch: both are a read of the same run,
    # and both need the same grant, so neither door can be the loose one.
    ARTIFACTS = "artifacts"
    CREATE = "create"
    RESUME = "resume"
    MESSAGE = "message"
    STEER = "steer"
    INTERRUPT = "interrupt"
    STOP = "stop"


def _one(*scopes: str) -> frozenset[frozenset[str]]:
    """One way to be authorized: a grant that holds all of these scopes."""
    return frozenset({frozenset(scopes)})


_READ = _one(SCOPE_READ)
# A grant satisfies an action when it holds every scope of any one of its sets.
# `interrupt` has two sets, so it needs no special case anywhere.
ACTIONS: Mapping[RunAction, frozenset[frozenset[str]]] = {
    RunAction.LIST: _READ,
    RunAction.AGENTS: _READ,
    RunAction.GET: _READ,
    RunAction.EVENTS: _READ,
    RunAction.DIFF: _READ,
    RunAction.ARTIFACTS: _READ,
    RunAction.CREATE: _one(SCOPE_CREATE),
    # A turn onto a settled run starts that run again, which is what a create
    # does, so it needs the scope a create needs.
    RunAction.RESUME: _one(SCOPE_CREATE),
    RunAction.MESSAGE: _one(SCOPE_STEER),
    RunAction.STEER: _one(SCOPE_STEER),
    RunAction.INTERRUPT: _one(SCOPE_STEER) | _one(SCOPE_STOP),
    RunAction.STOP: _one(SCOPE_STOP),
}


def turn_action(action: Action, *, settled: bool) -> RunAction:
    """Which row one more turn of a run is judged by.

    A message onto an active run steers the run it is already having, and onto
    a settled run it starts the run again. The state decides, so the same
    request on the same run is judged differently once that run settles.
    """
    if settled or action is Action.RESUME:
        return RunAction.RESUME
    return RunAction.MESSAGE


def settled_state(state: object) -> bool:
    """Whether a run in this state has settled, for `turn_action`."""
    return str(state) in SETTLED_RUN_STATES


def refusal(caller: Caller, action: RunAction, repo: str | None) -> RunError | None:
    """What refuses this request, or None for one that is allowed.

    The refusal is returned rather than raised so a caller can record it
    before it raises it. `repo` is the repository the request would act on, or
    None for a request that names none.
    """
    grant = caller.grant
    if grant is None:
        return None
    if not any(wanted <= grant.scopes for wanted in ACTIONS[action]):
        return RunError(
            "insufficient_scope", "the token's scopes do not allow this action"
        )
    if repo is not None and repo not in grant.repos:
        return RunError("repo_not_allowed", "repository is not allowed")
    return None


def authorize(caller: Caller, action: RunAction, repo: str | None) -> None:
    """Let an authorized request through, and refuse any other."""
    error = refusal(caller, action, repo)
    if error is not None:
        raise error

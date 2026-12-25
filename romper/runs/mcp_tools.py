"""The run service's MCP tools: the same actions, for a tool client.

One row of `TOOLS` is one tool: the arguments it takes, the action the scope
matrix judges it by, and the `romper.runs.operations` function it calls. That
function is the one a REST route calls, so a tool cannot authorize
differently, record differently or serialize anything of its own, and
`tests/test_runs_mcp_e2e.py` holds the two sets of actions to each other.

A tool client sends no headers, so the replay key is an argument rather than
`Idempotency-Key`, and a client pages a run's events instead of streaming
them: there is no streaming tool.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from romper.runs import Caller, RunError, RunsConfig, operations
from romper.runs.authz import RunAction
from romper.runs.layout import RunsLayout
from romper.runs.store import EVENTS_DEFAULT_LIMIT
from romper.runs.transitions import STEER_DELIVERY, Action, Delivery

# The word that queues a turn behind the ones a run already has. The steer
# word is `romper.runs.transitions.STEER_DELIVERY`; both come from the module
# that owns the vocabulary, so a tool client and a route take the same words.
QUEUE_DELIVERY = Delivery.QUEUE.value


@dataclass(frozen=True)
class ToolCall:
    """What every tool is given besides its own arguments: the runs this
    service owns, the repositories it is configured for, and who is asking."""

    layout: RunsLayout
    config: RunsConfig
    caller: Caller


class ToolArguments(BaseModel):
    """Every tool's arguments are a model of its own that forbids a field it
    does not know, so a client never gets an answer to a question the tool did
    not read."""

    model_config = ConfigDict(extra="forbid", strict=True)


class RunArguments(ToolArguments):
    run_id: str


class PromptArguments(RunArguments):
    prompt: str
    idempotency_key: str | None = None


class MessageArguments(PromptArguments):
    delivery: str = QUEUE_DELIVERY


class CreateArguments(ToolArguments):
    repo: str
    agent: str
    prompt: str
    idempotency_key: str | None = None


class ListArguments(ToolArguments):
    repo: str | None = None
    state: str | None = None


class EventsArguments(RunArguments):
    # The bounds are the store's, so a cursor or a limit out of range answers
    # the same code it answers a route.
    after_seq: int = 0
    limit: int = EVENTS_DEFAULT_LIMIT


def _create(call: ToolCall, arguments: CreateArguments) -> dict[str, object]:
    created = operations.create(
        call.layout,
        call.config,
        repo=arguments.repo,
        agent=arguments.agent,
        prompt=arguments.prompt,
        idempotency_key=arguments.idempotency_key,
        wait=False,
        caller=call.caller,
    )
    # A tool call has no status to carry what a route answers with 200 or 201,
    # so the result says whether this key had already named a run.
    return {**created.run, "replayed": created.replayed}


def _agents(call: ToolCall, arguments: ToolArguments) -> dict[str, object]:
    """Which agents this host could run, with what each one can do. It takes
    no arguments: the answer is the host's own and names no run."""
    return operations.read_agents(call.layout, call.config, caller=call.caller)


def _list(call: ToolCall, arguments: ListArguments) -> dict[str, object]:
    return operations.read_runs(
        call.layout, repo=arguments.repo, state=arguments.state, caller=call.caller
    )


def _get(call: ToolCall, arguments: RunArguments) -> dict[str, object]:
    return operations.read_run(call.layout, run_id=arguments.run_id, caller=call.caller)


def _events(call: ToolCall, arguments: EventsArguments) -> dict[str, object]:
    return operations.read_events(
        call.layout,
        run_id=arguments.run_id,
        after_seq=arguments.after_seq,
        limit=arguments.limit,
        caller=call.caller,
    )


def _diff(call: ToolCall, arguments: RunArguments) -> dict[str, object]:
    return operations.read_diff(
        call.layout, run_id=arguments.run_id, caller=call.caller
    )


def _artifacts(call: ToolCall, arguments: RunArguments) -> dict[str, object]:
    """The artifacts a run left. There is no tool for the bytes: a tool result
    is text, and an artifact is a file a client fetches over REST or copies
    with `run artifacts --out`."""
    return operations.read_artifacts(
        call.layout, run_id=arguments.run_id, caller=call.caller
    )


def _message(call: ToolCall, arguments: MessageArguments) -> dict[str, object]:
    """One more turn of a run, or a steer of the turn it runs now, by the same
    `delivery` word a route reads."""
    if arguments.delivery == STEER_DELIVERY:
        return _steer(call, arguments)
    if arguments.delivery != QUEUE_DELIVERY:
        raise RunError(
            "invalid_delivery", f"delivery is {QUEUE_DELIVERY} or {STEER_DELIVERY}"
        )
    return operations.queue_turn(
        call.layout,
        action=Action.MESSAGE,
        run_id=arguments.run_id,
        prompt=arguments.prompt,
        idempotency_key=arguments.idempotency_key,
        wait=False,
        caller=call.caller,
    )


def _steer(call: ToolCall, arguments: PromptArguments) -> dict[str, object]:
    return operations.steer(
        call.layout,
        run_id=arguments.run_id,
        prompt=arguments.prompt,
        idempotency_key=arguments.idempotency_key,
        wait=False,
        caller=call.caller,
    )


def _resume(call: ToolCall, arguments: PromptArguments) -> dict[str, object]:
    return operations.queue_turn(
        call.layout,
        action=Action.RESUME,
        run_id=arguments.run_id,
        prompt=arguments.prompt,
        idempotency_key=arguments.idempotency_key,
        wait=False,
        caller=call.caller,
    )


def _interrupt(call: ToolCall, arguments: RunArguments) -> dict[str, object]:
    return operations.interrupt(
        call.layout, run_id=arguments.run_id, caller=call.caller, wait=False
    )


def _stop(call: ToolCall, arguments: RunArguments) -> dict[str, object]:
    return operations.stop(
        call.layout, run_id=arguments.run_id, caller=call.caller, wait=False
    )


@dataclass(frozen=True)
class RunTool:
    """One tool: its arguments, the action the matrix judges it by, and the
    operation it calls."""

    arguments: type[ToolArguments]
    action: RunAction
    call: Callable[[ToolCall, Any], dict[str, object]]
    description: str


TOOLS: Mapping[str, RunTool] = {
    "run_create": RunTool(
        CreateArguments,
        RunAction.CREATE,
        _create,
        "Queue a run of one configured repository and answer at once.",
    ),
    "agents_list": RunTool(
        ToolArguments,
        RunAction.AGENTS,
        _agents,
        "List every coding agent this host can run, and whether each is ready.",
    ),
    "run_list": RunTool(
        ListArguments,
        RunAction.LIST,
        _list,
        "List the runs this token may see, newest first.",
    ),
    "run_get": RunTool(
        RunArguments,
        RunAction.GET,
        _get,
        "Read one run with its turns and its events.",
    ),
    "run_events": RunTool(
        EventsArguments,
        RunAction.EVENTS,
        _events,
        "Read one page of a run's events, from a cursor.",
    ),
    "run_diff": RunTool(
        RunArguments,
        RunAction.DIFF,
        _diff,
        "Read the file changes and patch of a settled run.",
    ),
    "run_artifacts": RunTool(
        RunArguments,
        RunAction.ARTIFACTS,
        _artifacts,
        "List the artifacts a run left, with the digest of each one's bytes.",
    ),
    "run_message": RunTool(
        MessageArguments,
        RunAction.MESSAGE,
        _message,
        "Queue one more turn of a run, or steer the turn it runs now.",
    ),
    "run_steer": RunTool(
        PromptArguments,
        RunAction.STEER,
        _steer,
        "Steer the turn a run is running now.",
    ),
    "run_resume": RunTool(
        PromptArguments,
        RunAction.RESUME,
        _resume,
        "Start a settled run again with one more turn.",
    ),
    "run_interrupt": RunTool(
        RunArguments,
        RunAction.INTERRUPT,
        _interrupt,
        "End the turn a run is running now.",
    ),
    "run_stop": RunTool(
        RunArguments,
        RunAction.STOP,
        _stop,
        "Stop a run and let it settle.",
    ),
}

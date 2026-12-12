"""[mac] Drive the installed run service and read every claim back over SSH.

Slice 3F's one driver: the twelve MCP tools and every REST and SSE route of
`romper-runs.service`, the `romper run` commands, and the readbacks of 3B to
3E, against one deployed revision.

    [mac]  uv run --locked python tests/runs_smoke.py HOST --out DIR

The steps are a table. Each one names the tools, routes, commands and event
types it drives, and those names are checked against what the code serves, so
a surface added later fails `tests/test_runs_proof.py` until a step drives it
or, for a command, `COMMAND_SKIPS` says why the drive leaves it alone.
"""

import argparse
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

from romper import cli
from romper.runs import mcp_tools, server, store


@dataclass(frozen=True)
class Step:
    """One check of the drive and the surfaces it calls.

    A step with a tool and a route drives the same action over MCP and REST,
    so the two answers can be compared. `commands` are the `romper run` leaves
    it runs over SSH, and `events` the canonical event types the run this step
    makes must show.
    """

    name: str
    tools: tuple[str, ...] = ()
    routes: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    events: tuple[str, ...] = ()


RUN = server.BASE_PATH + "/runs/{run_id}"

STEPS: tuple[Step, ...] = (
    # `run daemon` is the unit's ExecStart, so every other step talks to it.
    Step("service", commands=("run daemon", "run serve status")),
    # The drive's own bearers come from `run token add` in a host terminal,
    # and a revoked one must get 401 on its next request.
    Step("tokens", commands=("run token add", "run token list", "run token revoke")),
    Step(
        "create",
        tools=("run_create",),
        routes=(f"POST {server.BASE_PATH}/runs",),
        commands=("run create",),
        events=("run.queued", "run.started", "message.user"),
    ),
    Step(
        "list",
        tools=("run_list",),
        routes=(f"GET {server.BASE_PATH}/runs",),
        commands=("run list",),
    ),
    Step("get", tools=("run_get",), routes=(f"GET {RUN}",), commands=("run show",)),
    # The fixture run this step reads asks for an approval, changes a file and
    # runs a command, so its stream carries every event a turn can make.
    Step(
        "events",
        tools=("run_events",),
        routes=(f"GET {RUN}/events",),
        commands=("run events",),
        events=(
            "message.assistant",
            "tool.started",
            "tool.finished",
            "command.output",
            "file.changed",
            "approval.requested",
            "usage.updated",
            "run.finished",
        ),
    ),
    Step(
        "diff", tools=("run_diff",), routes=(f"GET {RUN}/diff",), commands=("run diff",)
    ),
    Step(
        "artifacts",
        tools=("run_artifacts",),
        routes=(f"GET {RUN}/artifacts", f"GET {RUN}/artifacts/{{artifact_id}}"),
        commands=("run artifacts",),
        events=("artifact.created",),
    ),
    Step(
        "message",
        tools=("run_message",),
        routes=(f"POST {RUN}/messages",),
        commands=("run message",),
    ),
    # REST steers through `messages` with a steer delivery: no route of its own.
    Step(
        "steer",
        tools=("run_steer",),
        routes=(f"POST {RUN}/messages",),
        commands=("run steer",),
    ),
    Step(
        "resume",
        tools=("run_resume",),
        routes=(f"POST {RUN}/resume",),
        commands=("run resume",),
    ),
    Step(
        "interrupt",
        tools=("run_interrupt",),
        routes=(f"POST {RUN}/interrupt",),
        commands=("run interrupt",),
    ),
    Step(
        "stop",
        tools=("run_stop",),
        routes=(f"POST {RUN}/stop",),
        commands=("run stop",),
    ),
    Step("agents", commands=("run agents", "run credential status")),
    Step("webhooks", commands=("run webhook status",)),
    # The in-sandbox probes are judged against the plan the firewall enforces.
    Step("isolation", commands=("run egress-plan",)),
    # `romper uninstall` runs `run serve disable` before it removes the unit.
    Step("uninstall", commands=("run serve disable",)),
)

# The `romper run` leaves the drive does not run, each with its reason.
COMMAND_SKIPS: dict[str, str] = {
    "run serve enable": (
        "the recipe publishes the entry before the drive, and every REST and "
        "MCP step reaches the service through it"
    ),
    "run credential set": (
        "it reads a credential typed at a prompt; only the operator types one, "
        "and the drive holds no credential"
    ),
    "run credential login": (
        "a person completes the vendor's device-code sign-in; the per-adapter "
        "matrix reads its result through run agents"
    ),
    "run credential clear": (
        "it would empty the operator's stored credential, which the proof "
        "leaves as it found it"
    ),
    "run webhook key rotate": (
        "it replaces the signing key the operator's receiver holds, and shows "
        "the new key only in a private terminal"
    ),
}


def _gaps(
    kind: str,
    served: Iterable[str],
    driven: Iterable[str],
    skipped: Mapping[str, str] | None = None,
) -> list[str]:
    """What the code serves that no step drives and no skip explains, and
    what the driver names that the code no longer serves."""
    served, driven, skipped = set(served), set(driven), skipped or {}
    named = driven | skipped.keys()
    return (
        [f"{kind} {name} has no step" for name in sorted(served - named)]
        + [
            f"{kind} {name} is named by the driver but not served"
            for name in sorted(named - served)
        ]
        + [
            f"{kind} {name} is both driven and skipped"
            for name in sorted(driven & skipped.keys())
        ]
        + [
            f"{kind} {name} is skipped with no reason"
            for name, reason in sorted(skipped.items())
            if not reason.strip()
        ]
    )


def surface_gaps() -> list[str]:
    """Every MCP tool and REST route the service has, against the steps."""
    routes = (f"{r.method} {server.BASE_PATH}{r.path}" for r in server.ROUTES)
    return _gaps("tool", mcp_tools.TOOLS, (t for s in STEPS for t in s.tools)) + _gaps(
        "route", routes, (r for s in STEPS for r in s.routes)
    )


def event_gaps() -> list[str]:
    """Every canonical event type, against the steps that must see it."""
    return _gaps(
        "event", store.CANONICAL_EVENT_TYPES, (e for s in STEPS for e in s.events)
    )


def _leaves(parser: argparse.ArgumentParser, path: str) -> Iterator[str]:
    # argparse has no public walk of its tree. An operation picked by a
    # positional's choices, as `run credential set` is, counts as a leaf of
    # its own, so each operation is driven or skipped by name.
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from _leaves(child, f"{path} {name}")
            return
    for action in parser._actions:
        if not action.option_strings and action.choices:
            yield from (f"{path} {choice}" for choice in action.choices)
            return
    yield path


def run_commands() -> set[str]:
    """Every leaf of `romper run`, as the command line spells it."""
    root = next(
        action
        for action in cli.build_parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return set(_leaves(root.choices["run"], "run"))


def command_gaps() -> list[str]:
    """Every `romper run` leaf, against the steps and the skips."""
    return _gaps(
        "command",
        run_commands(),
        (c for s in STEPS for c in s.commands),
        COMMAND_SKIPS,
    )

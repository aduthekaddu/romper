"""[mac] Drive the installed run service and read every claim back over SSH.

Slice 3F's one driver: the twelve MCP tools and every REST and SSE route of
`romper-runs.service`, the `romper run` commands, and the readbacks of 3B to
3E, against one deployed revision.

    [mac]  uv run --locked python tests/runs_smoke.py HOST --out DIR

The steps are a table. Each one names the tools, routes and event types it
drives, and those names are checked against what the code serves, so a
surface added later fails `tests/test_runs_proof.py` until a step drives it.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from romper.runs import mcp_tools, server, store


@dataclass(frozen=True)
class Step:
    """One check of the drive and the surfaces it calls.

    A step with a tool and a route drives the same action over MCP and REST,
    so the two answers can be compared. `events` are the canonical event types
    the run this step makes must show.
    """

    name: str
    tools: tuple[str, ...] = ()
    routes: tuple[str, ...] = ()
    events: tuple[str, ...] = ()


RUN = server.BASE_PATH + "/runs/{run_id}"

STEPS: tuple[Step, ...] = (
    Step(
        "create",
        tools=("run_create",),
        routes=(f"POST {server.BASE_PATH}/runs",),
        events=("run.queued", "run.started", "message.user"),
    ),
    Step("list", tools=("run_list",), routes=(f"GET {server.BASE_PATH}/runs",)),
    Step("get", tools=("run_get",), routes=(f"GET {RUN}",)),
    # The fixture run this step reads asks for an approval, changes a file and
    # runs a command, so its stream carries every event a turn can make.
    Step(
        "events",
        tools=("run_events",),
        routes=(f"GET {RUN}/events",),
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
    Step("diff", tools=("run_diff",), routes=(f"GET {RUN}/diff",)),
    Step(
        "artifacts",
        tools=("run_artifacts",),
        routes=(f"GET {RUN}/artifacts", f"GET {RUN}/artifacts/{{artifact_id}}"),
        events=("artifact.created",),
    ),
    Step("message", tools=("run_message",), routes=(f"POST {RUN}/messages",)),
    # REST steers through `messages` with a steer delivery: no route of its own.
    Step("steer", tools=("run_steer",), routes=(f"POST {RUN}/messages",)),
    Step("resume", tools=("run_resume",), routes=(f"POST {RUN}/resume",)),
    Step("interrupt", tools=("run_interrupt",), routes=(f"POST {RUN}/interrupt",)),
    Step("stop", tools=("run_stop",), routes=(f"POST {RUN}/stop",)),
)


def _gaps(kind: str, served: Iterable[str], driven: Iterable[str]) -> list[str]:
    """What the code serves that no step drives, and what a step names that
    the code no longer serves."""
    served, driven = set(served), set(driven)
    return [f"{kind} {name} has no step" for name in sorted(served - driven)] + [
        f"{kind} {name} is named by the driver but not served"
        for name in sorted(driven - served)
    ]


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

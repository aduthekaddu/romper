"""Tier 1 gate for `tests/runs_smoke.py`, the Slice 3 host driver.

The driver runs only against an installed host, so these tests hold its
parity lever, its report and its failure path with fakes. The lever reads
what the code serves, so a tool, route, command or event type added later
fails here until the driver names a step for it.
"""


def test_driver_covers_every_mcp_tool_and_rest_route(monkeypatch):
    import runs_smoke

    from romper.runs import mcp_tools, server
    from romper.runs.authz import RunAction

    assert runs_smoke.surface_gaps() == []

    tools = dict(mcp_tools.TOOLS)
    tools["run_publish"] = tools.pop("run_list")
    routes = (
        *server.ROUTES,
        server.RestRoute("/runs/{run_id}/pr", "POST", RunAction.CREATE),
    )
    monkeypatch.setattr(mcp_tools, "TOOLS", tools)
    monkeypatch.setattr(server, "ROUTES", routes)

    assert set(runs_smoke.surface_gaps()) == {
        "tool run_publish has no step",
        "route POST /v1/runs/{run_id}/pr has no step",
        "tool run_list is named by the driver but not served",
    }


def test_driver_covers_every_run_subcommand_or_names_its_reason(monkeypatch):
    import argparse

    import runs_smoke

    from romper.commands import run as run_command

    assert runs_smoke.command_gaps() == []

    register = run_command.register

    def with_publish(subparsers):
        register(subparsers)
        actions = next(
            action
            for action in subparsers.choices["run"]._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        actions.add_parser("publish")

    monkeypatch.setattr(run_command, "register", with_publish)
    monkeypatch.setitem(runs_smoke.COMMAND_SKIPS, "run serve enable", " ")
    monkeypatch.setitem(runs_smoke.COMMAND_SKIPS, "run create", "also driven")
    monkeypatch.setitem(runs_smoke.COMMAND_SKIPS, "run fly", "no such command")

    assert set(runs_smoke.command_gaps()) == {
        "command run publish has no step",
        "command run serve enable is skipped with no reason",
        "command run create is both driven and skipped",
        "command run fly is named by the driver but not served",
    }


def test_driver_expects_every_canonical_event_type(monkeypatch):
    import runs_smoke

    from romper.runs import store

    assert runs_smoke.event_gaps() == []

    monkeypatch.setattr(
        store,
        "CANONICAL_EVENT_TYPES",
        (store.CANONICAL_EVENT_TYPES - {"usage.updated"}) | {"run.published"},
    )

    assert set(runs_smoke.event_gaps()) == {
        "event run.published has no step",
        "event usage.updated is named by the driver but not served",
    }

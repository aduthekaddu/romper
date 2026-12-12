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


def test_report_carries_no_address_token_or_private_path(tmp_path, monkeypatch, capsys):
    import sys

    import runs_smoke

    minted = "Mq3" + "x" * 37 + "-_9"
    leaked = "Lk7" + "y" * 37 + "_-8"
    name = "node-7.tail1234.ts.net"
    tailnet_v4 = "100.101.102.103"
    tailnet_v6 = "fd7a:115c:a1e0::1234"
    lan = "172.26.3.4"
    home = "/home/romper/.codex/auth.json"

    def drive(host, out, report):
        report.withhold(minted)
        report.add(
            "rest create",
            runs_smoke.Verdict.PASS,
            f"POST https://{name}:8445/v1/runs with Authorization: Bearer "
            f"{leaked} from {tailnet_v4}; bearer {minted} kept in memory",
        )
        report.add(
            "serve",
            runs_smoke.Verdict.PASS,
            f"listeners [{tailnet_v6}]:8445 and {lan}:22, none on 127.0.0.1:8786",
        )
        report.add(
            "isolation",
            runs_smoke.Verdict.PASS,
            f"worker refused {home}, 169.254.169.254, fd00:ec2::254, "
            "100.64.0.0/10 and fd7a:115c:a1e0::/48",
        )

    monkeypatch.setattr(runs_smoke, "Host", lambda *args, **kwargs: None)
    monkeypatch.setattr(runs_smoke, "drive", drive)
    out = tmp_path / "proof" / "runs"
    monkeypatch.setattr(sys, "argv", ["runs_smoke.py", "HOST", "--out", str(out)])

    assert runs_smoke.main() == 0

    result = (out / "result.txt").read_text()
    assert result == (
        "PASS rest create: POST https://TAILNET_HOST:8445/v1/runs with "
        "Authorization: Bearer [redacted] from TAILNET_HOST; bearer [redacted] "
        "kept in memory\n"
        "PASS serve: listeners [TAILNET_HOST]:8445 and HOST:22, none on "
        "127.0.0.1:8786\n"
        "PASS isolation: worker refused PRIVATE_PATH, 169.254.169.254, "
        "fd00:ec2::254, 100.64.0.0/10 and fd7a:115c:a1e0::/48\n"
    )
    assert capsys.readouterr().out == result
    for private in (minted, leaked, name, tailnet_v4, tailnet_v6, lan, "/home/"):
        assert private not in result
    assert out.stat().st_mode & 0o777 == 0o700
    assert (out / "result.txt").stat().st_mode & 0o777 == 0o600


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

"""Whether a host launches a sandboxed worker at all, and what happens when
the rules that judge it stop enforcing the plan the host has.

A worker reaches out through a helper in the host's own network namespace, so
what keeps it to the public internet is the firewall, not the sandbox. romper
therefore refuses to start one unless the rules the kernel holds enforce the
plan this host has now, and fails a running turn as soon as they differ.

These are in-process host-layout tests: the plan's three inputs and the loaded
ruleset are stub files under a temporary root (`_runs_egress_stubs`), so what
is under test is the decision, not this machine's network. The chain itself
needs root, so the control launch gets as far as the chain and no further;
what a worker really reaches is proved by `tests/test_runs_egress_e2e.py` and
on the host.
"""

from pathlib import Path

from _runs_egress_stubs import ADDED_ONLINK, HOST_ONLINK
from test_runs_host_launch import _finished_reasons, _queued_host_run
from test_runs_host_layout import (
    BASE_REF,
    _host_egress,
    _host_layout,
    _host_root,
    _seeded_repo,
)

from romper.runs import RepoConfig, driver
from romper.runs.store import RunStore

pytest_plugins = ["test_runs_host_launch"]
EGRESS_CODES = ("egress_unavailable", "egress_stale")


def _drive(root: Path, run_id: str) -> tuple[dict, list[object], bool]:
    """Drive one claimed run on this host root, and read back the row it
    settled in, why it finished, and whether it ever got a directory."""
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    try:
        claim = _queued_host_run(layout, run_id, base_sha)
        driver.drive_claimed_run(
            layout, RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF), claim
        )
        runs = RunStore(layout)
        return (
            runs.show_run(run_id),
            _finished_reasons(runs, run_id),
            layout.run_dir(run_id).is_dir(),
        )
    finally:
        layout.close()


def test_daemon_refuses_launch_without_a_plan(
    tmp_path: Path, unchecked_launch: None
) -> None:
    """romper's table carries no plan, so nothing says what the rules enforce.
    A worker whose traffic cannot be judged is not started, and the run keeps
    the directory it never got."""
    root = _host_root(tmp_path)
    _host_egress(root).load(None)
    run_id = "egressnoplan1"

    run, reasons, built = _drive(root, run_id)

    assert (run["state"], run["snapshot_status"], run["resumable"]) == (
        "failed",
        "failed",
        False,
    )
    assert reasons == ["egress_unavailable"]
    assert not built, "a refused launch built nothing"


def test_daemon_refuses_launch_when_the_plan_is_stale(
    tmp_path: Path, unchecked_launch: None
) -> None:
    """The host gained a route after its rules were loaded, so the rules a
    worker would be judged by are not the ones romper wrote for this host."""
    root = _host_root(tmp_path)
    egress = _host_egress(root)
    egress.routes(
        routes4=[{"dst": HOST_ONLINK, "dev": "ens5"}],
        routes6=[{"dst": ADDED_ONLINK, "dev": "ens5"}],
    )
    run_id = "egressstale1"

    run, reasons, built = _drive(root, run_id)

    assert run["state"] == "failed"
    assert reasons == ["egress_stale"]
    assert not built, "a refused launch built nothing"


def test_a_loaded_plan_that_matches_launches_the_worker(
    tmp_path: Path, unchecked_launch: None
) -> None:
    """The control: with the plan it has loaded, the run is built and the
    launch is tried. It fails here because the chain below it needs root, and
    for no reason of the way out."""
    root = _host_root(tmp_path)
    run_id = "egressfresh1"

    run, reasons, built = _drive(root, run_id)

    assert run["state"] == "failed", "no worker can start without root here"
    assert [code for code in reasons if code in EGRESS_CODES] == []
    assert built, "the run was built and the launch was reached"

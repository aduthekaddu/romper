"""What a sandboxed worker reaches through its egress helper, and what it does
not.

A worker's sandbox has its own network namespace, so its only way out is the
helper romper starts beside it in the host's namespace. These tests give a
local root that helper and read back what one worker could reach: the outward
listener of the machine the tests run on, and nothing that lives inside the
namespace it left behind. The firewall rules that narrow the way out further
belong to a host, and C12's Level 3 proves those.

They need Linux, the sandbox binary of `tests/test_runs_sandbox_e2e.py`, and
the helper, at the path a romper host installs it at, because Ubuntu's own
AppArmor profile grants that path alone the user namespaces the helper needs.
Without the helper they skip by name; CI installs the package and sets
`ROMPER_REQUIRE_EGRESS=1`, which makes them fail there instead.
"""

import json
import os
import socket
import sys
from pathlib import Path

import pytest
from conftest import RunDaemon
from test_runs_core_e2e import LocalRunsEnv
from test_runs_sandbox_e2e import (
    _abstract_listener,
    _accepted,
    _completed_run,
    _host_ipv4,
    _loopback_listener,
    _probe_report,
    _seed_probe_marker,
)

from romper.runs.layout import HOST_EGRESS_HELPER

pytest_plugins = ["test_runs_core_e2e", "test_runs_sandbox_e2e"]

# Whether a machine without the helper fails instead of skipping. CI sets it.
# The helper itself is the one a host installs; a machine that keeps it
# somewhere else names that path in ROMPER_TEST_EGRESS.
EGRESS_BINARY_ENV = "ROMPER_TEST_EGRESS"
REQUIRE_EGRESS_ENV = "ROMPER_REQUIRE_EGRESS"
# The resolver a worker of these tests is given. Nothing here resolves a name:
# every target is an address, so what this proves is the file the worker reads.
TEST_RESOLVER = "1.1.1.1"
RENDERED_RESOLV_CONF = f"nameserver {TEST_RESOLVER}\noptions timeout:2 attempts:2\n"


def _egress_unavailable() -> str | None:
    """Why this machine cannot carry a worker's traffic out, or None."""
    if sys.platform != "linux":
        return "the egress helper needs Linux network namespaces"
    helper = _egress_helper()
    if not helper.is_file() or not os.access(helper, os.X_OK):
        return f"{helper} is not an executable file, so no helper can be run"
    return None


def _egress_helper() -> Path:
    return Path(os.environ.get(EGRESS_BINARY_ENV) or HOST_EGRESS_HELPER)


@pytest.fixture(scope="session")
def egress_binary() -> Path:
    """The egress helper, or the one named skip these tests take without it."""
    reason = _egress_unavailable()
    if reason is not None:
        if os.environ.get(REQUIRE_EGRESS_ENV) == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return _egress_helper()


def _add_egress_config(
    runs_env: LocalRunsEnv, bwrap: Path, helper: Path, resolver: str = TEST_RESOLVER
) -> None:
    """Add the local-only `[runs.sandbox]` table with a way out, so every
    worker of this root runs inside that binary with that helper beside it."""
    with runs_env.config_path.open("a", encoding="utf-8") as handle:
        handle.write(
            f"\n[runs.sandbox]\nbwrap = {json.dumps(str(bwrap))}\n"
            f"egress = {json.dumps(str(helper))}\n"
            f"resolver = {json.dumps(resolver)}\n"
        )


def _start_egress_daemon(
    runs_env: LocalRunsEnv,
    bwrap: Path,
    helper: Path,
    run_daemon,
    *,
    resolver: str = TEST_RESOLVER,
    run_under: list[str] | None = None,
) -> RunDaemon:
    _add_egress_config(runs_env, bwrap, helper, resolver)
    daemon = run_daemon(
        runs_env.local_root, runs_env.config_path, launcher=run_under or ()
    )
    assert daemon.notify == "READY=1", daemon.output()
    return daemon


@pytest.fixture
def egress_runs_env(
    unserved_runs_env: LocalRunsEnv,
    sandbox_binary: Path,
    egress_binary: Path,
    run_daemon,
) -> LocalRunsEnv:
    """A local root whose daemon runs every worker inside the sandbox with the
    egress helper beside it."""
    _start_egress_daemon(unserved_runs_env, sandbox_binary, egress_binary, run_daemon)
    return unserved_runs_env


def _outward_listener() -> tuple[socket.socket, str, int]:
    """A listener on this machine's own non-loopback address: the one endpoint
    a worker's way out is meant to reach. Its address belongs to the host's
    network namespace, so a sandbox without a helper cannot reach it at all."""
    address = _host_ipv4()
    if address is None:
        pytest.skip("this machine has no non-loopback IPv4 address to reach")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((address, 0))
    sock.listen(2)
    sock.setblocking(False)
    return sock, address, sock.getsockname()[1]


def test_egress_reaches_out_while_loopback_and_abstract_sockets_stay_closed(
    egress_runs_env: LocalRunsEnv,
) -> None:
    """The helper carries a worker's traffic to an address of the host's own
    namespace, and carries nothing back into the namespace the worker left: a
    loopback listener and an abstract socket of that host stay out of reach,
    and neither sees a connection."""
    runs_env = egress_runs_env
    abstract_name = f"romper-egress-{runs_env.base_sha[:12]}"
    abstract = _abstract_listener(abstract_name)
    loopback, loopback_port = _loopback_listener()
    outward, outward_address, outward_port = _outward_listener()
    try:
        _seed_probe_marker(
            runs_env,
            [
                {
                    "name": "outward",
                    "kind": "tcp",
                    "address": outward_address,
                    "port": outward_port,
                },
                {
                    "name": "loopback",
                    "kind": "tcp",
                    "address": "127.0.0.1",
                    "port": loopback_port,
                },
                {"name": "abstract", "kind": "abstract", "address": abstract_name},
            ],
        )

        run_id = _completed_run(runs_env, "SYNTHETIC-EGRESS-REACHES-OUT")

        assert _probe_report(runs_env, run_id) == {
            "outward": "connected",
            "loopback": "ECONNREFUSED",
            "abstract": "ECONNREFUSED",
        }
        assert _accepted(outward) == 1
        assert _accepted(loopback) == 0
        assert _accepted(abstract) == 0
    finally:
        abstract.close()
        loopback.close()
        outward.close()

"""Publishing the run service on the tailnet, and nothing else.

The desktop's publisher already holds the whole ownership story: its own
record beside the entry, an `If-Match` update, refusal of a port another
entry holds, a readback that must differ in exactly the entry it owns, and a
removal that leaves every other entry in place. The run service publishes the
same way to another port, another target and another record, so this is that
publisher with those three values and no logic of its own.

Tailnet only, for three reasons that do not depend on each other: Serve binds
the tailnet addresses alone, the target is a Unix socket that only root and
the Tailscale daemon can reach, so no loopback exception exists for it, and
nothing adds the run service to the Cloudflare Tunnel (Decision 5).
"""

import subprocess
from pathlib import Path

from romper.mcp.serve import TailscaleServe
from romper.provision import host
from romper.runs.layout import HOST_HTTP_SOCKET

# What the tailnet proxy reaches, as root. There is no port to publish.
TARGET = f"unix:{HOST_HTTP_SOCKET}"
# The record of the one entry romper owns for the run service.
STATE = host.ETC / "runs-serve.json"


class RunsServe(TailscaleServe):
    """Romper's own Serve entry for the run service."""

    def __init__(self, *, state_path: Path = STATE, runner=subprocess.run) -> None:
        super().__init__(
            state_path=state_path,
            target=TARGET,
            # The REST routes and the MCP mount are both under the root of the
            # app, so the endpoint is the name and the port with no path.
            path="",
            # What a refusal calls this entry. Not "runs": only the layout
            # names a run path, and that word is one (tests/test_runs_layout).
            label="run service",
            runner=runner,
        )

# Romper feature verification map

Read the relevant feature file before driving it. Every Level 3 path uses the [host session](../references/host-session.md) before and after the entire operation, including cleanup. Commands marked `[mac]` run at the checkout root. Commands marked `[host]` run through `ssh romper` or in the host terminal. Capture private diagnostics locally and publish only reviewed assertions.

| Feature and slice | User entry points and proof commands | Level |
| --- | --- | --- |
| [Scaffold, slice 1](scaffold.md) | `make check`, `[mac] ./setup --help`, `[mac] uv run --locked romper --help` | 1 |
| [Desktop node, slice 2](node.md) | `[mac] ./setup HOST`, `[host] romper node cloudflare --check`, `[host] romper start`, `[host] romper stop`, `[mac] uv run --locked romper uninstall HOST` | 3 |
| [Desktop stream, slice 2](stream.md) | `[mac] uv run --locked --group smoke python tests/stream_smoke.py HOST --out "$proof/stream"` | 3 |
| [Apps, slice 3](apps.md) | `[host] romper apps list --json --verify`, `[host] romper apps launch chrome`, `[mac] uv run --locked --group smoke python tests/apps_smoke.py HOST --out "$proof/apps"` | 3 |
| [Backup, slice 4](backup.md) | `[host] romper backup now`, `restore`, `sources`, `status`, `pause`, `resume`; `uv run --locked python tests/backup_proof.py --out "$proof/backup-local"` | 3, with supplemental local proof |
| [Computer-use MCP, slice 5](mcp.md) | `[host] romper token add NAME`, `token revoke NAME`, `mcp status`, `mcp publish`, `mcp unpublish`; `[mac] uv run --locked python tests/mcp_smoke.py HOST --out "$proof/mcp"` | 3 |
| [Usage ledger, slice 6](usage.md) | `[host] romper usage refresh`, `show`, `plan`, `statusline`; `[mac] uv run --locked romper sync`; `tests/usage_smoke.py`, `tests/usage_parity.py` | 3, with supplemental local proof |
| [Wall and notifications, slice 7](wall.md) | `[host] romper notify configure`, `serve`, `hook`, `status`, `recent`; `[mac] uv run --locked --group smoke python tests/wall_smoke.py --local --out "$proof/wall-local"` and `tests/wall_smoke.py HOST --out "$proof/wall"` | 3, with supplemental local proof |
| [WebRTC fast lane, slice 8](../references/planned-slices.md#slice-8-webrtc-fast-lane) | `[host] romper fast-lane start`, `status`, `stop`; `[mac] uv run --locked --group smoke python -m romper.bench.stream_probe --help` | 3 |

Check the command modules and each script's `--help` when they change. A feature pass covers all its required entry points. Record unexercised paths separately. The local backup script reports an INCONCLUSIVE full slice by design. The app script's zero exit code does not establish that every catalog app was installed.

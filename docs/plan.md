# What is implemented

The product decisions are in [decisions.md](decisions.md). Current behavior is in [the architecture](../ARCHITECTURE.md). This page only says which slice is in the tree.

"Implemented" means the code is on `main`. It does not mean a live host proof was re-run for this page. Live checks stay in the feature recipes under `.agents/skills/verify-romper/`. Local checks cannot establish Access, installed apps, timers, an external backup, or isolation on a shared host.

| Slice | State | Pull request | Where to read |
| --- | --- | --- | --- |
| 1. Scaffold and checks | Implemented | 2 | [CONTRIBUTING.md](../CONTRIBUTING.md) |
| 2. Desktop node | Implemented | 3 | [Architecture](../ARCHITECTURE.md), [Host](host.md) |
| 3. App catalog | Implemented | 4 | [Apps](apps.md) |
| 4. Encrypted backup | Implemented | 5 | [Backup](backup.md) |
| 5. Computer-use MCP | Implemented | 7 | [MCP](mcp.md), [Threat model](threat-model.md) |
| 6. Usage ledger | Implemented | 12 | [Usage](usage.md) |
| 7. Machine wall and pushes | Implemented | 15 | [Notify](notify.md), [Wall design](wall-design.md) |
| 8. WebRTC fast lane | Not implemented |  | [Build brief](slices/08-fast-lane.md) |

Slices 3, 4, and 5 can be read apart. They added their own command modules, install scripts, and units. Three files are shared when two of those slices change together. They are `pyproject.toml`, `uv.lock`, and `remote/versions.env`. Slice 8 waits on slice 5 because both touch Tailscale Serve.

## Slice 8. WebRTC fast lane

A second Selkies process would serve the same X display in WebRTC mode with resize off, so only the main lane changes the screen size. It listens on loopback, behind the `inet romper` table. Tailscale Serve publishes it by proxying to a root-private Unix socket, the same shape as MCP, because the table refuses root on the TCP port and `tailscaled` runs as root. It has no TURN server, no Cloudflare route, and no bearer token. Tailnet membership is the gate. Anyone on the tailnet who can open that port can use the desktop, and with `agent_root = true` that is root. Basic auth stays off, matching the main lane. Both lanes share one desktop session, one keyboard, and one pointer. If clipboard or input conflicts appear while both are open, the fast lane becomes view-and-input only, with clipboard sync off. Uninstall removes the recorded fast-lane Serve entry and does not touch the MCP entry.

The lane stays only if a measurement set up before the run shows a higher frame rate and a lower input-to-display delay than the websocket lane, inside a CPU budget chosen before the run. The build sequence, the failing test, and the stop conditions are in [the slice 8 brief](slices/08-fast-lane.md). The proof gate is in [planned slices](../.agents/skills/verify-romper/references/planned-slices.md).

One display per agent, and a screen recorder, are not slices of this version. [Decision 14](decisions.md) leaves them for later.

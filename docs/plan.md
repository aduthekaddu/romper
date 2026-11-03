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
| 8. WebRTC fast lane | Trial rejected |  | [Fast lane](fast-lane.md) |

Slices 3, 4, and 5 can be read apart. They added their own command modules, install scripts, and units. Three files are shared when two of those slices change together. They are `pyproject.toml`, `uv.lock`, and `remote/versions.env`. Slice 8 reuses slice 5's checks for Tailscale Serve ownership.

## Slice 8. WebRTC fast lane

The opt-in trial serves the same X display in WebRTC mode. Only the main lane changes the screen size. Tailscale Serve connects through a root-private Unix socket. The existing firewall protects Selkies' loopback listener and restricts the WebRTC media port to the Tailscale interface. Tailnet access grants desktop control, including root when `agent_root = true`. The fast lane has a separate Serve record from MCP. If sharing the clipboard causes a conflict, keep view and input available and turn off fast lane clipboard sync. See the [fast lane guide](fast-lane.md) for commands and ports.

The lane stays only if a measurement set up before the run shows a higher frame rate and a lower input-to-display delay than the websocket lane, inside a CPU budget chosen before the run. The build sequence, the failing test, and the stop conditions are in [the slice 8 brief](slices/08-fast-lane.md). The proof gate is in [planned slices](../.agents/skills/verify-romper/references/planned-slices.md).

One display per agent, and a screen recorder, are not slices of this version. [Decision 14](decisions.md) leaves them for later.

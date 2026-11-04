# romper v2 plan

v2 completes romper. It turns the Ubuntu host into a vendor-neutral cloud-agent runner and multi-display desktop that you and any connected agent or coordinator bot can drive over Tailscale. Nothing is deferred to a later version.

You can connect Claude, ChatGPT, Codex, Antigravity, Grok, Grok Bot, Cursor, OpenCode, Hermes, or any other MCP or HTTP client. Every connected client can drive an isolated desktop display like a human, record the session, start and steer concurrent background coding runs across any installed CLI, and ask the host to open a draft pull request.

No v2 slice is implemented yet. The [v1 slice record](archive/v1-plan.md) lists what shipped in v1. The [architecture](../ARCHITECTURE.md) and [guides](README.md) describe current behavior on `main`.

## Release slices

| Slice | Depends on | Done when |
| --- | --- | --- |
| [1. Multi-agent catalog, sign-in checks, and hooks](slices/v2-01-agents.md) | v1 | `agy` and `cursor-agent` join the pinned catalog. `[host] romper apps list` verifies live or unexpired logins across all seven coding CLIs ([#18](https://github.com/aduthekaddu/romper/issues/18)). `romper-notify` and `romper-usage` support every catalog agent. |
| [2. Human desktop MCP, per-agent displays, and session recording](slices/v2-02-desktop.md) | Slice 1 | MCP clients drive isolated `Xvfb` displays with full pointer, window, clipboard, accessibility, and scoped command tools. `ffmpeg` records sessions to `.mp4` files playable in the web UI. |
| [3. Cloud-agent run manager and live steering](slices/v2-03-runs.md) | Slices 1 and 2 | MCP clients and REST, SSE, or webhook coordinators start, follow, steer, resume, and stop concurrent sandboxed runs across all seven CLIs and generic ACP workers ([#13](https://github.com/aduthekaddu/romper/issues/13)). |
| [4. Draft pull request publisher and bot triggers](slices/v2-04-publish.md) | Slice 3 | A separate publisher with a repo-scoped GitHub credential pushes a branch and opens one idempotent draft pull request bound to the reviewed run revision ([#13](https://github.com/aduthekaddu/romper/issues/13)). |
| [5. Operational alerts, persistent backup status, and web wall](slices/v2-05-alerts.md) | Slices 1, 2, and 3 | The wall keeps backup results across reboots ([#20](https://github.com/aduthekaddu/romper/issues/20)), shares one theme stylesheet ([#19](https://github.com/aduthekaddu/romper/issues/19)), shows active runs and recordings, and sends pushes on backup failure ([#17](https://github.com/aduthekaddu/romper/issues/17)) and low plan quota ([#16](https://github.com/aduthekaddu/romper/issues/16)). |

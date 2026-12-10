# Decisions

Each entry gives the decision and the reason. The [v1 slice record](archive/v1-plan.md) shows what shipped in v1. The [v2 plan](plan.md) records the v2 release that completes the project.

## Settled before any v0.1 code was written

1. **A new project with no inherited code.** An earlier terminal-first gateway proved the features below, but its code grew too large to carry. romper keeps its features and none of its code.
2. **A desktop workspace with its own login.** It must be useful on its own, and a larger workspace product can consume it later over HTTP and MCP.
3. **One supported host for v0.1: Ubuntu 24.04 x86_64.** romper runs under a dedicated `romper` user and leaves every other service on the host untouched.
4. **Personal values stay out of the repository.** The hostname, email and zone live only in a gitignored `romper.toml`. Tracked files use placeholders.
5. **Cloudflare Access for the browser, Tailscale for machine-to-machine.** The browser login is a one-time email code from Cloudflare Access, so romper has no login code of its own. The computer-use MCP and the fast lane are reachable only over Tailscale, and each MCP client holds its own revocable token.
6. **Xfce on X11 with a GNOME look, streamed by Selkies over WebSocket.** GNOME itself allows one session per user and needs OpenGL, which means slow software rendering on a host without a GPU. Xfce stays light, works well with Selkies, and can run several displays later.
7. **Browser first.** Native clients can come after one working version.
8. **Agents get the whole machine, by opt-in.** `agent_root = true` gives the `romper` user passwordless sudo and polkit approval. It is off by default, because anyone who passes Access, holds an MCP token or controls the `romper` account then has root.
9. **A pinned app catalog.**
   - GUI: Chrome, Claude Desktop, ChatGPT/Codex, Cursor and Hermes Desktop.
   - CLIs: Claude Code, Codex, OpenCode, Grok Build and Hermes.
   - Each pinned by version and sha256, and updated only on request.
10. **Computer-use MCP without a shell tool in v0.1.** Screenshot, click, type, key, scroll and launch an app, with every call logged. SSH already covers the shell in v0.1.
11. **A usage ledger, not just quota bars.**
    - Coverage: cost and tokens by hour, day and month, split by agent, model and machine, for Claude, Codex, OpenCode, Grok, Hermes and Cursor.
    - A value view sets each plan's price against the API-equivalent cost of what was used.
    - Numbers romper cannot read show `unknown`.
12. **Nothing scheduled on your Mac.** Background jobs drain the battery. The Mac syncs its usage only when you run `romper sync`.
13. **Configurable, encrypted backups.**
    - restic, with Cloudflare R2 as the default destination.
    - Hourly by default, keeping 24 hourly, 7 daily, 4 weekly and 6 monthly snapshots.
    - Restores go to a separate folder, and a monthly check restores a sample.
14. **Deferred from v0.1 to v2.** v0.1 deferred one display per agent and session recording to [v2 Slice 2](slices/v2-02-desktop.md). Filesystem rewind is dropped, because the target host's root filesystem is ext4, not btrfs.
15. **A bash installer and one Python package.** The bash installer sets up the host. One Python package (`uv`, the MCP SDK) provides the `romper` CLI on both the Mac and the host, plus the web pages and the MCP server. `./setup HOST` runs from the Mac, deploys the package to the host, and is safe to re-run.

## v2 Slice 3, settled on 2026-12-09

Sub-slices 3B and 3C of [v2 Slice 3](slices/v2-03-runs.md) build on these entries.

16. **Slice 3 answers `approval.requested` with a bounded fail-closed denial.** The run records each approval request, redacted, and denies it, so a run never hangs and the sandbox boundary stays intact. Slice 3 ships no interactive approval-response command, tool, or route. Auto-approve and approval-bypass flags stay ruled out. Doc ID: `romper/adr-0016`.
17. **Slice 3 reads each repository from a local copy that the operator provisions.** The operator declares a local bare mirror or local repository path under `[runs.repos.<slug>]` in `/etc/romper/romper.toml`. `create` resolves the configured `base_ref` to a 40-hex `base_sha`. Slice 3 then needs no network fetch and no host credential. Whether `create` accepts a per-run `base_ref` or `base_sha` override is still open. Until it is decided, 3B uses only the configured `base_ref`. Doc ID: `romper/adr-0017`.
18. **Slice 3B runs each worker in its own network namespace.** The worker launcher passes `bwrap --unshare-net`, so a worker has only its own loopback. In a shared namespace, a `romper-run` worker on an Ubuntu 24.04 host reached abstract Unix sockets, among them X11, D-Bus, and root-owned control sockets. It also reached the host's own addresses and ports. One flag blocks both. Tier 1 CI can prove it once the `check` job installs `bubblewrap`, which 3B adds. The `inet romper` egress guards for the `romper-run` UID still land in 3B as a second layer. Workers have no network in 3B. Before any real adapter runs, Sub-slice 3C must add an egress path and DNS from a generated `resolv.conf`, never the host's file. The rejected option was a shared namespace with a confining worker AppArmor profile. It is untested, and workers could still bind host ports. Doc ID: `romper/adr-0018`.
19. **`romper run create --wait` exits 0 only when the run settles `completed`.** Any other outcome exits 1 with an error code: `run_stopped`, `run_interrupted`, the failure code stored with a `failed` run, `wait_timeout`, or `daemon_unavailable`. The run goes out as JSON on stdout with or without `--json`, unless `daemon_unavailable` refused the request before a run existed. Without `--json`, the code also goes to stderr. Doc ID: `romper/adr-0019`.

# Cloud-agent run manager and live steering

> **Status: Shipped.** Sub-slices 3A to 3F are in `main`, and the table under [Phased delivery sequence](#phased-delivery-sequence) names their pull requests. The last host acceptance run was on 2026-12-27. Its verdict is **INCONCLUSIVE**, not a full pass, because three of the nine adapters had no sign-in to run with; [its result](#host-acceptance-gate-sub-slice-3f) lists every row. Issue [#13](https://github.com/aduthekaddu/romper/issues/13) provides product scope context only and is not evidence of shipped functionality. Below, the baseline inventory and the plans are kept as they were written, before Slice 3 began. Where they call a path, command or route proposed or unshipped, read [ARCHITECTURE.md](../../ARCHITECTURE.md) and [the host guide](../host.md) for what romper does now.

This slice builds a self-hosted cloud-agent run manager modeled on how coordinator bots such as Grok Bot drive Cursor Cloud Agents. Any authorized, repository-scoped MCP client or HTTP coordinator on your tailnet will be able to start coding runs on any installed catalog agent CLI, stream ordered events, steer a running turn, queue follow-up turns, run jobs concurrently in isolated worktrees, and inspect the resulting diff and artifacts. This slice covers the run execution and steering scope of [#13](https://github.com/aduthekaddu/romper/issues/13) while keeping draft PR publishing and inbound triggers in [Slice 4](v2-04-publish.md) and web wall / operational alerts in [Slice 5](v2-05-alerts.md).

> **Reviewed baseline:** Romper `main` at `cccdfccb0e05`. AGY (Gemini 4 Neon XHigh) inspected `a43cabe`; the only intervening changes are the Droid CI removal and the notification test fix. Neither adds run-manager code.

**Start here:** 3A is one local, `--local-root`, fixture-backed run from start to stop against one approved scratch repository. Make each real CLI E2E test fail first on its intended assertion, then get that identical test to pass. Persist state in SQLite, capture snapshots in a run-isolated trusted Git store, and assert that **this fixture run leaves the source checkout unchanged** (without claiming same-user process groups enforce filesystem write denial). Leave OS-enforced sandboxing, real vendor CLIs, live steering, remote access, remaining adapters, GUI artifacts, and full host acceptance for separate PRs.

## Baseline inventory: shipped in `main` vs. unshipped

### Already shipped in `main` (reusable foundations)

| Area | Inspected paths and identifiers | Current behavior relevant to Slice 3 |
| --- | --- | --- |
| CLI discovery | `romper/cli.py` (`build_parser`, `main`), `romper/commands/*.py` | Auto-discovers modules in `romper/commands/` exposing `register(subparsers)` (13 command modules currently; no `run.py`). |
| Config & ports | `romper/config.py` (`Config`, `Config.env`, `parse`, `load`), `config/romper.example.toml` | Validates `[access]`, `[desktop]`, `[ports]`, `[recording]`, `[fast_lane]`, `[apps]`, `[backup]`, `[notify]`. Reserves TCP ports `8780` (`stream`), `8781` (`tunnel_metrics`), `8782` (`mcp`), `8443` (`mcp_https`), `8783` (`web`), plus opt-in `8784` (`fast_stream`), `8444` (`fast_https`), and UDP `8785` (`fast_media`). |
| Local-root CLI testing | `romper/commands/backup.py` (`--local-root`), `tests/backup_proof.py` | Established pattern for driving a host CLI end-to-end against an isolated temp tree without `sudo`, systemd, or touching `/etc/romper`. |
| Auth tokens & audit | `romper/mcp/tokens.py` (`Tokens`, `SCOPES`, `AUTH_SCOPES`), `romper/mcp/audit.py` (`Audit`, `Audit.record`, `_open_private`, `_digest`), `romper/commands/mcp.py` (`run_token`) | SHA256-hashed bearer tokens in `0700`/`0600` root-only files with `O_NOFOLLOW`, `fcntl.flock`, and `hmac.compare_digest` (currently only `mcp`, `mcp:exec`, `usage-sync`). Write-before-act 10 MiB rotating JSONL audit with SHA256+length redaction (`romper/mcp/audit.py` is currently coupled to `romper.mcp.tools.TOOLS`). |
| Tailscale Serve & HTTP/MCP | `romper/mcp/serve.py` (`TailscaleServe`, `McpServe`, `occupied`, `matches`, `without_entry`), `romper/mcp/server.py` (`BearerGate`, `create_app`, `serve`, `StreamableHTTPSessionManager`, `TransportSecuritySettings`), `romper/commands/fast_lane.py` (`publisher`) | Reusable versioned ETag/`If-Match` Tailscale Serve manager over `/var/run/tailscale/tailscaled.sock` targeting root-private Unix sockets, plus Starlette/uvicorn + official MCP SDK Streamable HTTP transport with DNS-rebinding Host/Origin checks. |
| Displays & recordings | `romper/display.py` (`DisplayManager`, `DisplaySession`, `state_lock`), `remote/units/romper-display@.service`, `remote/desktop/session.sh`, `romper/record.py` (`Recorder`, `Recording`, `RecordingPolicy`, `valid_video`), `romper/web/routes_recordings.py` | Allocates isolated `Xvfb :78..:199` units (`romper-display@.service`) running Xfce as `romper` with a `0700` runtime dir (`/run/romper/display-%i`) and records via transient `systemd-run --unit=romper-record-<id>` into `/var/lib/romper/recordings/<id>.mp4` (`root:romper`, `0640`), which `romper-web` lists and serves to browser clients. Note: `DisplayManager.start` hardcodes `reserved = {8780..8785, 8443, 8444}` plus `*_PORT` from `/etc/romper/romper.env`, and `DisplayManager.stop()` currently checks only display number (not `DisplaySession.generation`). |
| Cgroup & process cleanup | `romper/mcp/tools.py` (`DesktopTools.exec`, `_stop_exec_scope`), `romper/apps.py` (`System.as_user`, `System.stop_processes`) | Transient `systemd-run --system --scope` with `KillMode=control-group`, `KillSignal=SIGKILL`, `BindsTo`, and explicit `cgroup.events` (`populated 0`) drain checks targeting ONLY the exact recorded unit name; `setpriv --no-new-privs`, `env -i`, and `pidfd_open`/`pidfd_send_signal` for race-free signaling. |
| Catalog, sign-in & bwrap | `catalog/{codex,claude-code,grok,agy,cursor-agent,opencode,hermes}.toml`, `romper/signin.py` (`cli_state`, `_CHECKS`), `remote/apparmor/romper-codex-bwrap` | Pins all 7 coding CLIs (`codex 0.163.0`, `claude-code 2.1.304`, `grok 1.0.62`, `agy 1.5.0`, `cursor-agent 2026.10.22-27dcf5f`, `opencode 1.19.3`, `hermes 0.22.2`). `codex.toml` ships `codex-resources/bwrap` (`0750`, group `romper`, AppArmor `romper-codex-bwrap`). `hermes.toml` installs under `/home/romper/.hermes/hermes-agent`. `signin.cli_state()` hardcodes `desktop.USER` (`romper`), desktop D-Bus/runtime env, and `desktop.as_desktop_user()`. |
| Usage ledger | `romper/usage/store.py` (`Ledger`, `DATABASE`, `Ledger.ingest`, `MACHINE`), `romper/usage/model.py` (`AGENTS`, `Batch`, `Record`, `Counts`, `identity`), `romper/usage/parsers/codex.py` | SQLite ledger at `/var/lib/romper/usage/usage.sqlite3` (`root:romper`, `0640`) keyed by `(machine, agent, event_id)`; `romper-usage.service` scans `/home/romper`. `Ledger.ingest()` deduplicates only identical `(machine, agent, event_id)` keys and marks conflicts if `model` or `timestamp` diverges; `parsers/codex.py` explicitly separates cumulative counters from per-step increments. |
| Host install, firewall & proof | `remote/install.sh`, `remote/lib.sh` (`UNITS`, `OWNED`, `ACCOUNTS`, `preflight`, `account`, `unit`, `port_free`), `remote/install.d/{10-base,40-firewall,60-apps,80-mcp,90-usage}.sh`, `remote/uninstall.sh`, `remote/host-diff.sh`, `tests/mcp_smoke.py` (`compare_serve`, `without_serve_sockets`, `Host`), `.github/workflows/check.yml` | Strict ownership ledger (`/var/lib/romper/owned`, `/var/lib/romper/accounts`), `table inet romper` loopback firewall admitting only `romper` and `romper-tunnel` (no runs rules yet), and GitHub-hosted `ubuntu-24.04` CI running `make check` (`shell`, `lint`, `test`, `secrets`). Note: `remote/host-diff.sh` accepts several `romper-*` prefixes and omits transient `.scope` units, and `tests/mcp_smoke.py:compare_serve` currently hardcodes `unix:/run/romper-mcp/http.sock`. |

### What Slice 3 set out to build, as proposed

- **Core run package (proposed)**: `romper/runs/` (`__init__.py`, `store.py`, `worktree.py`, `audit.py`, `sandbox.py`, `readiness.py`, `usage.py`, `manager.py`, `tokens.py`, `server.py`, `mcp_tools.py`, `webhooks.py`, `serve.py`, `adapters/{__init__,base,codex,claude,grok,agy,cursor_agent,opencode,hermes,acp,cli}.py`).
- **CLI module (proposed)**: `romper/commands/run.py` (auto-discovered by `romper/cli.py`).
- **Host installer, firewall, AppArmor, and units (proposed)**: `remote/units/romper-runs.service`, `remote/units/romper-run-display@.service`, `remote/install.d/96-runs.sh`, `remote/apparmor/romper-run-bwrap`, standalone root-owned Hermes run runtime outside `/home/romper`, plus targeted additions to `romper/config.py`, `config/romper.example.toml`, `romper/display.py`, `romper/record.py`, `remote/lib.sh`, `remote/install.sh`, `remote/install.d/10-base.sh`, `remote/install.d/40-firewall.sh`, `remote/uninstall.sh`, and `tests/mcp_smoke.py` (`compare_serve` target parameter).
- **Verification suites and docs (proposed)**: `tests/fixtures/runs/*`, `tests/test_runs_*_e2e.py`, `tests/runs_smoke.py`, `.agents/skills/verify-romper/features/runs.md`, plus updates to `ARCHITECTURE.md`, `docs/host.md`, `docs/threat-model.md`, and `.agents/skills/verify-romper/references/planned-slices.md`.

## Scope preservation, maintainer decisions, and exclusions

### Preserved Slice 3 target scope (delivered across Sub-slices 3A–3F)

1. **Dedicated service & storage**: `romper-runs.service` backed by SQLite WAL at `/var/lib/romper/runs/runs.sqlite3` and an append-only write-before-act audit log at `/var/log/romper/runs-audit.jsonl` (root-owned, mode `0600`), published over Tailscale Serve on its own recorded HTTPS port and root-private Unix socket (`/run/romper-runs/http.sock`).
2. **Host CLI**:
   - Run operations: `[host] sudo romper run create|list|show|message|steer|interrupt|stop|resume|events|diff|artifacts|agents`
   - Daemon & Serve lifecycle (non-colliding namespace reserving `romper run publish` for Slice 4): `[host] sudo romper run daemon` (systemd `ExecStart`) and `[host] sudo romper run serve enable|disable|status`
   - Run token management (isolated from MCP's `romper token`): `[host] sudo romper run token add|list|revoke`
3. **Dual authenticated remote interfaces** over the same run state machine, gated by revocable, repo-scoped bearer tokens (`runs:read`, `runs:create`, `runs:steer`, `runs:stop`, `runs:publish`):
   - **MCP tools**: `run_create`, `run_list`, `run_get`, `run_message`, `run_steer`, `run_interrupt`, `run_stop`, `run_resume`, `run_events`, `run_diff`, `run_artifacts`, `agents_list`.
   - **REST, SSE, and signed webhooks**: `POST /v1/runs` (with `Idempotency-Key`), `GET /v1/runs`, `GET /v1/runs/{id}`, `POST /v1/runs/{id}/messages` (`delivery: "queue"` or `"steer"`), `POST /v1/runs/{id}/interrupt`, `POST /v1/runs/{id}/stop`, `POST /v1/runs/{id}/resume`, `GET /v1/runs/{id}/events` (resumable SSE with `Last-Event-ID` and cursor pagination), `GET /v1/runs/{id}/diff`, `GET /v1/runs/{id}/artifacts`, `GET /v1/runs/{id}/artifacts/{artifact_id}`, `GET /v1/agents`, and HMAC-SHA256 signed outgoing webhooks with retry backoff.
4. **Canonical normalized event stream**: `run.queued`, `run.started`, `message.user`, `message.assistant`, `tool.started`, `tool.finished`, `command.output`, `file.changed`, `approval.requested`, `artifact.created`, `usage.updated`, `run.finished`.
5. **Worker adapters** in `romper/runs/adapters/`:
   - **Codex (`codex`)**: `codex app-server` over JSON-RPC stdio for live turn steering and interrupts, with `codex exec --json` and `codex exec resume` fallback (see [non-interactive Codex docs](https://developers.openai.com/codex/noninteractive)).
   - **Claude Code (`claude`)**: `claude -p --output-format stream-json --input-format stream-json --verbose --permission-mode bypassPermissions --resume <session-id>`.
   - **Grok Build (`grok`)**: `grok agent --always-approve stdio` (ACP) and `grok -p --output-format streaming-json --session-id <id> --resume <id>`.
   - **Antigravity (`agy`)**: `agy acp` (ACP stdio) and `agy -p --output-format stream-json --input-format stream-json --conversation <id>`.
   - **Cursor CLI (`cursor-agent`)**: `cursor-agent -p --output-format stream-json --stream-partial-output --resume <chatId>`.
   - **OpenCode (`opencode`)**: One process per turn with `opencode run --format json --session <id>`.
   - **Hermes Agent (`hermes`)**: `hermes chat --format stream-json --query-file - --resume <id>`, with the prompt on its standard input, backed by a standalone root-owned runtime outside `/home/romper`.
   - **Generic ACP and CLI adapters**: configurable command templates speaking the [Agent Client Protocol](https://agentclientprotocol.com/protocol/v1/session-setup) or newline-delimited JSON.
   - *(Exact vendor CLI flags, sandbox flags, and wire frames remain unverified against the pinned binaries until their Tier 2A/2B gates.)*
6. **Concurrency, worktree isolation, and sandboxing**: Configured global and per-agent concurrency limits; isolated per-run worker checkout at `/var/lib/romper/runs/<id>/worktree` materialized from the operator-provisioned repository path (Decision 2); authoritative trusted snapshot store at `/var/lib/romper/runs/<id>/snapshots.git` (`root:root`, `0700`); workers running as dedicated non-root `romper-run` inside `bwrap` (with optional Docker backend only if explicitly configured and already installed) binding only the run worktree read-write and explicitly approved run-only provider credentials when required; never exposing `/home/romper`, `/etc/romper/secrets/`, or `agent_root`.
7. **Opt-in GUI profiles & private run artifacts**: Opt-in GUI profile reserves a unique `:N` (`N >= 78`) generation via `DisplayManager`, starts a bare `Xvfb` owned by `romper-run` (`romper-run-display@<N>.service`, no `romper`-owned Xfce), mounts only `/tmp/.X11-unix/X<N>` and a per-run Xauthority file into the sandbox, and records directly into a private root-only run artifact directory (`/var/lib/romper/runs/<id>/artifacts/`) served only via repo-scoped run authorization.
8. **Trusted immutable worktree snapshots & accurate usage accounting**: On every turn finish, stop, or interrupt, snapshot the drained worktree (including untracked files) via an unprivileged boundary-checked walker into the root-only trusted `snapshots.git` store (`revision_sha`, `tree_sha`); serve `show`/`diff`/`GET /v1/runs/{id}/diff` strictly from `snapshots.git`; ingest canonical non-overlapping usage into `/var/lib/romper/usage/usage.sqlite3` via a retryable outbox.
9. **Documentation & host proof**: Update `ARCHITECTURE.md`, `docs/host.md`, `docs/threat-model.md`, and `.agents/skills/verify-romper/{features/runs.md,references/planned-slices.md}`.

### Recorded scope tightening and maintainer decisions

The maintainer settled Decisions 1 and 2 on 2026-12-09. Entries 16 and 17 in [docs/decisions.md](../decisions.md) record them.

1. **No root workers or approval-bypass flags; `approval.requested` outcome**:
   - *Recorded scope decision*: Slice 3 intentionally drops the original baseline's opt-in root worker profile and approval-bypass flags, keeping all three host root doors closed (`AGENTS.md`, `docs/threat-model.md`). Workers run strictly as unprivileged `romper-run` and retain adapter approval boundaries.
   - *Decision, 2026-12-09*: Slice 3 keeps the bounded fail-closed denial. The event stream records each `approval.requested` frame from a worker, redacted, and the run denies the request. The denial is a structured refusal over the adapter protocol. If the protocol has no refusal reply, the run interrupts or fails the turn cleanly. Runs never hang, and the sandbox boundary stays intact.
   - *Out of Slice 3*: Slice 3 ships no interactive approval-response command, tool, or route. Auto-approve and approval-bypass flags stay ruled out.
   - *Changed, 2026-12-24*: `claude` and `grok` edit files and run commands without asking, inside the sandbox only. Entry 56 in [docs/decisions.md](../decisions.md) records why and what it costs. Every request that still arrives is denied as above.
2. **Production repository source: Option A, decided 2026-12-09**:
   - *Decision (Option A)*: The operator provisions a local bare mirror or local repository path under `[runs.repos.<slug>]` in `/etc/romper/romper.toml`. `create` resolves the configured `base_ref` to an immutable 40-hex `base_sha`. It records `base_sha` in SQLite and seeds trusted `snapshots.git`. It performs no network fetch and uses no host credential.
   - *Option B, not chosen for Slice 3 (daemon-managed read-only fetch)*: `romper-runs` fetches an operator-configured upstream URL into `/var/lib/romper/runs/repos/<slug>.git` (`root:root`, `0700`) using a strictly **read-only** host credential stored in `/etc/romper/secrets/` (`0600`, never exposed to `romper-run`), executed outside worker checkouts with `GIT_CONFIG_GLOBAL=/dev/null` and `core.hooksPath=/dev/null`, failing closed on fetch errors and pinning the resolved 40-hex `base_sha` before worktree creation. (In Slice 4, private-repo fetch can converge on the read-scoped GitHub App installation token per [v2-04-publish.md](v2-04-publish.md).)
   - *Still open*: whether `create` accepts per-run `base_ref` or `base_sha` overrides within the allowlisted repo. Until the maintainer decides, 3B uses only the configured `base_ref`.
   - *Rules that stay*: Never reuse write-capable or Slice 4 publishing credentials for Slice 3 reads, and never accept client-supplied remote URLs.

### Explicit exclusions (out of scope for Slice 3)

- **Slice 4 ([v2-04-publish.md](v2-04-publish.md))**: No `[host] sudo romper run publish`, `run_publish` MCP tool, `POST /v1/runs/{id}/pr`, `git push` to remotes, `romper/<run-id>` branch publishing, GitHub App/fine-grained publishing credentials, or inbound webhook trigger daemon (`[host] sudo romper triggers serve`). Slice 3 accepts `runs:publish` in token metadata so Slice 4 can consume it without token migration, but no Slice 3 route pushes code or opens PRs.
- **Slice 5 ([v2-05-alerts.md](v2-05-alerts.md))**: No `/romper/runs` HTML page, no `/romper/api/wall` active-runs panel, no `romper/web/theme.css` refactor, no persistent `backup.json` / `restore-check.json`, no `OnFailure=romper-notify-failure@%n.service` drop-ins, and no `[notify] quota_thresholds` alerts.
- **Transport & packaging boundaries**: Never add `romper-runs.service` to Cloudflare Tunnel (Tailscale-only per [Decision 5](../decisions.md)). Do not install Docker onto the host during `./setup HOST`. Do not add new third-party Python runtime dependencies to `pyproject.toml` unless strictly justified (Starlette, uvicorn, Pydantic, and `mcp` are already available in the locked environment; outgoing webhooks can use `urllib`/`http.client` with DNS-pinned sockets).
- **Testing & security boundaries**: No post-hoc unit tests written after implementation (E2E through public boundaries is the primary verification mechanism). No exploit development, sandbox escape payload crafting, or offensive workflows; security E2E tests verify fail-closed denials against synthetic sentinel files and blocked addresses.

## Architecture flow and key design decisions

### Compact architecture flow, as planned

```mermaid
flowchart LR
  subgraph Drivers["Clients and Operators"]
    cli["[host] sudo romper run ..."]
    mcpc["Tailnet MCP Client"]
    httpc["Tailnet REST/SSE Coordinator"]
  end

  subgraph Edge["Tailnet Edge (no Cloudflare)"]
    ts["Tailscale Serve :8445 -> unix:/run/romper-runs/http.sock"]
    fw["nftables inet romper (reserved :8786, nothing listens + IPv4/IPv6/tailscale0 egress guards)"]
  end

  subgraph Daemon["romper-runs.service (root, UMask 0077)"]
    auth["RunsBearerGate (repo + scope tokens in /etc/romper/secrets/runs-tokens/)"]
    audit["Write-Before-Act Audit (/var/log/romper/runs-audit.jsonl, 0600)"]
    db[("SQLite WAL (/var/lib/romper/runs/runs.sqlite3)")]
    mgr["RunManager + Scheduler + Trusted Snapshotter"]
    wh["Signed Webhook Dispatcher (HTTPS + HMAC-SHA256 + DNS-pinned policy)"]
  end

  subgraph TrustedStore["Root-Only Run Authority (unmounted from worker)"]
    cache["Operator repo path ([runs.repos.SLUG] path)"]
    snaps["Trusted Snapshot Store (/var/lib/romper/runs/ID/snapshots.git, root 0700)"]
    arts["Private Run Artifacts (/var/lib/romper/runs/ID/artifacts/, root 0700)"]
  end

  subgraph Worker["Per-Run Isolation (owned transient scope romper-run-ID-TURN.scope)"]
    bwrap["bwrap + AppArmor romper-run-bwrap (UID romper-run, no-new-privs)"]
    wt["/var/lib/romper/runs/ID/worktree (RW, untrusted worker checkout)"]
    roauth["Run-only provider identity or broker (opt-in, never desktop credentials)"]
    adapter["Worker CLI (codex, claude, ACP, standalone hermes, ...)"]
  end

  subgraph Gui["Opt-In Isolated GUI (no romper Xfce)"]
    xvfb["romper-run-display@<N>.service (bare Xvfb as romper-run, single socket + per-run Xauth)"]
    rec["Private Recorder (.mp4 straight into arts, never /var/lib/romper/recordings/)"]
  end

  subgraph Reused["Reused Host Subsystems (root-mediated)"]
    usage[("Usage Ledger (/var/lib/romper/usage/usage.sqlite3)")]
  end

  subgraph Blocked["Explicitly Blocked from Workers"]
    deny["/home/romper, /etc/romper/secrets, snapshots.git, agent_root, loopback, IMDS, tailscale0/CGNAT/ULA, sibling displays"]
  end

  cli --> mgr
  mcpc --> ts --> auth
  httpc --> ts
  fw -.protects.- auth
  auth --> audit --> mgr
  mgr <--> db
  mgr --> cache
  mgr --> snaps
  mgr --> arts
  mgr --> bwrap --> adapter
  adapter <--> wt
  mgr -.unprivileged walker.- wt
  roauth -.opt-in mount/broker.- adapter
  mgr -.GUI profile.- xvfb
  xvfb -.single X socket + Xauth RO.- bwrap
  rec --> arts
  mgr --> usage
  mgr --> wh
  bwrap -.denied.- deny
```

### Key design decisions

1. **Dedicated service, ports, and Serve ownership record**: Run `romper-runs.service` separately from `romper-mcp.service` so coding runs never share lifecycle locks, token stores, or crash domains with desktop control. Proposed defaults in `romper/config.py`: `ports.runs = 8786` (reserved, not listened on: the service's only door is the root-private Unix socket, and `table inet romper` `@ports` protects the number for the day one is) and `ports.runs_https = 8445` (Tailscale Serve HTTPS targeting `unix:/run/romper-runs/http.sock`, ownership record `/etc/romper/runs-serve.json` via `romper/mcp/serve.py:TailscaleServe`, managed via `[host] sudo romper run serve enable|disable|status`). Update `romper/display.py:DisplayManager.start`'s hardcoded `reserved` set alongside `Config.env()` (`ROMPER_RUNS_PORT`, `ROMPER_RUNS_HTTPS_PORT`) so extra display streams cannot collide with run ports.
2. **Hard directory-level token isolation and explicit authorization contract**: Store run tokens in `/etc/romper/secrets/runs-tokens/` (`root:root`, dir `0700`, files `0600`) rather than sharing `/etc/romper/secrets/mcp-tokens/`. Each token file stores JSON `{"sha256", "scopes", "repos"}` where `scopes` is a non-empty subset of `{"runs:read", "runs:create", "runs:steer", "runs:stop", "runs:publish"}` and `repos` is an explicit allowlist of configured repository slugs (never `*` by default). Structurally guarantees that `mcp`, `mcp:exec`, and `usage-sync` tokens cannot authenticate to `romper-runs`, and `romper token revoke --all` retains its documented MCP-only semantics.
   - **Per-action scope matrix** (identical across MCP tools and REST endpoints):

     | Action (CLI / MCP / REST) | Required scope(s) | Repo check |
     | --- | --- | --- |
     | `list` / `run_list` / `GET /v1/runs` | `runs:read` | Filters results strictly to caller's allowed `repos`; returns `403` if caller requests an unapproved `repo` filter. |
     | `show` / `run_get` / `GET /v1/runs/{id}` | `runs:read` | Run's `repo` must be in caller's allowed `repos` (else `403`). |
     | `events` / `run_events` / `GET /v1/runs/{id}/events` | `runs:read` | Run's `repo` must be in caller's allowed `repos`; open SSE re-checks token validity and repo allowlist on every event/keepalive tick and closes immediately upon revocation. |
     | `diff` / `run_diff` / `GET /v1/runs/{id}/diff` | `runs:read` | Run's `repo` must be in caller's allowed `repos`. |
     | `artifacts` / `run_artifacts` / `GET /v1/runs/{id}/artifacts` & `GET /v1/runs/{id}/artifacts/{artifact_id}` | `runs:read` | Run's `repo` must be in caller's allowed `repos`. |
     | `agents` / `agents_list` / `GET /v1/agents` | `runs:read` | Non-repo-specific run-readiness summary; exposes no credentials, host paths, or desktop sign-ins. |
     | `create` / `run_create` / `POST /v1/runs` | `runs:create` | Requested `repo` must be configured AND in caller's allowed `repos` (enforced before idempotent replay lookup). |
     | `resume` / `run_resume` / `POST /v1/runs/{id}/resume` | `runs:create` | Run's `repo` must be in caller's allowed `repos`. |
     | `message` (`delivery="queue"`) / `run_message` / `POST /v1/runs/{id}/messages` | `runs:steer` when run is active; **requires `runs:create`** when re-queueing a settled run | Run's `repo` must be in caller's allowed `repos` (enforced before idempotent replay lookup). |
     | `steer` / `run_steer` / `POST /v1/runs/{id}/messages` (`delivery="steer"`) | `runs:steer` | Run's `repo` must be in caller's allowed `repos`. |
     | `interrupt` / `run_interrupt` / `POST /v1/runs/{id}/interrupt` | `runs:steer` **or** `runs:stop` | Run's `repo` must be in caller's allowed `repos`. |
     | `stop` / `run_stop` / `POST /v1/runs/{id}/stop` | `runs:stop` | Run's `repo` must be in caller's allowed `repos`. |
     | *(Slice 4 publish routes)* | `runs:publish` | Accepted in token metadata only; authorizes no Slice 3 route. |

3. **Never place `romper-run` in the `romper` group**: Inspecting `romper/record.py`, `romper/usage/store.py`, `remote/install.d/20-desktop.sh`, `90-usage.sh`, `95-wall.sh`, and `catalog/codex.toml` shows that `root:romper` (`0640`/`0660`/`0750`) grants access to desktop recordings, the usage ledger, the notify socket, and Codex's bundled `bwrap`. Therefore `romper-run` MUST have its own primary group (`romper-run`) and zero membership in `romper` or `sudo`. Create `romper-run` via `account` in `remote/install.d/10-base.sh` and validate it in `remote/lib.sh:preflight` so `40-firewall.sh` has its UID before writing nftables rules.
4. **Dedicated `bwrap`, AppArmor profile (`romper-run-bwrap`), and verified adapter sandbox configuration**: Because `catalog/codex.toml`'s bundled `codex-resources/bwrap` is mode `0750` group `romper` and `remote/apparmor/romper-codex-bwrap` covers only that binary, install Debian's `bubblewrap` (`apt_install bubblewrap` in `96-runs.sh`, tracked in `/var/lib/romper/packages`) plus a dedicated owned AppArmor profile `remote/apparmor/romper-run-bwrap` (covered by `remote/lib.sh:unowned` and `remote/host-diff.sh`). Inside the outer `bwrap` sandbox (`--unshare-pid`, `--unshare-ipc`, `--unshare-uts`, `--unshare-net`, `--die-with-parent`, `--new-session`, `--clearenv`), workers rely on the outer `bwrap` boundary rather than group `romper` access. Verify Codex `0.163.0`'s supported outer-sandbox configuration against the pinned binary before marking Codex ready (never assume unverified flags work). Docker remains an optional, non-default backend only when already installed and explicitly selected in config.
5. **Trusted snapshot store isolated from worker-writable checkouts**:
   - Keep each configured repository path (`[runs.repos.<slug>]`) and each run's **trusted snapshot store** `/var/lib/romper/runs/<run-id>/snapshots.git` (`root:root`, `0700`) strictly outside the worker sandbox.
   - At run creation, resolve and pin the exact 40-hex `base_sha` from the configured repository path (per Decision 2 above), initialize `snapshots.git` with `refs/romper/base -> <base_sha>` (keeping base and all snapshot commits permanently reachable from GC), and then materialize the worker's disposable checkout `/var/lib/romper/runs/<run-id>/worktree` (`git clone --local --no-hardlinks --single-branch`, `origin` stripped, `core.hooksPath=/dev/null`, owned by `romper-run`) plus an ephemeral scratch `$HOME` under `/var/lib/romper/runs/<run-id>/home`.
   - Treat the worker checkout's `.git` directory as **untrusted convenience metadata only** (so agents can run local `git status`/`git diff`), never as authoritative snapshot storage. Do not execute Git as root inside worker-controlled checkouts.
   - To snapshot: first drain/freeze the worker (confirming `cgroup.events` `populated 0` on host, or exited process group in `--local-root`). An unprivileged helper walks only the worktree tree excluding `.git`, rejecting symlinks whose targets escape the worktree root, special files (FIFOs/sockets/devices), and unsafe paths, and streams validated tree entries to the daemon. The daemon constructs the immutable tree and commit (`revision_sha`, `tree_sha`) inside root-only `snapshots.git` using `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, `core.hooksPath=/dev/null`, parenting on `base_sha` or the previous verified `revision_sha`, and updates `refs/romper/snapshots/<seq>` and `refs/romper/latest`.
   - `show`, `diff` (`git --git-dir=<snapshots.git> diff <base_sha> <revision_sha>`), and Slice 4's publish binding read exclusively from `snapshots.git` (Slice 4 independently re-walks the drained worktree to verify its tree SHA still matches `revision_sha^{tree}`).
   - **Drain/snapshot failure semantics**: If worker drain cannot be confirmed or snapshot capture fails (unsafe symlink, special file, I/O error), fail closed: transition the run to `failed`, set `snapshot_status = "failed"` and `resumable = 0`, and preserve the last verified `revision_sha`/`tree_sha` (if a prior turn succeeded) under its original verified status without advancing `revision_sha`. `show` returns `state: "failed"`, `snapshot_status: "failed"`, `resumable: false`, and `last_verified_revision` (or `null`); default `diff` refuses unverified current state with a structured error (never masquerading a stale revision as current worktree state); `resume` refuses non-resumable runs.
6. **Dedicated provider identity, standalone runtimes, and separate run-readiness probes**:
   - The 3A fixture requires neither credentials nor egress. For real adapters, use an explicitly configured run-only identity or a broker that keeps provider credentials out of the worker; never stage credentials from `/home/romper`, mount a desktop profile, or log provider tokens. Remember a read-only file mount blocks writes, not exfiltration/copying; review egress and credential scope before enabling any direct credential file.
   - **Keep desktop catalog status and run readiness separate**: Do NOT wire `agents`/`agents_list`/`GET /v1/agents` to `romper/signin.py:cli_state`, which probes `desktop.USER` (`romper`) with `desktop.current_env()` D-Bus/XDG variables and `/home/romper` file ownership checks. Implement a dedicated `romper/runs/readiness.py` that probes each pinned launch path under the `romper-run` identity inside the `bwrap` sandbox (with only configured run-only auth and zero `/home/romper` or desktop D-Bus access), verifying binary reachability, run auth, and supported sandbox configuration before marking an adapter `ready`.
   - **Standalone Hermes runtime**: Because `catalog/hermes.toml` installs under `/home/romper/.hermes/hermes-agent`, which the sandbox excludes, 3E installs a root-owned, read-only Hermes runtime outside `/home/romper` (e.g., `/opt/romper/apps/hermes-run/<version>/`) from the same pinned commit so `romper-run` can execute Hermes without touching `/home/romper`.
   - Map catalog ID `claude-code` to run adapter key `claude` at the adapter boundary.
7. **Accurate, non-overlapping, retryable usage accounting**:
   - Because workers run with `$HOME=/var/lib/romper/runs/<run-id>/home`, `romper-usage.service` does not scan worker sessions.
   - `Ledger.ingest()` deduplicates only on `(machine, agent, event_id)` and rejects conflicting `model`/`timestamp` values on the same key. Therefore `romper-runs` MUST NOT ingest overlapping interim `usage.updated` events and terminal turn totals under distinct `event_id`s.
   - Define one canonical accounting source per adapter (`romper/runs/usage.py`): normalize either verified non-overlapping step deltas (reusing the cumulative-vs-delta discipline of `romper/usage/parsers/codex.py`) or one canonical finalized turn record with stable `(model, timestamp)` and deterministic `event_id = identity("run", run_id, turn_id, step_id)`. Keep streaming `usage.updated` events separate from committed ledger accounting rows.
   - Commit canonical accounting rows into a `usage_outbox` table in `runs.sqlite3` within the turn-accounting transaction and deliver them to `Ledger.ingest("host", batch)` with idempotent startup/background retries so transient locks or restarts never drop or double-count totals. Skip ledger ingestion for non-catalog generic ACP/CLI agent identifiers outside `romper/usage/model.py:AGENTS` while still exposing their usage in run events and `show`.
8. **Private GUI displays and private run artifact store**:
   - Coordinate display numbers (`:78..:199`) and generation tokens through `DisplayManager` (extending `DisplayManager.stop(display, *, expected_generation=...)` so teardown verifies generation under `state_lock`), but **never** connect `romper-run` workers to a `romper`-owned Xfce display (`romper-display@.service`), where X11 input could drive desktop apps running as `romper`.
   - Instead, launch GUI-profile run displays through `remote/units/romper-run-display@.service` running a bare `Xvfb` as `User=romper-run`, `Group=romper-run`, `-nolisten tcp`, with a per-run Xauthority cookie. Mount ONLY the single assigned `/tmp/.X11-unix/X<N>` socket and the single per-run Xauthority file (RO) into `bwrap` — never `/tmp/.X11-unix` as a whole or `/run/romper`.
   - Extend `romper/record.py:Recorder` (or provide a private target directory mode) so run video capture writes directly into root-only `/var/lib/romper/runs/<run-id>/artifacts/` (`root:root`, dir `0700`, files `0600`) from capture start. Run recordings NEVER land in `/var/lib/romper/recordings/`, are NEVER group-readable by `romper`, and are NEVER listed or served by `romper/web/routes_recordings.py` (`/romper/recordings`, `/romper/api/recordings`, `/romper/recordings/{id}.mp4`). Serve them exclusively through repo-scoped run artifact endpoints.
9. **Repository allowlist only**: Clients reference configured repo slugs (e.g., `[runs.repos.scratch]`) declared in `/etc/romper/romper.toml` (or `--config` in `--local-root` mode), never arbitrary filesystem paths or client-supplied remote URLs.
10. **Incremental host installer ordering (`96-runs.sh`)**: `remote/install.d/96-runs.sh` runs after `10-base.sh` (`romper-run` account), `20-desktop.sh` (display/recording base), `40-firewall.sh` (egress guards + loopback port), `60-apps.sh` (`git` + catalog CLIs), and `90-usage.sh` (`/var/lib/romper/usage/usage.sqlite3`). Minimum host prerequisites ship in 3B to satisfy 3B's Ubuntu host gate; Serve/port wiring lands in 3D; GUI unit + standalone Hermes runtime land in 3E; full-system acceptance and docs finish in 3F.

## Lifecycle, state machine, and core invariants

### Run and turn state machines

```mermaid
stateDiagram-v2
  [*] --> queued: create (slot busy or queued)
  queued --> starting: scheduler acquires slot
  queued --> stopped: stop before start
  starting --> running: base pinned + snapshots.git + worktree + scope + adapter ready
  starting --> stopping: stop during startup
  starting --> interrupted: crash/restart after worktree+base init + verified snapshot
  starting --> failed: boot/setup error or crash before worktree+base init
  running --> starting: turn ends + next queued turn popped
  starting --> running: next queued turn's worker started
  running --> completed: turn ends (queue empty) + verified snapshot
  running --> interrupted: interrupt or service restart + verified snapshot
  running --> stopping: stop requested
  running --> failed: worker crash, drain failure, or snapshot refusal
  stopping --> stopped: owned scope drained + verified snapshot
  stopping --> failed: drain failure or snapshot refusal
  completed --> queued: resume / follow-up turn
  interrupted --> queued: resume / follow-up turn
  stopped --> queued: resume / follow-up turn
  failed --> queued: resume (only if resumable=1 and snapshot verified)
```

- **Run states**: `queued`, `starting`, `running`, `stopping`, `completed`, `interrupted`, `stopped`, `failed`. Active states are `{queued, starting, running, stopping}`; settled states are `{completed, interrupted, stopped, failed}` (resumable only when `resumable = 1` and `snapshot_status == "verified"`).
- **Turn states**: `queued`, `running`, `interrupting`, `completed`, `interrupted`, `stopped`, `failed`.
  - `message` with `delivery = "queue"` appends a `queued` turn to an active run (requires `runs:steer`), or re-queues a resumable settled run via the same path as `resume` (requires `runs:create`).
  - `message` with `delivery = "steer"` (or `steer`) requires an active `running` turn on an adapter supporting live steering (e.g., `codex app-server`); it injects the user turn message into the active protocol session without terminating the worker, emitting `message.user` with `delivery: "steer"`. On adapters without live steering, `steer` returns HTTP `409 Conflict` (or explicit structured refusal) rather than silently downgrading to `queue`.
  - `interrupt` transitions the active turn `running -> interrupting`, sends the adapter's protocol interrupt (or `SIGINT` to the worker process group as fallback), waits for a bounded grace window, escalates to owned scope kill if unresponsive, snapshots into `snapshots.git`, and settles to `interrupted` (or `failed` if drain/snapshot fails).
  - `stop` transitions the run to `stopping`, cancels all `queued` turns (`stopped`), terminates the owned worker scope, confirms cgroup drain, snapshots into `snapshots.git`, and settles to `stopped`. It settles to `failed` instead if drain or snapshot fails, or if the driver had already detected a failure, which outranks `stop` ([Decision 23](../decisions.md)), settles the run `failed` with that failure's code, and makes `stop` exit 1 with it.
  - `resume`, and `message` with `delivery = "queue"` on a settled run, clear `worktree_ready`. Only the worktree check sets it, and no stop, settle, or recovery step restores it, so a resumed run starts its turn only after that check passes again.

### Core invariants

1. **Write-before-act audit**: Every mutating operation (`create`, `message`, `steer`, `interrupt`, `stop`, `resume`) appends a JSONL record (`time`, `actor`/`token`, `action`, `run_id`, `repo`, redacted digests of prompts/messages/webhook secrets) to `/var/log/romper/runs-audit.jsonl` (mode `0600`, `O_NOFOLLOW`, `fcntl.flock`, `os.fsync`, 10 MiB rotation to `.1`) BEFORE mutating SQLite or spawning/signaling any worker. If the audit write fails (unwritable path, wrong permissions, symlink), the mutation is refused and zero SQLite rows, worktrees, or worker processes are created. Raw prompt text is replaced by `{"length", "sha256"}`.
2. **Single active turn per run**: Enforced at the SQLite layer via a partial unique index `CREATE UNIQUE INDEX turns_one_active ON turns(run_id) WHERE state IN ('running', 'interrupting')` inside `BEGIN IMMEDIATE` transactions.
3. **Ownership-verified run resources**: Each `run_id` gets a unique hex ID, unique `/var/lib/romper/runs/<run-id>/snapshots.git`, unique `/var/lib/romper/runs/<run-id>/worktree`, unique ephemeral worker `$HOME`, and (when GUI profile is requested) a unique `:N` display (`N >= 78`, never `:77`) with persisted `display_generation` and `recording_id`. Persist exact `scope_unit` (plus unit ownership metadata/invocation ID once started), `(display, display_generation)`, and `recording_id` in SQLite BEFORE launch. Cleanup and recovery stop ONLY resources matching persisted ownership records (`DisplayManager.stop(display, expected_generation=...)`, exact recorded scope unit with verified `BindsTo=romper-runs.service` / invocation identity) and **never** glob or stop unrecorded `romper-run-*.scope` units or unrelated displays.
4. **Trusted immutable snapshot before settle (fail-closed)**: On every turn completion, interrupt, stop, or post-boot crash (whenever `worktree_ready = 1`), drain/freeze the worker, walk the worktree with an unprivileged boundary-checked helper (excluding `.git`, rejecting escaping symlinks and special files), and write the immutable commit (`revision_sha`, `tree_sha`) into root-only `snapshots.git`. If drain or snapshot fails, fail closed to `state = "failed"`, `snapshot_status = "failed"`, `resumable = 0`, preserving any prior verified revision under its original status and refusing default `diff` and `resume`. The helper is a standalone script that takes the checkout as `--root PATH` and its limits in argv, and streams one header and that file's exact bytes per file. The reader on the trusted side checks every frame against its own copy of the limits and accepts the walk only on a complete end frame whose file count matches and a zero exit, so a walker that stops, dies or lies fails the snapshot closed.
5. **Unified graceful shutdown and crash reconciliation**:
   - On host mode, every worker runs inside an ownership-recorded transient systemd scope `romper-run-<run-id>-<turn-seq>.scope` with `KillMode=control-group`, `KillSignal=SIGKILL`, `TimeoutStopSec=5`, and `BindsTo=romper-runs.service` (reusing the exact-unit pattern in `romper/mcp/tools.py:_stop_exec_scope`). In `--local-root` mode, one `romper run daemon` owns every run under the root for as long as it holds `state/daemon.lock`, and each worker runs in a dedicated process group (`start_new_session=True`) that the daemon's own run thread drains and reaps (never signaling a reused PID from SQLite). A process group is not a sandbox: a local root that names one in its own `[runs.sandbox]` table runs every worker inside the same `bwrap` boundary a host run uses, which is how CI proves the no-network and no-host-path rules below against a real binary, and the daemon refuses to serve a root whose sandbox binary cannot mount a run's directories from a descriptor or unshare the network. `create` refuses `daemon_unavailable`, and stores nothing, when it finds that lock free inside the write that reserves its run. A `create` that reserves while a daemon still holds the lock stores a `queued` row. If that daemon is stopping, the row stays `queued` for the next daemon, like any run a shutdown leaves queued. With `--wait`, a daemon that releases the lock before the run settles ends the wait with `daemon_unavailable`. A daemon that starts over a crashed one proves each run's worker is gone by waiting a bounded grace for `state/runs/<run-id>/worker.lock` to be free, a lock the worker holds through an inherited descriptor; it never signals a PID read from SQLite.
   - Graceful `SIGTERM` shutdown and post-crash (`SIGKILL`/restart) startup reconciliation apply the **same deterministic state rules** BEFORE accepting requests:
     - Stop only SQLite-recorded active scopes, verify `cgroup.events` reports `populated 0`, finalize owned recordings, and stop owned `:N` displays only if `display_generation` still matches.
     - If `state == "stopping"`: snapshot dirty worktree into `snapshots.git` and transition `stopping -> stopped` (or `failed`, `resumable = 0`, `snapshot_status = "failed"` if drain/snapshot fails).
     - If `state == "stopping"` and `worktree_ready == 0` (stopped before durable base/worktree setup): transition `stopping -> stopped` (`resumable = 0`) with no snapshot, as a stop of a queued run does.
     - If `state == "starting"` and `worktree_ready == 0` (crashed before durable base/worktree setup): transition `starting -> failed` (`resumable = 0`).
     - If `state == "running"` (or `state == "starting"` with `worktree_ready == 1`): snapshot dirty worktree into `snapshots.git` and transition to `interrupted` (`resumable = 1`) on verified snapshot, or `failed` (`resumable = 0`, `snapshot_status = "failed"`) on drain/snapshot failure.
     - Emit `run.finished`, flush pending usage outbox retries, and only then accept new requests and resume scheduling `queued` runs.
     - Write each settlement's audit record (actor `daemon`) before the row changes. An audit write that fails stops the service before it reports ready and changes no row.
     - Read commands recover a WAL index a killed writer left behind by opening the database read-write once, closing it without a checkpoint, then reading.
     - A `SIGTERM` shutdown reports `STOPPING=1`, claims no further run, and lets each live worker go: in `--local-root` mode the daemon signals the worker's process group (SIGTERM, a grace, then SIGKILL and a reap), and on a host it closes that chain and then drains the run's recorded scope by name (`systemctl kill` SIGTERM, a grace, then SIGKILL) until the scope's `cgroup.events` reports `populated 0`. It settles what it owned by the rules above, releases `state/daemon.lock` and exits 0. The stop has a 60 s budget, measured from the signal, and a hard deadline 20 s after the budget, both inside the unit's `TimeoutStopSec=90s`. The signal's handler starts the budget, sets the stop flag under the commit lock, then reports `STOPPING=1`. A timer on the budget ends the stop wherever it has reached, because every wait inside one settle (the worker's files, the walker, a git call) starts its own bound again and no sum of those bounds holds the budget. A stop that arrives during the startup recovery pass also ends that pass, and no settle starts unless the drain grace plus one git timeout is still left in the budget, so neither waits on runs this daemon will never serve. A run the shutdown cannot settle in budget stays active and the next start settles it by the same rules. A run queued but never claimed is settled by neither: it stays `queued`, and the next daemon claims and schedules it.
     - A budget that runs out inside a settle's write lets that write finish, up to a hard deadline of the budget plus 20 s. At that deadline the daemon exits 1 at once, as a crash does: the next start settles by the rules above, and the audit log may hold that settle's record as an attempt, as invariant 1 allows for any crash.
     - The stop takes effect when the daemon takes the lock its run threads commit a finished turn under, to set its stop flag, and it reports `STOPPING=1` only after that. The budget and the hard deadline already run while it waits for that lock. A turn that committed before that point stays `completed`, as a crash right after that commit would leave it. Every run still `running` at that point settles by the rules above.
     - The stop gives `state/daemon.lock` back only once no thread of the daemon can write to a run. A thread that outlasts the join keeps the lock taken, and the kernel frees it when the process ends, so a second daemon is refused `daemon_running` until then and never recovers a row a thread of this one can still commit. A `create` that finds the lock held inside its reserving write stores a `queued` row, even if the daemon stops before that write commits. The stopping daemon claims nothing, so the row stays `queued` and the next daemon claims and runs it.
     - A run claimed as the stop arrives goes back to `queued`, guarded on `worktree_ready = 0`. No worker started and nothing durable was built, so the stop reverses the claim instead of failing work that never ran, records no settlement for it, and the next daemon runs the row.
     - While it serves, the daemon settles every run whose own thread ended without settling it. The settle applies the same table with reason `run_thread_gone`, so a run a failed settle left active is decided then, not when the daemon stops.
     - A settle that fails after publishing the snapshot refs clears them unless the committed row names that revision, so no caller ever reads a snapshot no row claims. The run stays active for the next start, whose settle deletes refs no row claims before it captures again. If Git refuses that deletion, the run settles `failed` (`resumable = 0`, `snapshot_status = "failed"`) with reason `snapshot_refs_stale`, and the refs stay on disk: a ref Git will not delete is a lasting fault, and a row left active would retry it on every start. No reader uses those refs: the row names no revision, `show` reports none, and `diff` refuses the run `snapshot_unverified`.
6. **Idempotency with authorization**:
   - `POST /v1/runs` (and CLI/MCP `create` with `--idempotency-key` / `idempotency_key`) persists `(actor, repo, key, request_sha256, run_id)` in `idempotency_keys` within the same `BEGIN IMMEDIATE` transaction that inserts the run row.
   - Every replay verifies current token validity, required scope, and repo allowlist BEFORE consulting `idempotency_keys`.
   - Replaying the same `(actor, repo, key)` with identical normalized payload returns the existing `run_id` and state without creating a second worktree or worker; different payload digest fails with HTTP `409 Conflict` (or non-zero CLI error).
   - `POST /v1/runs/{id}/messages` supports the same optional `Idempotency-Key` scoped to `(actor, run_id, key)` after auth/repo validation.
7. **Strictly ordered event replay and wakeup-driven SSE drain**:
   - Every normalized event is inserted into SQLite `events(run_id, seq, turn_id, type, created_at, payload_json)` with `PRIMARY KEY(run_id, seq)` where `seq` is strictly monotonic (`1, 2, 3, ...`) per `run_id`, assigned under `BEGIN IMMEDIATE`.
   - REST/MCP cursor pagination (`after_seq`, `limit`) queries `WHERE run_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?` and returns `next_cursor` and `has_more`.
   - Resumable SSE (`GET /v1/runs/{id}/events` with `Last-Event-ID: <seq>`) registers a lightweight per-connection **wakeup signal** FIRST, then runs a loop that drains ordered batches directly from SQLite (`WHERE run_id = ? AND seq > last_seen ORDER BY seq ASC LIMIT ?`), advancing `last_seen` strictly in SQLite commit order and waiting on the wakeup signal (or bounded keepalive/auth-recheck timer) between drains. Because SSE never emits directly from an unordered post-commit broadcast queue, concurrent producers can never reorder or hide committed events. If a slow client exceeds bounded write/backpressure limits or its token/repo authorization is revoked on recheck, the server closes the SSE stream cleanly so authorized clients reconnect with `Last-Event-ID`.
8. **Least privilege, IPv4+IPv6+tailnet egress, and webhook destination policy**:
   - Workers run as `romper-run:romper-run` with `setpriv --no-new-privs`, `env -i` (strict allowlist), and `bwrap` mounting only `/usr`, `/lib*`, `/bin`, `/opt/romper/apps` (RO), `/etc/ssl/certs` (RO), `/var/lib/romper/runs/<id>/worktree` (RW), ephemeral scratch `/var/lib/romper/runs/<id>/home` + `/tmp` (RW, `tmpfs` or private dir), any explicitly approved run-only credential mount, and (for GUI profile only) the single assigned `/tmp/.X11-unix/X<N>` socket + single per-run Xauthority file (RO).
   - `/home/romper`, `/etc/romper/`, every configured repository path, `/var/lib/romper/runs/<id>/snapshots.git`, `/var/lib/romper/runs/<id>/artifacts/`, `/var/lib/romper/runs/runs.sqlite3`, `/var/log/romper/`, `/run/romper/`, `/run/romper-mcp/`, and `/run/romper-runs/` are unmounted and inaccessible.
   - `bwrap --unshare-net` gives each worker a private network namespace with only its own loopback ([Decision 18](../decisions.md)). The worker cannot reach the host's abstract Unix sockets, addresses, or ports. In 3B the worker has no network. Before any real adapter runs, 3C adds an egress path and DNS from a generated `resolv.conf`, never the host's file.
   - As a second layer, the `table inet romper` output chain blocks UID `romper-run` from:
     - (a) all loopback addresses (`127.0.0.0/8`, `::1/128`, IPv4-mapped loopback) — covering all romper loopback ports and any other local services;
     - (b) all cloud metadata and link-local destinations (`169.254.0.0/16` including `169.254.169.254`, `fe80::/10`, `fd00:ec2::254/128`);
     - (c) all tailnet destinations: `oifname "tailscale0"` (blocking IPv4, IPv6, and any subnet-routed tailnet destinations) PLUS explicit destination drops for Tailscale IPv4 CGNAT (`100.64.0.0/10`) and Tailscale IPv6 ULA (`fd7a:115c:a1e0::/48`).
   - Daemon outgoing webhooks have their own destination policy (separate from worker egress): require `https://` URLs matching an operator-configured host allowlist, disable HTTP redirects, enforce strict connect/read timeouts and exponential backoff with capped retries, sign payloads (`X-Romper-Timestamp`, `X-Romper-Delivery`, `X-Romper-Signature-256: sha256=<hmac>`) with a root-owned key in `/etc/romper/secrets/`, and verify resolved IPv4/IPv6 addresses at DNS-pinned socket connect time — allowing ONLY globally routable addresses (`is_global`, rejecting loopback, link-local, RFC1918, IPv6 ULA `fc00::/7`, CGNAT `100.64.0.0/10`, non-global IPv4-mapped IPv6, IMDS, multicast, and reserved ranges) unless an explicit operator-configured destination exception authorizes a specific target (never overridable by clients or workers).

## Phased delivery sequence

**Review and merge in small PRs.** The rows below are milestone boundaries, not a
requirement to ship everything in one PR. Within 3A, keep the first PR to the
smallest audited, fixture-backed `create → show` completion path and its trusted
snapshot. Add local replay and the live `stop` path in follow-up PRs when
they can be isolated without exposing an unsafe partial entry point. Within 3D,
land repo-scoped REST and SSE first; land MCP parity and outgoing webhooks as
separate follow-ups. No milestone is complete until all its listed gates pass.

Each sub-slice is a milestone with independently reviewable PRs. Prerequisites ship before the gate they support, and each PR has a proof gate matching what it actually changes.

| Sub-slice | Status | Scope | Primary verification tier |
| --- | --- | --- | --- |
| **3A. Narrow local core** | Shipped (#37, #38, #39, #42) | Explicit `--local-root` mode only; one approved scratch repo; trusted Codex JSON-RPC stdio fixture only; local CLI `[host] romper run create\|list\|show\|stop`; SQLite WAL store; trusted run-local `snapshots.git` store + isolated worker clone (`revision_sha`, `tree_sha`, untracked files, fail-closed snapshot refusal); write-before-act `0600` audit log (including unwritable-audit refusal); `--idempotency-key`. **Zero HTTP/MCP/Tailscale/systemd/real-vendor/credential surface.** | **Tier 1 only** (deterministic fixture E2E in CI; asserts this fixture run leaves source checkout unchanged — NOT enforced OS write denial) |
| **3B. Sandboxing, minimal host installer/service, scopes, crash recovery & diff/events CLI** | Shipped (#47, #54, #55, #57, #58, #59, #60, #63, #66, #70) | Minimum owned host prerequisites (`10-base.sh` `romper-run` account, `lib.sh` preflight + `UNITS`, `40-firewall.sh` IPv4/IPv6/`tailscale0` `romper-run` egress guards as a second layer, `96-runs.sh` installing `bubblewrap` + `remote/apparmor/romper-run-bwrap` + private run dirs + `romper-runs.service`, `install.sh` restart hook, `uninstall.sh` cleanup, `run daemon`); `bwrap` worker launcher with a private network namespace (`--unshare-net`, [Decision 18](../decisions.md)); ownership-persisted transient `systemd-run --scope` launch & exact-unit `cgroup.events` drain (preserving unrelated scopes); unified crash/restart recovery (`starting`/`running`/`stopping`, interrupted startup, snapshot refusal); CLI `events` (cursor pagination) and `diff` (from trusted `snapshots.git`). | **Tier 1** (fixture + real `bwrap` E2E where userns permitted, including a no-network worker check, interrupted startup & snapshot refusal) + **Tier 2B** (Ubuntu host isolation, enforced source/secret/IMDS/tailnet/abstract-socket/host-port denials, mid-run `systemctl restart romper-runs.service` recovery, zero-orphan owned-scope check, unrelated-scope preservation, `host-diff.sh`) |
| **3C. Live steering, queued turns, interrupt, resume, usage accounting & first real adapter check** | Shipped (#86) | Multi-turn state machine: `message` (`queue` / `steer`), `steer`, `interrupt`, `resume`, bounded fail-closed `approval.requested` denial ([Decision 16](../decisions.md)); worker egress path and DNS from a generated `resolv.conf`, never the host's file, before any real adapter runs ([Decision 18](../decisions.md)); Codex `app-server` mid-turn steer + interrupt (the `codex exec --json` / `codex exec resume` fallback, the `SIGINT` interrupt, and the `steer_unsupported` refusal are built in 3C only if the first opt-in real `app-server` run shows it cannot work in the sandbox ([Decision 24](../decisions.md)); otherwise they arrive with the first 3E adapter that lacks live steering or a protocol interrupt); dedicated run-identity readiness probe & Codex `0.163.0` outer-`bwrap` verification; canonical non-overlapping retryable usage outbox into `Ledger.ingest("host", ...)`. | **Tier 1** (deterministic multi-turn steer/interrupt/resume/approval-denial/usage-accuracy-on-replay fixture E2E) + **Tier 2A/2B** (first opt-in real `codex 0.163.0` smoke inside verified 3B sandbox with run-only credentials) |
| **3D. Tailnet REST, wakeup-driven SSE, MCP tools, auth, Serve & webhooks** | Shipped (#103) | Repo-scoped token store (`/etc/romper/secrets/runs-tokens/`, `run token add\|list\|revoke`), `RunsBearerGate` (full scope matrix, cross-repo denials, replay auth checks, open-SSE revocation); `config.py` (`ports.runs = 8786`, `ports.runs_https = 8445`), `display.py` reserved port update, `40-firewall.sh` `@ports` rule for the reserved number; the service binds no loopback port at all, only `/run/romper-runs/http.sock`, `0600 root:root` (O1); exact shipped routes (`POST /v1/runs`, `GET /v1/runs`, `GET /v1/runs/{id}`, `POST /v1/runs/{id}/messages`, `POST /v1/runs/{id}/interrupt`, `POST /v1/runs/{id}/stop`, `POST /v1/runs/{id}/resume`, `GET /v1/runs/{id}/events` wakeup-driven SQLite drain, `GET /v1/runs/{id}/diff`) and exact shipped MCP tools (`run_create`, `run_list`, `run_get`, `run_message`, `run_steer`, `run_interrupt`, `run_stop`, `run_resume`, `run_events`, `run_diff`); `TailscaleServe` publishing via `run serve enable\|disable\|status` (`/etc/romper/runs-serve.json`, `unix:/run/romper-runs/http.sock`), `96-runs.sh` Serve hook, `uninstall.sh` Serve removal, parameterized `compare_serve(..., target=...)`; HMAC-SHA256 webhooks with DNS-pinned destination policy & retry backoff. | **Tier 1** (ASGI HTTP over the private Unix socket + concurrent-write SSE catch-up/backpressure/revocation + MCP + cross-repo/scope auth + signed webhook retry E2E) + **Tier 2B** (real Ubuntu Tailscale Serve publication/removal gate via parameterized `compare_serve` + `without_serve_sockets` + `host-diff.sh` + tailnet 401/403 readback) |
| **3E. Concurrency, all 7 CLIs + generic ACP/CLI, discovery & private GUI artifacts** | Shipped (#106) | Global and per-agent concurrency scheduler (persistent FIFO queue); adapters for `claude`, `grok`, `agy`, `cursor-agent`, `opencode`, `hermes` (with standalone root-owned Hermes runtime outside `/home/romper`), generic ACP, and generic NDJSON CLI; run-identity readiness discovery wired to CLI `agents`, MCP `agents_list`, and REST `GET /v1/agents`; GUI profile (`DisplayManager.stop(..., expected_generation=...)`, `romper-run-display@.service` bare `Xvfb` as `romper-run`, private `Recorder` output into `/var/lib/romper/runs/<id>/artifacts/`), CLI `artifacts`, MCP `run_artifacts`, REST `GET /v1/runs/{id}/artifacts` & `GET /v1/runs/{id}/artifacts/{artifact_id}`. | **Tier 1** (per-adapter protocol fixtures, concurrent scheduler E2E, run-readiness E2E, private artifact auth + `/romper/recordings*` denial E2E) + **Tier 2A/2B** (opt-in real pinned CLI protocol checks inside 3B sandbox + Ubuntu GUI display/sibling-isolation/artifact smoke) |
| **3F. Full-system Level 3 acceptance, uninstall/reinstall check & docs** | Shipped (#115) | `tests/runs_smoke.py`, `.agents/skills/verify-romper/features/runs.md`, updates to `ARCHITECTURE.md`, `docs/host.md`, `docs/threat-model.md`, `.agents/skills/verify-romper/references/planned-slices.md`, and complete Level 3 host acceptance proof (including uninstall/reinstall ownership audit) on `HOST`. | **Tier 1** (`make check`) + **Tier 2B** (complete Level 3 Ubuntu host acceptance matrix via `HOST`) |

## Verification strategy and strict Red/Green E2E workflow

`[runs.agents.codex] worker = "codex"` selects the pinned Codex app-server.
The bundled fixture remains the default. `[host] sudo romper run agents --json`
reports readiness for the configured worker. Each Codex turn runs in a fresh
sandbox process. The process resumes the stored thread when the run has one.
The daemon records command start, bounded command output and command finish
events. A settled Codex turn's event includes frame, byte, item and event counts.

Set `worker` to `claude`, `grok`, `agy`, `cursor-agent`, `opencode` or
`hermes` in the matching agent's table to use its catalog row. Real turns on a
host have checked `claude`, `grok`, `hermes` and `opencode`. The invocations and
frame formats of `agy` and `cursor-agent` still await a Level 3 check.
`agy` and `cursor-agent` have no declared credential file channel.

For a configured file channel, `[host] sudo romper run credential set AGENT`
takes the run account's JSON object at a prompt, on one line or several. For
Hermes, the object holds three JSON objects under the keys `auth.json`,
`nous_auth.json` and `shared/nous_auth.json`. The worker gets one read-only
memory-backed file for each declared path.

For a generic ACP agent, set `worker = "acp"` and give `command` and
`binary_sha256`. The ACP process receives the prompt over stdin. If it needs
an account file, set `credential_path` to a path below `/home/run`. The same
file setting works for generic CLI workers.

A `[runs.agents.<key>]` table with `command` and `binary_sha256` selects the
generic `cli` worker. `command` is an array whose first value is an absolute
path. On a host, root must own the executable and only root may write it.
Use `{prompt_file}` once to pass the sandbox path of the read-only prompt
file. An optional `{session}` expands to the stored session ID, or to an empty
string on the first turn. The worker emits one JSON object per line. It can
start with `{"type":"session","id":"session-id"}` to supply a resume ID, emit
assistant text with `{"type":"message","text":"..."}`, and finish with
`{"type":"done","outcome":"completed"}` and a zero exit status.

### Mandatory Red/Green E2E loop for every sub-slice

Every sub-slice and behavioral increment MUST follow this strict Red/Green sequence with **E2E tests at the real public entry point as the sole test mechanism** (no post-hoc unit tests written after implementation):

1. **Probe the public boundary before each increment**: On the clean starting commit for the increment, invoke the real public entry point (`[mac] uv run --locked romper ...`, REST/SSE HTTP request, or MCP tool call) for that specific behavior and capture the missing/failing output.
2. **Write the smallest focused E2E test FIRST**: Add one focused E2E test in `tests/test_runs_*_e2e.py` exercising the real CLI subprocess, real SQLite file, real git repos, real protocol worker subprocess, or real HTTP/SSE/MCP app before modifying any production code. Split tests whenever an early failure would mask another independent contract.
3. **Prove Red reproducibly**: Record a **test-only Red commit SHA** (preferred) or the **base commit SHA plus the exact test patch**, execute the new E2E test against unmodified production code, and confirm it fails on the **intended assertion** (recording exact command, non-zero exit code, failure output, and root cause).
4. **Implement the smallest fix (Go Green)**: Write only the minimal production code required to satisfy the E2E assertions. Do not expand scope or add extra unit tests after code.
5. **Prove Green + `make check` per increment**: Rerun the **identical** E2E command AND run `make check` (`shell`, `lint`, `test`, `secrets`). Retain both Red and Green transcripts and record the Green commit SHA before starting the next increment.

### Execution tiers: evidence vs. guarantees and unverified live behavior

| Tier | Where it runs | What it drives | What it proves (and cannot guarantee) |
| --- | --- | --- | --- |
| **Tier 1: Deterministic Protocol Fixture E2E** (default in `make check` & CI) | Local dev Mac and GitHub-hosted `ubuntu-24.04` (`.github/workflows/check.yml`), **zero vendor login or internet** | Real `romper` CLI subprocess, real git repos/trusted snapshot store/worktrees, real SQLite WAL DB, real `0600` audit JSONL, real HTTP/SSE/MCP server, and real child subprocess fixtures speaking the wire protocols (`codex app-server` JSON-RPC stdio, ACP stdio, NDJSON streams). | Provides deterministic regression evidence for Romper's CLI/REST/SSE/MCP contracts, state transitions, concurrency queueing, idempotency, ordered SQLite SSE drain, HMAC webhook signing/SSRF checks, trusted snapshots, usage deduplication, and crash recovery. **Cannot prove** live vendor CLI flags/wire compatibility, Ubuntu 24.04 AppArmor+`bwrap` confinement, `systemd-run --scope` cgroup drain, `inet romper` IPv4/IPv6/`tailscale0` nftables, live Tailscale Serve updates, bare-Xvfb recording, or `host-diff.sh`. |
| **Tier 2A: Opt-in Real Adapter Smoke** (explicit operator opt-in, starting only in 3C after 3B sandbox verification) | Operator's Ubuntu host (or explicitly configured isolated test environment) with verified isolation and run-only credentials; **never enabled by default in `make check`** | Drives each pinned catalog binary (`codex 0.163.0` in 3C, remaining CLIs + standalone `hermes 0.22.2` in 3E) against an approved scratch repo when explicitly enabled (e.g., proposed `ROMPER_RUNS_REAL_ADAPTER=codex`). | Tests real wire-protocol and outer-sandbox compatibility for each pinned CLI. If a real CLI emits a different frame or requires a different flag than the Tier 1 fixture, update the fixture + E2E test first (Red), then fix the adapter (Green). |
| **Tier 2B: Isolated Ubuntu 24.04 Host Proof (Level 3)** | Operator's isolated Ubuntu 24.04 x86_64 host accessed through the operator's authorized SSH alias (`HOST` in tracked docs), wrapped in [host-session.md](../../.agents/skills/verify-romper/references/host-session.md) | Deploys checkout via `[mac] ./setup HOST`, runs phase-matched host checks (3B sandbox/restart, 3D Serve/auth, 3E real CLIs/GUI artifacts) and final proposed `[mac] uv run --locked python tests/runs_smoke.py HOST --out "$proof/runs"`, finishing with `remote/host-diff.sh compare` + parameterized `compare_serve` + `without_serve_sockets`. | Provides live Ubuntu host evidence for real `romper-runs.service`, `romper-run` + `bwrap` + `romper-run-bwrap` confinement, enforced denials of the configured source repository/`/home/romper`/`/etc/romper/secrets`/loopback/IMDS/tailnet/abstract Unix sockets/host ports, Tailscale Serve ETag ownership, dual MCP + REST/SSE drivers, per-adapter verdicts, GUI & private artifact isolation, crash recovery + zero-orphan owned-scope drain, and 401/403/cross-repo refusals. Missing host, credentials, or sign-in is reported **BLOCKED** — never substituted with a fixture. |

Run the opt-in single-adapter host smoke with
`[host] sudo env ROMPER_RUNS_REAL_ADAPTER=AGENT python3 tests/runs_real_adapter_smoke.py --repo REPO`.
For a configured generic agent, set the environment value to `acp` or `cli`
and pass its name with `--agent`.

The Sub-slice 3E host readback is
`[host] sudo python3 tests/runs_host_proof.py --local --slice3e --out DIR`.
`DIR` must not exist yet or must be empty: the proof refuses any other before
it asks the host anything, and it creates each evidence file new and never
through a link. It reads back what setup made, readiness on each surface, the scheduler under a
burst of runs, one run's private screen and the file its turn left, and a
daemon restart with live runs. It drives the bundled fixture, so it needs no
vendor install, and it takes the real-adapter steps only for the agent
`ROMPER_RUNS_REAL_ADAPTER` names. The host it runs on needs
`[runs] max_concurrent = 2`, `[runs.gui] enabled = true` and the default limit
of one run for each agent on the bundled fixture; a claim that host
cannot answer prints `BLOCKED`, and a run with one blocked check and no failure
exits 2 and calls the verdict inconclusive. The burst's limit claim is counted
from the store's own times once every run of the burst has settled. A claim
holds its slot from the turn's `claimed_at` to the last `finished_at` of the
turns it ran, and a resumed run counts once for each claim. The claim is
`BLOCKED` when a hold inside its window is one the store does not bound: a run
that settled `failed` after its launch may have kept its slot past
`finished_at` and given it back at a time the store does not keep, and a turn
an older version launched has no `claimed_at`. It is `BLOCKED` as well when the
host's clock was set during the burst, because the times of different runs are
in order only on a clock nobody set. Step 9 restarts the run service,
which settles every active run on the host whoever created it, so it runs only
with `--allow-service-restart`. That flag is the operator's word that no other
client creates runs on this host while the proof runs: a read of the store
cannot close the window between the read and the restart, and the run service
has no maintenance state that would refuse a create for a proof's length,
which issue #105 holds. Without the flag step 9 creates nothing and reports
its claims `BLOCKED`, and with it the store is read once more immediately
before the restart and a run of somebody else's still blocks the step. The
blocked line and the proved line both say what the flag covers. The same flag
gates the 3B gate's restart and SIGKILL steps. It stops every run it created
and removes that run's directory before it ends, however the steps went, and
the rows of those runs stay in the database. A run it could not stop keeps its
directory, and so does a run whose row still holds its worker; the step names
each one it kept. The host outside romper's runs is compared after that
cleanup, however the cleanup ended, because the cleanup is part of what the
mode does to the host. For
the recordings denial it reads a recording the desktop already made, because a
page that lists nothing of a run proves nothing unless it is listing
something. It asks `romper record` for nothing: starting a recording prunes
the oldest recordings to free its own budget, and listing them as root
rewrites the metadata of one whose unit has gone. A host that holds no
complete recording blocks that claim, and a host whose recorder left failures
and no complete recording fails it.

> **Unverified live behavior until Tier 2A/2B execution:** Vendor CLI flags and protocol frames (`codex 0.163.0` outer-`bwrap` configuration and `app-server` steering, `claude-code 2.1.304`, `grok 1.0.62`, `agy 1.5.0`, `cursor-agent 2026.10.22-27dcf5f`, `opencode 1.19.3`, `hermes 0.22.2` standalone runtime), Ubuntu 24.04 `bubblewrap` + `romper-run-bwrap` AppArmor userns confinement, `romper-run-display@.service` bare-Xvfb recording, `nftables` `oifname "tailscale0"` + IPv6 egress blocking, and live Tailscale Serve socket publishing are unverified at planning time. Do not treat static design or Tier 1 fixtures as proof of these live boundaries.

### Sanitized PR proof and artifact rules

Follow [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and `AGENTS.md` (`proof-home: pr-comment`):

- Store raw transcripts, test patches, SQLite readbacks, and `host-diff.sh` snapshots only in a private, gitignored `.proof/<run>/` directory (`umask 077`, mode `0700`). Never commit proof artifacts.
- Post one sanitized verification comment on the PR containing:
  - **Commit IDs**: base SHA, each increment's test-only Red SHA (or base SHA + exact test patch reference) and Green SHA, and final PR head SHA.
  - **Red/Green log per increment**: baseline public-boundary probe, exact E2E command, exit code, observed intended failure (Red), observed pass (Green), root cause, and per-increment `make check` exit code `0`.
  - **Level 1 (`make check`)**: exact command, exit code `0`, and complete sanitized summary at final PR head (verifying zero unintended skips).
  - **Level 3 (`HOST`, for 3B, 3D, 3E, 3F)**: deployed revision + file-hash readback, exact sanitized commands and exit codes, independent SSH readbacks (trusted `snapshots.git` SHAs, audit permissions/redaction, zero orphan owned scopes + unrelated scope preserved, sandbox/GUI/recording refusal checks, raw Serve comparator failure + parameterized `compare_serve` + filtered `host-diff.sh` verdict), cleanup confirmation, and `PASS` / `FAIL` / `BLOCKED` / `INCONCLUSIVE` verdict per feature and per adapter.
- **Strict redaction**: Replace all private connection details with `HOST`, `HOSTNAME`, `TAILNET_HOST`, `TOPIC`, `example.com`, and `you@example.com`. Never include bearer tokens, HMAC keys, OAuth files, raw `romper.toml`, raw `/etc/romper/secrets/*`, personal emails, or real IP addresses/hostnames.

## 3A checklist: local core, in reviewable PRs (unshipped)

Sub-slice 3A proves the core run engine locally in explicit `--local-root` mode with **one approved scratch repository, one trusted Codex JSON-RPC stdio fixture, local `create|list|show|stop` CLI flow, SQLite WAL persistence, trusted run-local `snapshots.git` store + isolated worker clone, write-before-act audit (including unwritable-audit refusal), fail-closed snapshot refusal, and `--idempotency-key`** — with **zero** HTTP, MCP, Tailscale, systemd, webhook, credential, real-vendor, or multi-adapter code.

**Hard stop for 3A:** Require explicit `--local-root` mode and the trusted fixture on one approved scratch repository. The tests must demonstrate fail-closed repo/audit/snapshot refusals, non-blocking `create` returning while its supervisor stays alive, a separate CLI stopping the worker and its spawned child cleanly, and **that this fixture run leaves the source checkout unchanged**. Defer OS-enforced source-write denial, credential staging, real vendor CLIs, network surfaces, and host deployment until their separate verification gates (3B–3F). Do not report POSIX process-group cleanup or clean fixture readbacks as production sandbox containment.

### Proposed file inventory for 3A (all unshipped)

| Path (proposed) | Responsibility |
| --- | --- |
| `romper/commands/run.py` | Registers `[host] romper run create\|list\|show\|stop` with `--config`, `--local-root`, and `--json`; auto-discovered by `romper/cli.py`. |
| `romper/runs/__init__.py` | Package exports and `RunError` exception hierarchy. |
| `romper/runs/store.py` | SQLite WAL schema (`runs`, `turns`, `events`, `idempotency_keys`), `BEGIN IMMEDIATE` transitions, monotonic `seq`, `worktree_ready`, `snapshot_status`, `resumable`, and single-active-turn index. |
| `romper/runs/worktree.py` | Configured scratch repo resolution pinning `base_sha`, trusted run-local `snapshots.git` initialization (`refs/romper/base`), isolated worker clone (`<id>/worktree`, `--no-hardlinks`, `origin` stripped, `core.hooksPath=/dev/null`), boundary-checked tree walker refusing escaping symlinks/special files, and immutable snapshot commits into `snapshots.git` returning `(revision_sha, tree_sha)`. |
| `romper/runs/audit.py` | Standalone write-before-act `RunsAudit` (`0600`, `O_NOFOLLOW`, `flock`, `fsync`, 10 MiB rotation, SHA256+length prompt redaction, fail-closed refusal on unwritable/unsafe target). |
| `romper/runs/adapters/base.py` & `codex.py` | Minimal `WorkerAdapter` interface and Codex-compatible JSON-RPC stdio driver (`codex app-server` handshake, turn start, normalized event stream, graceful stop). |
| `romper/runs/manager.py` | Local `RunManager` orchestrating `create`, `list`, `show`, `stop`, audit-before-act, idempotency, isolated process-group worker lifecycle through an owned persistent local supervisor, and trusted snapshot-before-settle. |
| `tests/fixtures/runs/codex_app_server_fixture.py` | Deterministic Python subprocess speaking `codex app-server` JSON-RPC 2.0 over stdio: supports normal completion (tracked edit + new untracked file), unsafe-symlink mode (creates a symlink escaping the worktree), and hold mode (writes a partial file + spawns a background child in its process group, records both PIDs, then waits). |
| `tests/test_runs_core_e2e.py` | Sole test suite for 3A: focused end-to-end subprocess CLI tests covering each independent contract below. |

### Proposed CLI contract for 3A (`[host] romper run ...`, unshipped)

- `[host] romper run create --repo SLUG --agent codex --prompt TEXT [--idempotency-key KEY] [--wait] [--config FILE] [--local-root DIR] [--json]`
- `[host] romper run list [--repo SLUG] [--state STATE] [--config FILE] [--local-root DIR] [--json]`
- `[host] romper run show RUN_ID [--config FILE] [--local-root DIR] [--json]`
- `[host] romper run stop RUN_ID [--config FILE] [--local-root DIR] [--json]`

*(In `--local-root DIR` mode, just like `romper/commands/backup.py`, no `sudo` is invoked and all state lives under `DIR/{state/runs.sqlite3,state/repos/,state/runs/<run-id>/{snapshots.git,worktree,home},logs/runs-audit.jsonl}`.)*

### Step-by-step Red/Green checklist for 3A

The first PR may expose only bounded, foreground fixture execution (`create
--wait` and `show`) with fail-closed allowlist, audit, and snapshot behavior.
Do not expose non-blocking `create` until a later PR can also stop and reap that
run. List and replay can land separately. Run the test-first loop for each
increment below, even when several increments share a PR.

1. **Branch and baseline check**
   - [ ] Cut branch `feat/runs-core` from `main` (per [CONTRIBUTING.md](../../CONTRIBUTING.md)).
   - [ ] Record baseline head SHA (`git rev-parse HEAD`) and run `[mac] make check` to confirm a clean green baseline.
   - [ ] Capture the initial missing-command probe:
     ```sh
     # [mac] baseline probe (expected exit code 2: invalid choice 'run')
     uv run --locked romper run --help
     ```
     Record exit code (`2`) and stderr showing `run` is not registered.

2. **Increment 1a — Reject unapproved repositories before touching state (Red -> Green)**
   - [ ] **Write E2E test first** in `tests/test_runs_core_e2e.py` (proposed: `test_create_rejects_unapproved_repo`): initializes a temporary scratch git repo and a `--local-root` config allowing only `scratch`, invokes `romper run create --repo forbidden --agent codex --prompt "SECRET-REJECT-MARKER" --local-root ... --json`.
   - [ ] **Prove Red reproducibly**: commit a test-only Red SHA (or archive base SHA + exact test patch in `.proof/`), then run:
     ```sh
     # [mac] proposed command — expected FAIL on Red SHA
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_create_rejects_unapproved_repo
     ```
     Record Red SHA/patch, non-zero exit code, failure output, and root cause (`run` subcommand missing).
   - [ ] **Implement minimal fix**: add `romper/commands/run.py`, config allowlist parsing for `[runs.repos.<slug>]`, `romper/runs/audit.py`, and fail-closed repo check.
   - [ ] **Prove Green + `make check`**: rerun the identical pytest command AND `[mac] make check`; assert pytest exit `0`, CLI returned non-zero with structured refusal, zero run directories/worktrees created, `runs-audit.jsonl` written (`mode 0600`) with prompt `length`+`sha256` and without `SECRET-REJECT-MARKER`, and `make check` exit `0`.

3. **Increment 1b — Refuse valid mutation when audit log is unwritable (Red -> Green)**
   - [ ] **Baseline probe**: invoke `romper run create --repo scratch --agent codex --prompt "audit-fail" --local-root ... --json` with the audit target made unwritable (e.g., read-only directory or wrong-mode/symlink audit file) and record current failure output before adding the guard.
   - [ ] **Write E2E test first** (proposed: `test_create_refuses_when_audit_unwritable`): asserts a valid approved-repo `create` exits non-zero when the audit log cannot be safely opened/appended, AND independent readbacks confirm zero SQLite run rows, zero `state/runs/<id>` worktree/snapshot dirs, and zero worker processes were created.
   - [ ] **Prove Red reproducibly**: record Red SHA/patch, run:
     ```sh
     # [mac] proposed command — expected FAIL on intended audit-refusal assertion
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_create_refuses_when_audit_unwritable
     ```
     Retain transcript.
   - [ ] **Implement minimal fix**: enforce fail-closed write-before-act audit ordering before any DB/filesystem/worker mutation.
   - [ ] **Prove Green + `make check`**: rerun the identical pytest command and `[mac] make check`; record Green SHA and transcripts.

4. **Increment 2 — Isolated worktree, Codex fixture run, trusted snapshot store, SQLite persistence, `list` & `show` (Red -> Green)**
   - [ ] **Baseline probe**: invoke `romper run create --repo scratch --agent codex --prompt "SECRET-PROMPT-MARKER" --wait --local-root ... --json` on Increment 1b Green head and capture failure.
   - [ ] **Write E2E test first** (proposed: `test_create_list_show_completes_with_trusted_snapshot`) plus `tests/fixtures/runs/codex_app_server_fixture.py`:
     - Seeds a scratch git repo with an initial commit (`base_sha`) and configures `--local-root` to launch the deterministic Codex JSON-RPC fixture.
     - Runs `romper run create --repo scratch --agent codex --prompt "SECRET-PROMPT-MARKER" --wait --local-root ... --json`, then `romper run list --local-root ... --json` and `romper run show <run_id> --local-root ... --json`.
     - **Observable assertions**:
       - `create` exits `0`, returns `run_id`, `state == "completed"`, `snapshot_status == "verified"`, `worktree` under `<local-root>/state/runs/<run_id>/worktree`, and 40-hex `base_sha`, `revision_sha`, and `tree_sha`.
       - This fixture run leaves the source scratch repo unchanged: `HEAD == base_sha`, `git status --porcelain` is clean, and no new branch or remote push occurred.
       - **Independent readback against the trusted `snapshots.git` store** (under `<local-root>/state/runs/<run_id>/snapshots.git`, never trusting worker checkout `.git`): `git --git-dir=<snapshots.git> rev-parse refs/romper/base` equals `base_sha`, `git --git-dir=<snapshots.git> rev-parse refs/romper/latest` equals `revision_sha`, `<revision_sha>^{tree}` equals `tree_sha`, and `git --git-dir=<snapshots.git> diff-tree --no-commit-id --name-only -r <base_sha> <revision_sha>` lists both the modified tracked file and the newly created untracked file.
       - `list` includes `<run_id>` with `state == "completed"`; `show` matches `base_sha`, `revision_sha`, `tree_sha`, `snapshot_status == "verified"`, and persisted canonical events (`run.queued`, `run.started`, `message.user`, `message.assistant`, `file.changed`, `run.finished`) in strictly increasing `seq` order (`1..N`).
       - `runs-audit.jsonl` has mode `0600`, records `create` before `started_at`, contains prompt `length` and `sha256`, and NEVER contains `SECRET-PROMPT-MARKER`.
   - [ ] **Prove Red reproducibly**: record Red SHA/patch, run:
     ```sh
     # [mac] proposed command — expected FAIL before store/worktree/adapter exist
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_create_list_show_completes_with_trusted_snapshot
     ```
     Retain transcript.
   - [ ] **Implement minimal fix**: add `romper/runs/store.py`, `romper/runs/worktree.py`, `romper/runs/adapters/{base,codex}.py`, and `romper/runs/manager.py` (`create`, `list`, `show`).
   - [ ] **Prove Green + `make check`**: rerun the identical pytest command and `[mac] make check`; record Green SHA and transcripts.

5. **Increment 3 — Idempotent `create` replay and payload-mismatch conflict (Red -> Green)**
   - [ ] **Baseline probe**: invoke `romper run create --repo scratch --agent codex --prompt "idempotent-a" --idempotency-key key-1 --wait --local-root ... --json` twice on Increment 2 Green head and capture failure (unsupported option or duplicate run).
   - [ ] **Write E2E test first** (proposed: `test_create_idempotency_replay_and_conflict`):
     - First `create` explicitly passes `--idempotency-key key-1` and `--prompt "idempotent-a"` (`--wait`), recording `run_id_1`.
     - Second `create` passes the exact same `--idempotency-key key-1` and `--prompt "idempotent-a"` and asserts exit `0`, identical `run_id_1`, and exactly one run/worktree in `list` and on disk.
     - Third `create` passes `--idempotency-key key-1` with `--prompt "different-b"` and asserts non-zero exit with a structured conflict error while `run_id_1` and run count remain unchanged.
   - [ ] **Prove Red reproducibly**: record Red SHA/patch, run:
     ```sh
     # [mac] proposed command — expected FAIL on intended idempotency assertion
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_create_idempotency_replay_and_conflict
     ```
     Retain transcript.
   - [ ] **Implement minimal fix**: wire `--idempotency-key` and `idempotency_keys` lookup/conflict inside `BEGIN IMMEDIATE`.
   - [ ] **Prove Green + `make check`**: rerun the identical pytest command and `[mac] make check`; record Green SHA and transcripts.

6. **Increment 4 — Fail-closed snapshot refusal on unsafe worktree symlink escape (Red -> Green)**
   - [ ] **Baseline probe**: drive the fixture in unsafe-symlink mode (creating a symlink inside the worktree pointing to a synthetic sentinel file outside the worktree) and observe missing refusal.
   - [ ] **Write E2E test first** (proposed: `test_snapshot_fails_closed_on_escaping_symlink`):
     - Fixture creates a symlink in the worktree pointing to an outside sentinel file containing `"OUTSIDE-SENTINEL"`.
     - **Observable assertions**: `create --wait` settles fail-closed with `state == "failed"`, `snapshot_status == "failed"`, `resumable == false`; `show` reports `snapshot_status == "failed"` and `revision_sha == null` (never advancing to an unverified SHA); independent readback of `snapshots.git` confirms `refs/romper/latest` was not created and `"OUTSIDE-SENTINEL"` does not appear in any object.
   - [ ] **Prove Red reproducibly**: record Red SHA/patch, run:
     ```sh
     # [mac] proposed command — expected FAIL on intended snapshot-refusal assertion
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_snapshot_fails_closed_on_escaping_symlink
     ```
     Retain transcript.
   - [ ] **Implement minimal fix**: enforce boundary-checked worktree walking (rejecting escaping symlinks and special files) and fail-closed snapshot state updates.
   - [ ] **Prove Green + `make check`**: rerun the identical pytest command and `[mac] make check`; record Green SHA and transcripts.

7. **Increment 5 — Non-blocking `create`, clean `stop` via owned supervisor, zero surviving worker/child processes, and partial trusted snapshot (Red -> Green)**
   - [ ] **Baseline probe**: invoke non-blocking `romper run create --repo scratch --agent codex --prompt "hold" --local-root ... --json` followed by `romper run stop <run_id> --local-root ... --json` and capture missing/failing stop behavior.
   - [ ] **Write E2E test first** (proposed: `test_stop_terminates_worker_tree_and_preserves_partial_snapshot`):
     - Launches the Codex JSON-RPC fixture in hold mode (writes a partial untracked file + spawns a background child process in its process group, records both PIDs to a marker file inside the worktree, then waits).
     - Starts non-blocking `create` (returning while supervisor stays alive), polls `show` until `state == "running"` and the fixture signals readiness, then runs `romper run stop <run_id> --local-root ... --json`.
     - **Observable assertions**:
       - `stop` exits `0` and returns `state == "stopped"`, `snapshot_status == "verified"`.
       - Both the worker PID and its spawned child PID have exited (zero surviving processes in the process group).
       - `show` and independent `snapshots.git` readback confirm a pinned `revision_sha` and `tree_sha` capturing the partial untracked file written before `stop`, and `run.finished` (`status: "stopped"`) is the last monotonic event in SQLite.
       - Calling `romper run stop <run_id>` a second time is idempotent (`exit 0`, state stays `stopped`, `revision_sha` unchanged).
   - [ ] **Prove Red reproducibly**: record Red SHA/patch, run:
     ```sh
     # [mac] proposed command — expected FAIL before stop lifecycle is implemented
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_stop_terminates_worker_tree_and_preserves_partial_snapshot
     ```
     Retain transcript.
   - [ ] **Implement minimal fix**: add `RunManager.stop` through the owned local supervisor, with process-group termination (`SIGTERM` -> bounded wait -> `SIGKILL` + reap), partial trusted snapshot into `snapshots.git`, and terminal SQLite update.
   - [ ] **Prove Green + `make check`**: rerun the identical pytest command and `[mac] make check`; record Green SHA and transcripts.

8. **3A exit gate and proof submission**
   - [ ] Confirm the 3A PRs contain **no** HTTP/SSE/MCP routes, no Tailscale Serve mutations, no `romper-runs.service` or `remote/install.d/` edits, no real vendor CLI invocation or credential staging, no other adapters, and no post-hoc unit tests.
   - [ ] Run the final repository gate into private `.proof/`:
     ```sh
     # [mac]
     umask 077
     mkdir -p .proof
     chmod 700 .proof
     set -o pipefail
     make check 2>&1 | tee .proof/make-check.log
     ```
     Require exit code `0` (ShellCheck, Ruff lint, Ruff format, pytest with zero unintended skips, and full-history `gitleaks`).
   - [ ] Post the sanitized PR comment (per [verify-romper](../../.agents/skills/verify-romper/SKILL.md)) containing: base SHA, every increment's Red SHA (or base SHA + exact test patch reference) and Green SHA, final PR head SHA, all public-boundary probe and Red -> Green transcripts with exit codes and root causes, per-increment and final `make check` summaries, and an explicit note that OS sandbox containment, real vendor CLIs, and Level 3 host proof are deferred to Sub-slices 3B–3F.

## Host acceptance gate (Sub-slice 3F)

### Result of 2026-12-27

Verdict: **INCONCLUSIVE**. No check failed that romper has to answer for, and three adapters are `BLOCKED`.

| What | Verdict | What was seen |
| --- | --- | --- |
| Install | PASS | All 106 installed Python files equal the checkout. The host differs only in what romper owns. |
| Service, CLI, REST, SSE, MCP, tokens, limits, recovery | PASS | `tests/runs_smoke.py`, 113 checks. |
| Worker sandbox, its way out, its screen, restart and crash | PASS | `tests/runs_host_proof.py`, 71 checks. |
| Signed webhooks | PASS | 10 checks, with a refused delivery and its retry. |
| Request from a second device | PASS | A browser on another device reached the run service over the tailnet and got its error page. A request with no token is answered 401. |
| Uninstall and reinstall | 81 of 82 PASS | Equal before and after: the list of 417 runs, the counts of turns and recordings, the usage totals, the number and file modes of tokens and sign-ins, the commits of each completed run's result and the digest of each recording file. Before as after, 112 of the 137 completed runs had the commit they name on disk, and 15 of the 55 recording records had a file that matches its digest. The contents of tokens and sign-ins were not compared. There was one event more after it, which is what stopping the active run adds. For one completed run the service gave the same events, patch and recording. A token from before still worked and the interrupted run resumed. The check that failed expected setup to bring back an app that was added by hand. It was wrong and is corrected. romper was not uninstalled again to repeat it. |
| Token counts of each turn | INCONCLUSIVE | Only Codex reports them to the usage ledger, and no Codex turn ran. That each is counted once is held by tests, not by this run. |

| Adapter | Verdict | What was seen |
| --- | --- | --- |
| `claude` | PASS | A turn, a steer inside it, and a turn with its own screen. |
| `grok` | PASS | A turn, an interrupt, and a turn with its own screen. It refuses a steer, as its row says. |
| `hermes` | PASS | A turn and an interrupt. It refuses a steer, as its row says. |
| `acp`, `cli` | PASS | A turn, a resume and an interrupt, with the test agents of this repository. |
| `opencode` | PASS on 2026-12-24 | It ran in the acceptance of 3E and was not run again. |
| `codex` | BLOCKED | The sign-in on the host belongs to daily work, and proof turns stay off it. Its last real turns were in 3C. |
| `agy`, `cursor-agent` | BLOCKED | Neither has a declared credential file channel, so no run can sign them in. |

The gate below is the plan this run followed.

### The plan

When Sub-slices 3A–3F are complete, run full Level 1 + Level 3 verification per [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and [host-session.md](../../.agents/skills/verify-romper/references/host-session.md) on the isolated Ubuntu 24.04 x86_64 host (`HOST`):

1. **Deploy and hash-verify**: Deploy the final checkout with `[mac] ./setup HOST` inside a `host-session.md` wrapper and verify installed wheel/file hashes against the checkout SHA.
2. **Per-adapter verdict matrix (no single-adapter pass)**: Exercise and record an explicit `PASS` / `FAIL` / `BLOCKED` verdict for EVERY required Slice 3 adapter (`codex`, `claude`, `grok`, `agy`, `cursor-agent`, `opencode`, `hermes` via its standalone runtime outside `/home/romper`, generic ACP, and generic NDJSON CLI). Verify `[host] sudo romper run agents`, `agents_list`, and `GET /v1/agents` report run-identity readiness inside `bwrap` (not desktop `/home/romper` logins). Missing installation or run-only sign-in for any required adapter MUST be recorded `BLOCKED` (overall Slice 3 host verdict `INCONCLUSIVE`, never silently `PASS`).
3. **Equivalent dual-transport coverage, concurrency & ordered SSE**: Drive `romper-runs.service` over Tailscale via proposed `[mac] uv run --locked python tests/runs_smoke.py HOST --out "$proof/runs"` covering equivalent actions across BOTH all 12 MCP tools AND all REST/SSE endpoints, launching concurrent runs in an approved scratch repo with isolated worktrees and `romper-run-display@:N` displays, verifying concurrent-write SSE catch-up, backpressure disconnect + `Last-Event-ID` reconnect, and cursor pagination with zero dropped or out-of-order sequences.
4. **Live steering, interrupt, queue, trusted snapshots & accurate usage**: Exercise `delivery: "steer"`, `interrupt`, `delivery: "queue"` (both active and re-queueing a settled run), and bounded fail-closed `approval.requested` denial; confirm final diffs read from trusted `snapshots.git` include modified tracked and newly created untracked files with pinned `revision_sha`/`tree_sha` and zero remote branch pushes; confirm `[host] romper usage` / `Ledger.report()` reports exact non-duplicated token totals after interim updates, turn completion, and service replay.
5. **Idempotency, crash recovery & strict ownership**: Replay `POST /v1/runs` with the same `Idempotency-Key` (and mismatched payload -> `409`) and confirm exactly one worker executes; simulate interrupted startup (`starting` before worktree ready -> `failed`, `resumable = 0`), mid-run `systemctl restart romper-runs.service` / `SIGKILL` (`running -> interrupted`, `stopping -> stopped`), and snapshot refusal (`failed`, `resumable = 0`, preserving last verified revision); confirm zero surviving owned scope processes (`cgroup.events` `populated 0`), preservation of an unrelated synthetic scope and sibling display generation, preserved trusted snapshot, and clean `resume`.
6. **Authorization, webhooks, sandbox & GUI/artifact isolation**:
   - Verify HTTP `401`/`403` for missing/revoked tokens (including immediate close of an open SSE stream upon revocation), `mcp`/`mcp:exec`/`usage-sync` tokens, insufficient scopes (e.g. `runs:read` or `runs:steer` refused on `create`/`resume`/re-queueing a settled run; `runs:create` refused on `stop`; `runs:publish` refused on all Slice 3 mutations), and **cross-repo denials** (token scoped to repo A refused on repo B's `list` filter, `show`, `events`, `diff`, `artifacts`, artifact fetch, and idempotent replay).
   - Verify **HMAC-SHA256 signed outgoing webhooks**: valid signature verification, retry-after-transient-failure readback, and SSRF refusal of non-global/unapproved addresses.
   - Verify **inside a sandboxed `romper-run` worker** that `/home/romper`, `/etc/romper/secrets/`, every configured repository path, `snapshots.git`, `runs.sqlite3`, all loopback ports, IPv4+IPv6 cloud metadata (`169.254.169.254`, `fd00:ec2::254`), and tailnet IPv4/IPv6/routed destinations (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`, `tailscale0`) are denied.
   - Verify **GUI & private artifact boundaries**: the GUI worker accesses its assigned `:N` X11 socket and captures a private `.mp4` downloadable only with repo-scoped `runs:read` auth; a sibling display (`:77` or another run's `:M`) is inaccessible from the worker; `/romper/recordings`, `/romper/api/recordings`, and `/romper/recordings/{id}.mp4` deny/omit all run recordings.
7. **Host diff, parameterized Serve check & proof publication**: Complete host cleanup, run `remote/host-diff.sh compare` (retaining the raw comparator failure on the changed Serve line per `host-session.md`) plus the separate Serve JSON check using parameterized `compare_serve(..., target="unix:/run/romper-runs/http.sock")` and `without_serve_sockets`, verify filtered `host-diff.sh` passes cleanly, and post the complete sanitized readbacks, adapter verdict matrix, and host diff in the pull request comment.

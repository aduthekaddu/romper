# Cloud-agent run manager and live steering

> **Status: Unshipped (Planned).** None of the Slice 3 runtime modules, systemd units, installer hooks, or E2E suites exist in `main` yet. Issue [#13](https://github.com/aduthekaddu/romper/issues/13) provides product scope context only and is not evidence of shipped functionality. Every new file path, CLI subcommand, API route, and test command below is **proposed / unshipped** unless explicitly listed under **Already shipped in `main`**.

This slice builds a self-hosted cloud-agent run manager modeled on how coordinator bots such as Grok Bot drive Cursor Cloud Agents. Any authorized, repository-scoped MCP client or HTTP coordinator on your tailnet will be able to start coding runs on any installed catalog agent CLI, stream ordered events, steer a running turn, queue follow-up turns, run jobs concurrently in isolated worktrees, and inspect the resulting diff and artifacts. This slice covers the run execution and steering scope of [#13](https://github.com/aduthekaddu/romper/issues/13) while keeping draft PR publishing and inbound triggers in [Slice 4](v2-04-publish.md) and web wall / operational alerts in [Slice 5](v2-05-alerts.md).

> **Reviewed baseline:** Romper `main` at `cccdfccb0e05`. AGY (Gemini 4 Neon XHigh) inspected `a43cabe`; the only intervening changes are the Droid CI removal and the notification test fix. Neither adds run-manager code.

**Start here:** 3A is one local run from start to stop against a scratch repository. Make the first real CLI test fail, then get that same test to pass. Persist state in SQLite and prove the worker cannot change the source checkout. Leave remote access, live steering, more agents, and host deployment for separate PRs.

## Baseline inventory: shipped in `main` vs. unshipped

### Already shipped in `main` (reusable foundations)

| Area | Inspected paths and identifiers | Current behavior relevant to Slice 3 |
| --- | --- | --- |
| CLI discovery | `romper/cli.py` (`build_parser`, `main`), `romper/commands/*.py` | Auto-discovers modules in `romper/commands/` exposing `register(subparsers)` (14 modules currently; no `run.py`). |
| Config & ports | `romper/config.py` (`Config`, `Config.env`, `parse`, `load`), `config/romper.example.toml` | Validates `[access]`, `[desktop]`, `[ports]`, `[recording]`, `[fast_lane]`, `[apps]`, `[backup]`, `[notify]`. Reserves TCP ports `8780` (`stream`), `8781` (`tunnel_metrics`), `8782` (`mcp`), `8443` (`mcp_https`), `8783` (`web`), plus opt-in `8784` (`fast_stream`), `8444` (`fast_https`), and UDP `8785` (`fast_media`). |
| Local-root CLI testing | `romper/commands/backup.py` (`--local-root`), `tests/backup_proof.py` | Established pattern for driving a host CLI end-to-end against an isolated temp tree without `sudo`, systemd, or touching `/etc/romper`. |
| Auth tokens & audit | `romper/mcp/tokens.py` (`Tokens`, `SCOPES`, `AUTH_SCOPES`), `romper/mcp/audit.py` (`Audit`, `Audit.record`, `_open_private`, `_digest`), `romper/commands/mcp.py` (`run_token`) | SHA256-hashed bearer tokens in `0700`/`0600` root-only files with `O_NOFOLLOW`, `fcntl.flock`, and `hmac.compare_digest` (currently only `mcp`, `mcp:exec`, `usage-sync`). Write-before-act 10 MiB rotating JSONL audit with SHA256+length redaction (`romper/mcp/audit.py` is currently coupled to `romper.mcp.tools.TOOLS`). |
| Tailscale Serve & HTTP/MCP | `romper/mcp/serve.py` (`TailscaleServe`, `McpServe`, `occupied`, `matches`, `without_entry`), `romper/mcp/server.py` (`BearerGate`, `create_app`, `serve`, `StreamableHTTPSessionManager`, `TransportSecuritySettings`), `romper/commands/fast_lane.py` (`publisher`) | Reusable versioned ETag/`If-Match` Tailscale Serve manager over `/var/run/tailscale/tailscaled.sock` targeting root-private Unix sockets, plus Starlette/uvicorn + official MCP SDK Streamable HTTP transport with DNS-rebinding Host/Origin checks. |
| Displays & recordings | `romper/display.py` (`DisplayManager`, `DisplaySession`, `state_lock`), `romper/record.py` (`Recorder`, `Recording`, `RecordingPolicy`, `valid_video`) | Allocates isolated `Xvfb :78..:199` units (`romper-display@.service`) and records them via transient `systemd-run --unit=romper-record-<id>` into `/var/lib/romper/recordings/<id>.mp4` (`root:romper`, `0640`). Note: `DisplayManager.start` hardcodes `reserved = {8780..8785, 8443, 8444}` plus `*_PORT` from `/etc/romper/romper.env`. |
| Cgroup & process cleanup | `romper/mcp/tools.py` (`DesktopTools.exec`, `_stop_exec_scope`), `romper/apps.py` (`System.as_user`, `System.stop_processes`) | Transient `systemd-run --system --scope` with `KillMode=control-group`, `KillSignal=SIGKILL`, `BindsTo`, and explicit `cgroup.events` (`populated 0`) drain checks; `setpriv --no-new-privs`, `env -i`, and `pidfd_open`/`pidfd_send_signal` for race-free signaling. |
| Catalog, sign-in & bwrap | `catalog/{codex,claude-code,grok,agy,cursor-agent,opencode,hermes}.toml`, `romper/signin.py` (`cli_state`, `_CHECKS`), `remote/apparmor/romper-codex-bwrap` | Pins all 7 coding CLIs (`codex 0.163.0`, `claude-code 2.1.304`, `grok 1.0.62`, `agy 1.5.0`, `cursor-agent 2026.10.22-27dcf5f`, `opencode 1.19.3`, `hermes 0.22.2`). `codex.toml` ships `codex-resources/bwrap` (`0750`, group `romper`, AppArmor `romper-codex-bwrap`). `hermes.toml` installs under `/home/romper/.hermes/hermes-agent`. `agy.toml` and `cursor-agent.toml` have no static `[signin] files` and probe via CLI. |
| Usage ledger | `romper/usage/store.py` (`Ledger`, `DATABASE`, `Ledger.ingest`, `MACHINE`), `romper/usage/model.py` (`AGENTS`, `Batch`, `Record`, `Counts`, `identity`) | SQLite ledger at `/var/lib/romper/usage/usage.sqlite3` (`root:romper`, `0640`) keyed by `(machine, agent, event_id)`; `romper-usage.service` scans `/home/romper`. |
| Host install, firewall & proof | `remote/install.sh`, `remote/lib.sh` (`UNITS`, `OWNED`, `ACCOUNTS`, `preflight`, `account`, `unit`, `port_free`), `remote/install.d/{10-base,40-firewall,60-apps,80-mcp,90-usage}.sh`, `remote/uninstall.sh`, `remote/host-diff.sh`, `tests/mcp_smoke.py` (`compare_serve`, `without_serve_sockets`, `Host`), `.github/workflows/check.yml` | Strict ownership ledger (`/var/lib/romper/owned`, `/var/lib/romper/accounts`), `table inet romper` loopback firewall admitting only `romper` and `romper-tunnel`, host-diff ownership audit, and GitHub-hosted `ubuntu-24.04` CI running `make check` (`shell`, `lint`, `test`, `secrets`). |

### Unshipped work to build in Slice 3 (all proposed)

- **Core run package (proposed)**: `romper/runs/` (`__init__.py`, `store.py`, `worktree.py`, `audit.py`, `sandbox.py`, `manager.py`, `tokens.py`, `server.py`, `mcp_tools.py`, `webhooks.py`, `serve.py`, `adapters/{__init__,base,codex,claude,grok,agy,cursor_agent,opencode,hermes,acp,cli}.py`).
- **CLI module (proposed)**: `romper/commands/run.py` (auto-discovered by `romper/cli.py`).
- **Host installer, firewall, AppArmor, and unit (proposed)**: `remote/units/romper-runs.service`, `remote/install.d/96-runs.sh`, `remote/apparmor/romper-run-bwrap`, plus targeted additions to `romper/config.py`, `config/romper.example.toml`, `romper/display.py`, `romper/commands/mcp.py` (or `run.py` token subcommands), `remote/lib.sh`, `remote/install.sh`, `remote/install.d/10-base.sh`, `remote/install.d/40-firewall.sh`, and `remote/uninstall.sh`.
- **Verification suites and docs (proposed)**: `tests/fixtures/runs/*`, `tests/test_runs_*_e2e.py`, `tests/runs_smoke.py`, `.agents/skills/verify-romper/features/runs.md`, plus updates to `ARCHITECTURE.md`, `docs/host.md`, `docs/threat-model.md`, and `.agents/skills/verify-romper/references/planned-slices.md`.

## Scope preservation and explicit exclusions

### Preserved Slice 3 target scope (delivered across Sub-slices 3A–3F)

1. **Dedicated service & storage**: `romper-runs.service` backed by SQLite at `/var/lib/romper/runs/runs.sqlite3` and an append-only write-before-act audit log at `/var/log/romper/runs-audit.jsonl` (root-owned, mode `0600`), published over Tailscale Serve on its own recorded HTTPS port and root-private Unix socket (`/run/romper-runs/http.sock`).
2. **Host CLI**: `[host] sudo romper run create|list|show|message|steer|interrupt|stop|resume|events|diff|artifacts|agents` (plus service/Serve lifecycle actions `serve|publish|unpublish|status`, proposed, matching `romper/commands/mcp.py`).
3. **Dual authenticated remote interfaces** over the same run state machine, gated by revocable, repo-scoped bearer tokens (`runs:read`, `runs:create`, `runs:steer`, `runs:stop`, `runs:publish`):
   - **MCP tools**: `run_create`, `run_list`, `run_get`, `run_message`, `run_steer`, `run_interrupt`, `run_stop`, `run_resume`, `run_events`, `run_diff`, `run_artifacts`, `agents_list`.
   - **REST, SSE, and signed webhooks**: `POST /v1/runs` (with `Idempotency-Key`), `GET /v1/runs`, `GET /v1/runs/{id}`, `POST /v1/runs/{id}/messages` (`delivery: "queue"` or `"steer"`), `POST /v1/runs/{id}/interrupt`, `POST /v1/runs/{id}/stop`, `POST /v1/runs/{id}/resume`, `GET /v1/runs/{id}/events` (resumable SSE with `Last-Event-ID` and cursor pagination), `GET /v1/runs/{id}/diff`, `GET /v1/runs/{id}/artifacts`, `GET /v1/agents`, and HMAC-SHA256 signed outgoing webhooks with retry backoff.
4. **Canonical normalized event stream**: `run.queued`, `run.started`, `message.user`, `message.assistant`, `tool.started`, `tool.finished`, `command.output`, `file.changed`, `approval.requested`, `artifact.created`, `usage.updated`, `run.finished`.
5. **Worker adapters** in `romper/runs/adapters/`:
   - **Codex (`codex`)**: `codex app-server` over JSON-RPC stdio for live turn steering and interrupts, with `codex exec --json` and `codex exec resume` fallback (see [non-interactive Codex docs](https://developers.openai.com/codex/noninteractive)).
   - **Claude Code (`claude`)**: `claude -p --output-format stream-json --input-format stream-json --resume <session-id>`.
   - **Grok Build (`grok`)**: `grok agent stdio` (ACP) and `grok -p --output-format streaming-json --session-id <id> --resume <id>`.
   - **Antigravity (`agy`)**: `agy acp` (ACP stdio) and `agy -p --output-format stream-json --input-format stream-json --conversation <id>`.
   - **Cursor CLI (`cursor-agent`)**: `cursor-agent -p --output-format stream-json --stream-partial-output --resume <chatId>`.
   - **OpenCode (`opencode`)**: `opencode serve` and `opencode run --format json --session <id>`.
   - **Hermes Agent (`hermes`)**: `hermes chat -q <prompt> --format stream-json --resume <id>`.
   - **Generic ACP and CLI adapters**: configurable command templates speaking the [Agent Client Protocol](https://agentclientprotocol.com/protocol/v1/session-setup) or newline-delimited JSON.
6. **Concurrency, worktree isolation, and sandboxing**: Configured global and per-agent concurrency limits; isolated per-run checkout at `/var/lib/romper/runs/<id>/worktree` materialized from a bare repo cache on the host; workers running as dedicated non-root `romper-run` inside `bwrap` (with optional Docker backend only if explicitly configured and already installed) binding only the run worktree read-write and approved run-only provider credentials when required; never exposing `/home/romper`, `/etc/romper/secrets/`, or `agent_root`.
7. **GUI profiles & artifacts**: Opt-in GUI profile allocates an isolated `Xvfb :N` display via `romper/display.py:DisplayManager` and records it via `romper/record.py:Recorder`, saving screenshots and the completed `.mp4` recording as run artifacts.
8. **Immutable worktree snapshots & usage accounting**: On every turn finish, stop, or interrupt, snapshot the worktree (including untracked files) into an immutable git commit (`revision_sha`) and tree SHA (`tree_sha`) inside the run repository; return them from `run_diff` and `GET /v1/runs/{id}/diff`; ingest run token usage into `/var/lib/romper/usage/usage.sqlite3`.
9. **Documentation & host proof**: Update `ARCHITECTURE.md`, `docs/host.md`, `docs/threat-model.md`, and `.agents/skills/verify-romper/{features/runs.md,references/planned-slices.md}`.

### Explicit exclusions (out of scope for Slice 3)

- **Slice 4 ([v2-04-publish.md](v2-04-publish.md))**: No `[host] sudo romper run publish`, `run_publish` MCP tool, `POST /v1/runs/{id}/pr`, `git push` to remotes, `romper/<run-id>` branch publishing, GitHub App/fine-grained publishing credentials, or inbound webhook trigger daemon (`[host] sudo romper triggers serve`). Slice 3 accepts `runs:publish` in token metadata so Slice 4 can consume it without token migration, but no Slice 3 route pushes code or opens PRs.
- **Slice 5 ([v2-05-alerts.md](v2-05-alerts.md))**: No `/romper/runs` HTML page, no `/romper/api/wall` active-runs panel, no `romper/web/theme.css` refactor, no persistent `backup.json` / `restore-check.json`, no `OnFailure=romper-notify-failure@%n.service` drop-ins, and no `[notify] quota_thresholds` alerts.
- **Transport & packaging boundaries**: Never add `romper-runs.service` to Cloudflare Tunnel (Tailscale-only per [Decision 5](../decisions.md)). Do not install Docker onto the host during `./setup HOST`. Do not add new third-party Python runtime dependencies to `pyproject.toml` unless strictly justified (Starlette, uvicorn, Pydantic, and `mcp` are already in `pyproject.toml`; outgoing webhooks can use `urllib`/`http.client` with DNS-pinned sockets).
- **Testing & security boundaries**: No post-hoc unit tests written after implementation (E2E through public boundaries is the primary verification mechanism). No exploit development, sandbox escape payload crafting, or offensive workflows; security E2E tests verify fail-closed denials against synthetic sentinel files and blocked addresses.

## Architecture flow and key design decisions

### Compact architecture flow (target Slice 3 state, unshipped)

```mermaid
flowchart LR
  subgraph Drivers["Clients and Operators"]
    cli["[host] sudo romper run ..."]
    mcpc["Tailnet MCP Client"]
    httpc["Tailnet REST/SSE Coordinator"]
  end

  subgraph Edge["Tailnet Edge (no Cloudflare)"]
    ts["Tailscale Serve :8445 -> unix:/run/romper-runs/http.sock"]
    fw["nftables inet romper (loopback :8786 + egress guards)"]
  end

  subgraph Daemon["romper-runs.service (root, UMask 0077)"]
    auth["RunsBearerGate (repo + scope tokens in /etc/romper/secrets/runs-tokens/)"]
    audit["Write-Before-Act Audit (/var/log/romper/runs-audit.jsonl, 0600)"]
    db[("SQLite WAL (/var/lib/romper/runs/runs.sqlite3)")]
    mgr["RunManager + Scheduler + Git Snapshotter"]
    wh["Signed Webhook Dispatcher (HTTPS + HMAC-SHA256)"]
  end

  subgraph Worker["Per-Run Isolation (transient systemd scope romper-run-ID.scope)"]
    bwrap["bwrap + AppArmor romper-run-bwrap (UID romper-run, no-new-privs)"]
    wt["/var/lib/romper/runs/ID/worktree (RW, self-contained .git)"]
    roauth["Run-only provider identity (opt-in, never desktop credentials)"]
    adapter["Worker CLI (codex app-server, claude, ACP, ...)"]
  end

  subgraph Reused["Reused Host Subsystems (root-mediated)"]
    cache["Bare Repo Cache (/var/lib/romper/runs/repos/SLUG.git, root 0700)"]
    disp["DisplayManager (:N) + Recorder (.mp4) [GUI profile only]"]
    usage[("Usage Ledger (/var/lib/romper/usage/usage.sqlite3)")]
  end

  subgraph Blocked["Explicitly Blocked from Workers"]
    deny["/home/romper, /etc/romper/secrets, agent_root, loopback services, IMDS, Slice 4 publisher"]
  end

  cli --> mgr
  mcpc --> ts --> auth
  httpc --> ts
  fw -.protects.- auth
  auth --> audit --> mgr
  mgr <--> db
  mgr --> cache
  mgr --> bwrap --> adapter
  adapter <--> wt
  roauth -.RO mount.- adapter
  mgr -.GUI profile.- disp
  mgr --> usage
  mgr --> wh
  bwrap -.denied.- deny
```

### Key design decisions

1. **Dedicated service, ports, and Serve ownership record**: Run `romper-runs.service` separately from `romper-mcp.service` so coding runs never share lifecycle locks, token stores, or crash domains with desktop control. Proposed defaults in `romper/config.py`: `ports.runs = 8786` (loopback TCP protected by `table inet romper` `@ports`) and `ports.runs_https = 8445` (Tailscale Serve HTTPS targeting `unix:/run/romper-runs/http.sock`, ownership record `/etc/romper/runs-serve.json` via `romper/mcp/serve.py:TailscaleServe`). Update `romper/display.py:DisplayManager.start`'s hardcoded `reserved` set alongside `Config.env()` (`ROMPER_RUNS_PORT`, `ROMPER_RUNS_HTTPS_PORT`) so extra display streams cannot collide with run ports.
2. **Hard directory-level token isolation**: Store run tokens in `/etc/romper/secrets/runs-tokens/` (`root:root`, dir `0700`, files `0600`) rather than sharing `/etc/romper/secrets/mcp-tokens/`. Each token file stores JSON `{"sha256", "scopes", "repos"}` where `scopes` is a non-empty subset of `{"runs:read", "runs:create", "runs:steer", "runs:stop", "runs:publish"}` and `repos` is an explicit allowlist of configured repository slugs (never `*` by default). Structurally guarantees that `mcp`, `mcp:exec`, and `usage-sync` tokens cannot authenticate to `romper-runs`, and `romper token revoke --all` retains its documented MCP-only semantics.
3. **Never place `romper-run` in the `romper` group**: Inspecting `romper/record.py`, `romper/usage/store.py`, `remote/install.d/20-desktop.sh`, `90-usage.sh`, `95-wall.sh`, and `catalog/codex.toml` shows that `root:romper` (`0640`/`0660`/`0750`) grants access to desktop recordings, the usage ledger, the notify socket, and Codex's bundled `bwrap`. Therefore `romper-run` MUST have its own primary group (`romper-run`) and zero membership in `romper` or `sudo`. Create `romper-run` via `account` in `remote/install.d/10-base.sh` and validate it in `remote/lib.sh:preflight` so `40-firewall.sh` has its UID before writing nftables rules.
4. **Dedicated `bwrap` and AppArmor profile (`romper-run-bwrap`)**: Because `catalog/codex.toml`'s bundled `codex-resources/bwrap` is mode `0750` group `romper` and `remote/apparmor/romper-codex-bwrap` covers only that binary, install Debian's `bubblewrap` (`apt_install bubblewrap` in `96-runs.sh`, automatically tracked in `/var/lib/romper/packages` for `host-diff.sh`) plus a dedicated owned AppArmor profile `remote/apparmor/romper-run-bwrap` (automatically covered by `remote/lib.sh:unowned` and `remote/host-diff.sh`). Inside the outer `bwrap` sandbox (`--unshare-pid`, `--unshare-ipc`, `--unshare-uts`, `--die-with-parent`, `--new-session`, `--clearenv`), Codex runs with the outer `bwrap` as its isolation boundary instead of needing group `romper` access. Docker remains an optional, non-default backend only when already installed and explicitly selected in config.
5. **Isolated self-contained worktree from a root-only bare cache**: Keep the bare repository cache `/var/lib/romper/runs/repos/<slug>.git` strictly `root:root` `0700` and NEVER mount it into a worker sandbox (a writable shared `.git/worktrees` or object store would let one run corrupt another run or plant git hooks). Materialize `/var/lib/romper/runs/<run-id>/worktree` by cloning locally with `git clone --local --no-hardlinks --single-branch` from the bare cache into the run's isolated checkout, removing the `origin` remote immediately, and setting `core.hooksPath=/dev/null`. The worker owns only `/var/lib/romper/runs/<run-id>/worktree` RW and an ephemeral scratch `$HOME` under `/var/lib/romper/runs/<run-id>/home`. Do not execute Git as root inside worker-controlled checkouts. Freeze or drain the worker before collecting changes. Snapshot through an unprivileged helper and trusted Git metadata isolated from the worker, never trusting worker-controlled Git config, hooks, filters, special files, or links escaping the checkout. Fail closed if a snapshot cannot be captured safely.
6. **Dedicated provider identity, never desktop credentials**: The 3A fixture needs neither credentials nor egress. For real adapters, use an explicitly configured run-only identity or a broker that keeps provider credentials out of the worker. If an adapter requires a credential file directly, allow only the adapter's dedicated, narrowly scoped run credential after reviewing its egress and lifecycle. A read-only mount blocks writes, not copying. Never stage credentials from `/home/romper`, mount a desktop profile, or include a provider token in logs or artifacts. Keep a real adapter disabled until its supported sign-in method and isolation are verified. Map catalog ID `claude-code` to CLI key `claude` at the adapter boundary.
7. **Deterministic usage ingestion without double-counting**: Because workers execute with `$HOME=/var/lib/romper/runs/<run-id>/home` instead of `/home/romper`, `romper-usage.service` will not scan worker sessions. When an adapter emits `usage.updated` or completes a turn with known token counts, `romper-runs` calls `romper/usage/store.py:Ledger.ingest("host", batch)` using `event_id = identity("run", run_id, turn_id, usage_seq)` so retries and replays are idempotent and never double-count.
8. **Repository allowlist only**: Clients reference configured repo slugs (e.g., `[runs.repos.scratch]`) declared in `/etc/romper/romper.toml` (or `--config` in `--local-root` mode), never arbitrary filesystem paths or client-supplied remote URLs.
9. **Installer ordering (`96-runs.sh`)**: Run `remote/install.d/96-runs.sh` after `10-base.sh` (`romper-run` account), `20-desktop.sh` (displays/recordings), `40-firewall.sh` (`ROMPER_RUNS_PORT` + egress guards), `60-apps.sh` (`git` + catalog CLIs), and `90-usage.sh` (`/var/lib/romper/usage/usage.sqlite3`).

## Lifecycle, state machine, and core invariants

### Run and turn state machines

```mermaid
stateDiagram-v2
  [*] --> queued: create (slot busy or queued)
  queued --> starting: scheduler acquires slot
  queued --> stopped: stop before start
  starting --> running: worktree + sandbox + adapter ready
  starting --> stopping: stop during startup
  starting --> failed: setup or boot error
  running --> running: turn ends + next queued turn popped
  running --> completed: turn ends (queue empty) + snapshot saved
  running --> interrupted: interrupt or service restart + snapshot saved
  running --> stopping: stop requested
  running --> failed: worker crash / protocol error + best-effort snapshot
  stopping --> stopped: worker killed + cgroup empty + snapshot saved
  completed --> queued: resume / follow-up turn
  interrupted --> queued: resume / follow-up turn
  stopped --> queued: resume / follow-up turn
  failed --> queued: resume (only if worktree intact)
```

- **Run states**: `queued`, `starting`, `running`, `stopping`, `completed`, `interrupted`, `stopped`, `failed`. Active states are `{queued, starting, running, stopping}`; settled (resumable) states are `{completed, interrupted, stopped, failed}`.
- **Turn states**: `queued`, `running`, `interrupting`, `completed`, `interrupted`, `stopped`, `failed`.
  - `message` with `delivery = "queue"` appends a `queued` turn to the run (or re-queues a settled run via the same path as `resume`).
  - `message` with `delivery = "steer"` (or `steer`) requires an active `running` turn on an adapter supporting live steering (e.g., `codex app-server`); it injects the user turn message into the active protocol session without terminating the worker, emitting `message.user` with `delivery: "steer"`. On adapters without live steering, `steer` returns HTTP `409 Conflict` (or explicit structured refusal) rather than silently downgrading to `queue`.
  - `interrupt` transitions the active turn `running -> interrupting`, sends the adapter's protocol interrupt (or `SIGINT` to the worker process group as fallback), waits for a bounded grace window, escalates to scope kill if unresponsive, snapshots the worktree, and settles the run to `interrupted`.
  - `stop` transitions the run to `stopping`, cancels all `queued` turns (`stopped`), terminates the active worker scope, confirms cgroup drain, snapshots the worktree, and settles the run to `stopped`.

### Core invariants

1. **Write-before-act audit**: Every mutating operation (`create`, `message`, `steer`, `interrupt`, `stop`, `resume`) appends a JSONL record (`time`, `actor`/`token`, `action`, `run_id`, `repo`, redacted digests of prompts/messages/webhook secrets) to `/var/log/romper/runs-audit.jsonl` (mode `0600`, `O_NOFOLLOW`, `fcntl.flock`, `os.fsync`, 10 MiB rotation to `.1`) BEFORE mutating SQLite or spawning/signaling any worker. If the audit write fails, the mutation is refused. Raw prompt text is replaced by `{"length", "sha256"}`.
2. **Single active turn per run**: Enforced at the SQLite layer via a partial unique index `CREATE UNIQUE INDEX turns_one_active ON turns(run_id) WHERE state IN ('running', 'interrupting')` inside `BEGIN IMMEDIATE` transactions.
3. **Exclusive run resources**: Each `run_id` gets a unique hex ID, unique `/var/lib/romper/runs/<run-id>/worktree`, unique ephemeral worker `$HOME`, and (when GUI profile is requested) a unique `:N` display (`N >= 78`, never `:77`) and recording ID. Stopping or failing a run stops only its own display and recording and never affects `:77` or other runs.
4. **Immutable snapshot before settle**: On every turn completion, interrupt, stop, or post-boot crash (whenever the worktree exists), an unprivileged snapshot helper creates a local snapshot commit capturing tracked changes, deletions, and untracked files (excluding `.git` and honoring worktree boundary checks so symlinks outside the worktree are never dereferenced or archived), records `revision_sha` (commit SHA) and `tree_sha` (`<commit>^{tree}`) on the turn and run rows in SQLite, and returns them in `show` / `diff` / `GET /v1/runs/{id}/diff`.
5. **Restart and orphan handling**:
   - On host mode, every worker runs inside a transient systemd scope `romper-run-<run-id>-<turn-seq>.scope` with `KillMode=control-group`, `KillSignal=SIGKILL`, `TimeoutStopSec=5`, and `BindsTo=romper-runs.service` (reusing the pattern in `romper/mcp/tools.py:DesktopTools.exec` and `_stop_exec_scope`). In `--local-root` mode, workers run in a dedicated process group (`start_new_session=True`) tracked by an owned local supervisor with process identity and a private control socket. The supervisor stays alive after a non-blocking `create` exits; `stop` asks it to terminate and reap the process group. Never signal a reused PID from SQLite. Linux pidfds are optional where supported.
   - On graceful `SIGTERM`, `romper-runs.service` stops admitting new work, terminates active worker scopes, snapshots dirty worktrees, marks active runs `interrupted`, emits `run.finished`, and closes SQLite.
   - On startup after crash/`SIGKILL`/restart, startup reconciliation runs BEFORE accepting requests: finds every run in `starting`/`running`/`stopping`, stops its scope unit and confirms `cgroup.events` reports `populated 0` (plus stops any stray `romper-run-*.scope` unit not mapped to an active run), finalizes any run-owned recording and stops any run-owned `:N` display, snapshots any uncommitted worktree delta, transitions `stopping -> stopped` and `starting|running -> interrupted` (`resumable = 1`), and only then restarts the scheduler for `queued` runs.
6. **Idempotency**:
   - `POST /v1/runs` (and CLI/MCP `create` with `idempotency_key`) persists `(actor, key, request_sha256, run_id)` in an `idempotency_keys` table within the same `BEGIN IMMEDIATE` transaction that inserts the run row.
   - Replaying the same `(actor, key)` with identical normalized request payload returns the existing `run_id` and state without creating a second worktree or spawning a second worker.
   - Replaying the same `(actor, key)` with a different payload digest fails with HTTP `409 Conflict` (or non-zero CLI error).
   - `POST /v1/runs/{id}/messages` supports the same optional `Idempotency-Key` scoped to `(actor, run_id, key)`.
7. **Event replay and ordering**:
   - Every normalized event is inserted into SQLite `events(run_id, seq, turn_id, type, created_at, payload_json)` with `PRIMARY KEY(run_id, seq)` where `seq` is strictly monotonic (`1, 2, 3, ...`) per `run_id`, assigned under `BEGIN IMMEDIATE` before broadcasting to in-memory subscribers.
   - REST/MCP cursor pagination (`after_seq`, `limit`) queries `WHERE run_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?` and returns `next_cursor` and `has_more`.
   - Resumable SSE (`GET /v1/runs/{id}/events` with `Last-Event-ID: <seq>`) subscribes a bounded per-connection `asyncio.Queue` FIRST, streams all SQLite rows with `seq > last_seen`, then drains queued live events discarding any `seq <= last_seen` — eliminating both missed events and duplicates across the catch-up boundary. If a slow subscriber overflows its bounded queue, the server closes the SSE stream cleanly so the client reconnects with `Last-Event-ID`.
8. **Least privilege, egress, and credential safety**:
   - Workers run as `romper-run:romper-run` with `setpriv --no-new-privs`, `env -i` (strict allowlist), and `bwrap` mounting only `/usr`, `/lib*`, `/bin`, `/opt/romper/apps` (RO), `/etc/ssl/certs` & resolver files (RO), `/var/lib/romper/runs/<id>/worktree` (RW), ephemeral scratch `/var/lib/romper/runs/<id>/home` + `/tmp` (RW, `tmpfs` or private dir), and staged RO credential files.
   - `/home/romper`, `/etc/romper/`, `/var/lib/romper/runs/repos/`, `/var/lib/romper/runs/runs.sqlite3`, `/var/log/romper/`, `/run/romper-mcp/`, and `/run/romper-runs/` (outside the worker's own staged auth mount) are unmounted and inaccessible.
   - `table inet romper` output chain blocks UID `romper-run` from: (a) all romper loopback ports (already blocked because only `romper` and `romper-tunnel` are allowed), (b) cloud metadata addresses (`169.254.169.254/32` and `fd00:ec2::254/128`, blocking Lightsail/EC2 IMDS), and (c) tailnet CGNAT (`100.64.0.0/10`) so a compromised worker cannot pivot to other tailnet hosts or the MCP/runs Tailscale endpoints.
   - No root worker profile or approval-bypass flags in Slice 3. Adapters must retain their approval boundaries; require an explicit operator decision for actions outside the approved scratch-workspace scope.
   - Outgoing webhooks require `https://` URLs from a configured host allowlist (or explicitly permitted destinations), resolve DNS and reject loopback, link-local, RFC1918, CGNAT/tailnet, and IMDS IPs at socket connect time, disable HTTP redirects, enforce strict connect/read timeouts and exponential backoff with capped retries, and sign payloads (`X-Romper-Timestamp`, `X-Romper-Delivery`, `X-Romper-Signature-256: sha256=<hmac>`) using a root-owned secret in `/etc/romper/secrets/`.

## Phased delivery sequence (all unshipped)

Each sub-slice is a self-contained PR (or small PR pair) that passes strict Red/Green E2E verification and `make check` before the next sub-slice begins.

| Sub-slice | Status | Scope | Primary verification tier |
| --- | --- | --- | --- |
| **3A. Narrow local core (PR 1)** | Unshipped | One trusted scratch repo (allowlisted in config), one Codex-compatible worker (`codex app-server` JSON-RPC stdio), local CLI `create\|list\|show\|stop` with `--local-root`, SQLite WAL store, isolated worktree + immutable snapshot commit (`revision_sha`, `tree_sha`, untracked files), write-before-act audit log. **Zero HTTP/MCP/Tailscale/systemd surface.** | Tier 1 (deterministic Codex JSON-RPC fixture E2E in CI) + optional Tier 2A (`codex` binary) |
| **3B. Sandboxing, scopes, crash recovery & diff/events CLI** | Unshipped | `romper-run` + `bwrap` worker launcher + `remote/apparmor/romper-run-bwrap`, transient `systemd-run --scope` orphan guarantees (`cgroup.events` drain), startup crash/restart reconciliation, local CLI `events` (cursor pagination) and `diff` (pinned `revision_sha` unified diff). | Tier 1 (fixture + real `bwrap` E2E where userns permitted) + Tier 2B (Ubuntu host isolation/restart smoke) |
| **3C. Live steering, queued turns, interrupt, resume & usage** | Unshipped | Multi-turn state machine: `message` (`queue` / `steer`), `steer`, `interrupt`, `resume`; Codex `app-server` mid-turn steer + interrupt + `codex exec --json` / `codex exec resume` fallback; idempotency keys; usage ingestion into `Ledger.ingest("host", ...)` with deterministic `event_id`. | Tier 1 (deterministic multi-turn steering/interrupt/resume fixture E2E) + Tier 2A (opt-in real `codex`) |
| **3D. Tailnet REST, resumable SSE, MCP tools, auth & webhooks** | Unshipped | Repo-scoped token store (`/etc/romper/secrets/runs-tokens/`), `RunsBearerGate` (401/403 enforcement), Starlette+uvicorn REST (`/v1/runs*`, `/v1/agents`) + resumable SSE (`Last-Event-ID`) + Streamable HTTP MCP (`run_create`..`agents_list`), `TailscaleServe` publishing (`/etc/romper/runs-serve.json`, `unix:/run/romper-runs/http.sock`), HMAC-SHA256 outgoing webhooks with SSRF guards and retry backoff. | Tier 1 (real ASGI/loopback HTTP+SSE+MCP+webhook E2E) |
| **3E. Concurrency, all 7 CLIs + generic ACP/CLI & GUI artifacts** | Unshipped | Global and per-agent concurrency scheduler (persistent FIFO queue), adapters for `claude`, `grok`, `agy`, `cursor-agent`, `opencode`, `hermes`, generic ACP, and generic NDJSON CLI, `agents`/`agents_list`/`GET /v1/agents` wired to `romper/signin.py:cli_state`, GUI profile allocating `DisplayManager` `:N` + `Recorder` `.mp4`, bounded `artifacts` listing/fetch. | Tier 1 (per-adapter protocol fixtures + concurrent scheduler E2E) + Tier 2A (opt-in real CLIs) |
| **3F. Host installer, docs & full Level 3 Ubuntu proof** | Unshipped | `10-base.sh` (`romper-run`), `40-firewall.sh` (`ROMPER_RUNS_PORT` + egress guards), `96-runs.sh`, `romper-runs.service`, `lib.sh`, `install.sh`, `uninstall.sh`, `tests/runs_smoke.py`, `ARCHITECTURE.md`, `docs/host.md`, `docs/threat-model.md`, `.agents/skills/verify-romper/features/runs.md`, and complete Level 3 host proof on `HOST`. | Tier 1 (`make check`) + Tier 2B (full Level 3 Ubuntu host proof via `HOST`) |

## Verification strategy and strict Red/Green E2E workflow

### Mandatory Red/Green E2E loop for every sub-slice

Every sub-slice and behavioral increment MUST follow this strict Red/Green sequence with **E2E tests at the real public entry point as the sole test mechanism** (no post-hoc unit tests written after implementation):

1. **Validate missing/failing behavior at the real entry point**: On the clean before commit, invoke the real public boundary (`[mac] uv run --locked romper ...`, REST/SSE HTTP request, or MCP tool call) and observe that the feature is absent or fails as expected.
2. **Write the smallest useful E2E test FIRST**: Add one focused E2E test in `tests/test_runs_*_e2e.py` exercising the real CLI subprocess, real SQLite file, real git repo, real protocol worker subprocess, or real HTTP/SSE/MCP app before modifying any production code.
3. **Run the test on the before commit (Prove Red)**: Execute the new E2E test against the unmodified codebase. Record the exact commit SHA, exact command, non-zero exit code, observed failure output, and root cause.
4. **Implement the smallest fix (Go Green)**: Write only the minimal production code required to satisfy the E2E assertions. Do not expand scope or add extra unit tests after code.
5. **Rerun the exact same test + `make check` (Prove Green)**: Execute the identical E2E command and `make check` (`shell`, `lint`, `test`, `secrets`). Record the new commit SHA, exit code `0`, and observable pass assertions before starting the next increment.

### Execution tiers: CI fixture vs. opt-in real adapters vs. Lightsail Level 3 host proof

| Tier | Where it runs | What it drives | What it proves (and cannot prove) |
| --- | --- | --- | --- |
| **Tier 1: Deterministic Protocol Fixture E2E** (default in `make check` & CI) | Local dev Mac and GitHub-hosted `ubuntu-24.04` (`.github/workflows/check.yml`), **zero vendor login or internet** | Real `romper` CLI subprocess, real git repos/worktrees, real SQLite WAL DB, real `0600` audit JSONL, real HTTP/SSE/MCP server, and real child subprocess fixtures speaking the exact wire protocol (`codex app-server` JSON-RPC stdio, ACP stdio, NDJSON streams). | Exercises the covered Romper public CLI/REST/SSE/MCP contracts, state machine transitions, concurrency queueing, idempotency, cursor/SSE replay, HMAC signatures, worktree snapshots, and crash recovery deterministically on every PR. **Cannot prove** live vendor CLI flag/protocol drift, Ubuntu 24.04 AppArmor+`bwrap` userns, `systemd-run --scope`, `inet romper` nftables, Tailscale Serve, or `host-diff.sh`. |
| **Tier 2A: Opt-in Real Adapter Smoke** (explicit operator opt-in) | Operator's Mac or Ubuntu host with signed-in catalog CLIs; **never enabled by default in `make check`** | Drives the pinned catalog binary (starting with `codex 0.163.0` from `catalog/codex.toml`, then remaining CLIs in 3E) against an isolated scratch git repo when explicitly enabled (e.g., proposed `ROMPER_RUNS_REAL_ADAPTER=codex`). | Proves real wire-protocol compatibility between each pinned CLI and its adapter. If a real CLI emits a different frame or flag than the Tier 1 fixture, update the fixture + E2E test first (Red), then fix the adapter (Green). |
| **Tier 2B: Isolated Lightsail Ubuntu 24.04 Host Proof (Level 3)** | Operator's isolated Ubuntu 24.04 x86_64 host accessed through the operator's authorized SSH alias (written as `HOST` in tracked docs), wrapped in [host-session.md](../../.agents/skills/verify-romper/references/host-session.md) | Deploys checkout via `[mac] ./setup HOST`, runs proposed `[mac] uv run --locked python tests/runs_smoke.py HOST --out "$proof/runs"` over Tailscale + independent SSH readbacks, and finishes with `remote/host-diff.sh compare` + `compare_serve` + `without_serve_sockets`. | Exercises Slice 3 host acceptance criteria end-to-end: real `romper-runs.service`, `romper-run` + `bwrap` + `romper-run-bwrap` AppArmor isolation, denied reads of `/home/romper` & `/etc/romper/secrets/` & IMDS, Tailscale Serve ETag ownership, dual MCP + HTTP/SSE drivers, concurrent isolated worktrees/displays, live steer/interrupt/queue + final diff with untracked files & `revision_sha`, `Idempotency-Key` dedup, mid-run `systemctl restart romper-runs.service` recovery + zero-orphan cgroup check + resume, and 401/403 token/repo refusals. Missing host/credentials/sign-in is reported **BLOCKED** — never substituted with a fixture. |

### Sanitized PR proof and artifact rules

Follow [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and `AGENTS.md` (`proof-home: pr-comment`):

- Store raw transcripts, SQLite readbacks, and `host-diff.sh` snapshots only in a private, gitignored `.proof/<run>/` directory (`umask 077`, mode `0700`). Never commit proof artifacts.
- Post one sanitized verification comment on the PR containing:
  - **Commit IDs**: before SHA (Red), after SHA (Green), and final PR head SHA.
  - **Red/Green log per increment**: exact command, exit code, observed failure (Red) and observed pass (Green) with root cause.
  - **Level 1 (`make check`)**: exact command, exit code `0`, and complete sanitized summary (verifying zero unintended skips).
  - **Level 3 (`HOST`, when applicable to the sub-slice)**: deployed revision + file-hash readback, exact sanitized commands and exit codes, independent SSH readbacks (worktree SHAs, audit permissions/redaction, zero orphan scopes, sandbox refusal checks, Serve JSON verdict, `host-diff.sh compare` verdict), cleanup confirmation, and `PASS` / `FAIL` / `BLOCKED` / `INCONCLUSIVE` verdict.
- **Strict redaction**: Replace all private connection details with `HOST`, `HOSTNAME`, `TAILNET_HOST`, `TOPIC`, `example.com`, and `you@example.com`. Never include bearer tokens, HMAC keys, OAuth files, raw `romper.toml`, raw `/etc/romper/secrets/*`, personal emails, or real IP addresses/hostnames.

## First PR checklist (Sub-slice 3A — narrow local core, unshipped)

Sub-slice 3A proves the core run engine locally with **one trusted scratch repository, one Codex-compatible JSON-RPC stdio worker integration, one local `create|list|show|stop` CLI flow, SQLite WAL persistence, isolated git worktree + immutable snapshot, and write-before-act audit** — with **zero** HTTP, MCP, Tailscale, systemd, webhook, or multi-adapter code.

**Hard stop for 3A:** Keep it local and fixture-backed by default, on one approved scratch repository. The test must demonstrate that non-blocking `create` returns while its supervisor stays alive, that a separate CLI can stop its worker and child, and that the source checkout is untouched. Defer credential staging, real vendor access, network surfaces, and host deployment until their separate verification gates. Do not report POSIX process-group cleanup as production sandbox containment.

### Proposed file inventory for PR 1 (all unshipped)

| Path (proposed) | Responsibility |
| --- | --- |
| `romper/commands/run.py` | Registers `[host] romper run create\|list\|show\|stop` with `--config`, `--local-root`, and `--json`; auto-discovered by `romper/cli.py`. |
| `romper/runs/__init__.py` | Package exports and `RunError` exception hierarchy. |
| `romper/runs/store.py` | SQLite WAL schema (`runs`, `turns`, `events`, `idempotency_keys`), `BEGIN IMMEDIATE` transitions, monotonic `seq`, and single-active-turn index. |
| `romper/runs/worktree.py` | Bare-repo cache refresh (`repos/<slug>.git`), isolated per-run `--no-hardlinks` worktree creation (`<id>/worktree`) with `origin` stripped and `core.hooksPath=/dev/null`, and immutable snapshot commits (capturing untracked files) returning `(revision_sha, tree_sha)`. |
| `romper/runs/audit.py` | Standalone write-before-act `RunsAudit` (`0600`, `O_NOFOLLOW`, `flock`, `fsync`, 10 MiB rotation, SHA256+length prompt redaction). |
| `romper/runs/adapters/base.py` & `codex.py` | Minimal `WorkerAdapter` interface and Codex-compatible JSON-RPC stdio driver (`codex app-server` handshake, turn start, normalized event stream, graceful stop). |
| `romper/runs/manager.py` | Local `RunManager` orchestrating `create`, `list`, `show`, `stop`, audit-before-act, isolated process-group worker lifecycle through a persistent local supervisor, and snapshot-before-settle. |
| `tests/fixtures/runs/codex_app_server_fixture.py` | Deterministic Python subprocess speaking `codex app-server` JSON-RPC 2.0 over stdio: supports normal completion (creating a tracked edit + new untracked file in the worktree) and a long-running hold mode (for `stop` and orphan-cleanup verification). |
| `tests/test_runs_core_e2e.py` | Sole test suite for PR 1: end-to-end subprocess CLI tests covering every observable invariant below. |

### Proposed CLI contract for PR 1 (`[host] romper run ...`, unshipped)

- `[host] romper run create --repo SLUG --agent codex --prompt TEXT [--idempotency-key KEY] [--wait] [--config FILE] [--local-root DIR] [--json]`
- `[host] romper run list [--repo SLUG] [--state STATE] [--config FILE] [--local-root DIR] [--json]`
- `[host] romper run show RUN_ID [--config FILE] [--local-root DIR] [--json]`
- `[host] romper run stop RUN_ID [--config FILE] [--local-root DIR] [--json]`

*(In `--local-root DIR` mode, just like `romper/commands/backup.py`, no `sudo` is invoked and all state lives under `DIR/{state/runs.sqlite3,state/repos/,state/worktrees/,logs/runs-audit.jsonl}`.)*

### Step-by-step Red/Green checklist for PR 1

1. **Branch and baseline check**
   - [ ] Cut branch `feat/runs-core` from `main` (per [CONTRIBUTING.md](../../CONTRIBUTING.md)).
   - [ ] Record baseline head SHA (`git rev-parse HEAD`) and run `[mac] make check` to confirm a clean green baseline.
   - [ ] Validate missing entry point at the real CLI:
     ```sh
     # [mac] baseline check (expected exit code 2: invalid choice 'run')
     uv run --locked romper run --help
     ```
     Record exit code (`2`) and stderr showing `run` is not registered.

2. **Increment 1 — Reject unapproved repositories before touching state (Red -> Green)**
   - [ ] **Write E2E test first** in `tests/test_runs_core_e2e.py` (proposed: `test_create_rejects_unapproved_repo`): initializes a real temporary scratch git repo and a `--local-root` config allowing only `scratch`, invokes `romper run create --repo forbidden --agent codex --prompt "test" --local-root ... --json`.
   - [ ] **Prove Red** (before code):
     ```sh
     # [mac] proposed command — expected FAIL on before commit
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_create_rejects_unapproved_repo
     ```
     Record commit SHA, non-zero exit code, and cause (`romper run` subcommand missing).
   - [ ] **Implement minimal fix**: add `romper/commands/run.py`, config allowlist parsing for `[runs.repos.<slug>]`, `romper/runs/audit.py`, and fail-closed repo check.
   - [ ] **Prove Green**: rerun the exact command above; assert exit code `0` on pytest, CLI returned non-zero exit code with structured refusal, zero worktrees created, and audit log written (`mode 0600`) without raw prompt text.

3. **Increment 2 — Isolated worktree, Codex JSON-RPC fixture run, SQLite persistence, immutable snapshot, `list` & `show` (Red -> Green)**
   - [ ] **Write E2E test first** in `tests/test_runs_core_e2e.py` (proposed: `test_create_list_show_completes_with_isolated_worktree_and_snapshot`) plus `tests/fixtures/runs/codex_app_server_fixture.py`:
     - Seeds a real scratch git repo with an initial commit (`base_sha`) and configures the Codex worker command in `--local-root` config to launch the deterministic JSON-RPC fixture subprocess.
     - Runs `romper run create --repo scratch --agent codex --prompt "SECRET-PROMPT-MARKER" --wait --local-root ... --json`, then `romper run list --local-root ... --json` and `romper run show <run_id> --local-root ... --json`.
     - **Observable assertions**:
       - `create` exits `0`, returns `run_id`, `state == "completed"`, `worktree` under `<local-root>/state/worktrees/<run_id>/worktree`, and non-empty 40-hex `revision_sha` and `tree_sha`.
       - Source scratch repo `HEAD` is unchanged (`base_sha`), working tree is clean, and no new branch or remote push occurred.
       - Inside the run's isolated worktree, `git rev-parse HEAD` equals `revision_sha`, `git rev-parse HEAD^{tree}` equals `tree_sha`, `git status --porcelain` is clean (untracked file created by the fixture was captured in the snapshot commit), and `git diff-tree --no-commit-id --name-only -r <base_sha> <revision_sha>` lists both the modified tracked file and the newly created untracked file.
       - `list` includes `<run_id>` with `state == "completed"`; `show` matches `revision_sha`, `tree_sha`, and persisted canonical events (`run.queued`, `run.started`, `message.user`, `message.assistant`, `file.changed`, `run.finished`) in strictly increasing `seq` order (`1..N`).
       - `runs-audit.jsonl` has mode `0600`, records the `create` action before the run's `started_at` timestamp, contains `length` and `sha256` for the prompt, and NEVER contains the literal string `SECRET-PROMPT-MARKER`.
       - Re-invoking `create` with the same `--idempotency-key` and same prompt returns the exact same `run_id` without creating a second worktree; same key with a different prompt fails with a conflict error.
   - [ ] **Prove Red** (before code):
     ```sh
     # [mac] proposed command — expected FAIL before store/worktree/adapter exist
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_create_list_show_completes_with_isolated_worktree_and_snapshot
     ```
     Record failure output and cause.
   - [ ] **Implement minimal fix**: add `romper/runs/store.py`, `romper/runs/worktree.py`, `romper/runs/adapters/{base,codex}.py`, and `romper/runs/manager.py` (`create`, `list`, `show`).
   - [ ] **Prove Green**: rerun the exact same pytest command and confirm exit code `0`.

4. **Increment 3 — Clean `stop` of an active run with zero orphan processes and partial diff snapshot (Red -> Green)**
   - [ ] **Write E2E test first** in `tests/test_runs_core_e2e.py` (proposed: `test_stop_terminates_worker_tree_and_preserves_partial_snapshot`):
     - Launches the Codex JSON-RPC fixture in hold mode (writes a partial file + spawns a background child process in its process group, records both PIDs to a marker file inside the worktree, then waits).
     - Starts `romper run create --repo scratch --agent codex --prompt "hold" --local-root ... --json` (non-blocking), polls `romper run show` until `state == "running"` and the fixture signals readiness, then runs `romper run stop <run_id> --local-root ... --json`.
     - **Observable assertions**:
       - `stop` exits `0` and returns `state == "stopped"`.
       - Both the worker PID and its spawned child PID have exited (zero surviving processes in the process group).
       - `show` returns `state == "stopped"` with a pinned `revision_sha` and `tree_sha` capturing the partial untracked file written before `stop`, and `run.finished` (`status: "stopped"`) is the last monotonic event in SQLite.
       - Calling `romper run stop <run_id>` a second time is idempotent (`exit 0`, state stays `stopped`, `revision_sha` unchanged).
   - [ ] **Prove Red** (before code):
     ```sh
     # [mac] proposed command — expected FAIL before stop lifecycle is implemented
     uv run --locked pytest tests/test_runs_core_e2e.py -k test_stop_terminates_worker_tree_and_preserves_partial_snapshot
     ```
     Record failure output and cause.
   - [ ] **Implement minimal fix**: add `RunManager.stop` through the owned local supervisor, with process-group termination (`SIGTERM` -> bounded wait -> `SIGKILL` + reap), partial worktree snapshot, and terminal SQLite update.
   - [ ] **Prove Green**: rerun the exact same pytest command and confirm exit code `0`.

5. **PR 1 stop gate and proof submission**
   - [ ] Confirm PR 1 contains **no** HTTP/SSE/MCP routes, no Tailscale Serve mutations, no `romper-runs.service` or `remote/install.d/` edits, no other adapters, and no post-hoc unit tests.
   - [ ] Run the full repository gate into private `.proof/`:
     ```sh
     # [mac]
     umask 077
     mkdir -p .proof
     chmod 700 .proof
     set -o pipefail
     make check 2>&1 | tee .proof/make-check.log
     ```
     Require exit code `0` (ShellCheck, Ruff lint, Ruff format, pytest with zero unintended skips, and full-history `gitleaks`).
   - [ ] Post the sanitized PR comment (per [verify-romper](../../.agents/skills/verify-romper/SKILL.md)) containing: before/after/head commit SHAs, all three Red -> Green E2E command transcripts with exit codes and root causes, complete sanitized `make check` output, and an explicit note that Level 3 host proof is deferred until host-side sub-slices (3B/3F) land.

## Host acceptance gate (Sub-slice 3F, unshipped)

When Sub-slices 3A–3F are complete, run full Level 1 + Level 3 verification per [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and [host-session.md](../../.agents/skills/verify-romper/references/host-session.md) on the isolated Ubuntu 24.04 x86_64 host (`HOST`):

1. Deploy the final checkout with `[mac] ./setup HOST` inside a `host-session.md` wrapper and verify installed code hashes against the checkout SHA.
2. Drive `romper-runs.service` over Tailscale using two independent clients — an MCP client and an HTTP/SSE coordinator (proposed: `[mac] uv run --locked python tests/runs_smoke.py HOST --out "$proof/runs"`) — launching concurrent runs in an approved scratch repo across installed worker adapters, reconnecting with `Last-Event-ID` and event cursors, and verifying isolated worktrees and displays.
3. Exercise live steering (`delivery: "steer"`), `interrupt`, and a queued follow-up turn (`delivery: "queue"`) modifying the existing diff; confirm the final diff includes newly created untracked files and a pinned `revision_sha` / `tree_sha`, with zero remote branch pushes.
4. Replay `POST /v1/runs` with the same `Idempotency-Key` and confirm exactly one worker executes; restart `romper-runs.service` mid-run and confirm the interrupted run marks `interrupted`, leaves zero surviving `romper-run-*.scope` processes, preserves its worktree snapshot, and resumes cleanly.
5. Verify that unapproved repos, revoked tokens, and `mcp`/`mcp:exec`/`usage-sync` tokens receive HTTP `401` or `403`, and confirm from inside a sandboxed `romper-run` worker that `/home/romper`, `/etc/romper/secrets/`, romper loopback ports, and cloud metadata (`169.254.169.254`) are denied.
6. Complete host cleanup and verify `remote/host-diff.sh compare` together with the separate Serve JSON check (`compare_serve` + `without_serve_sockets` for `unix:/run/romper-runs/http.sock`), then post the sanitized readbacks and host diff in the pull request comment.

# Cloud-agent run manager and live steering

This slice builds a self-hosted cloud-agent run manager modeled on how coordinator bots such as Grok Bot drive Cursor Cloud Agents. Any MCP client or HTTP coordinator on your tailnet can start coding runs on any installed agent CLI, stream ordered events, steer a running turn, queue follow-up turns, run jobs concurrently in isolated checkouts, and inspect the resulting diff and artifacts. This slice covers the run execution and steering scope of [#13](https://github.com/aduthekaddu/romper/issues/13).

## Build the run service and worker adapters

- Run a dedicated service, `romper-runs.service`, backed by SQLite at `/var/lib/romper/runs/runs.sqlite3` and an append-only audit log at `/var/log/romper/runs-audit.jsonl` (root-owned, mode `0600`, write-before-act). Publish it over Tailscale Serve on its own recorded HTTPS port and Unix socket, and expose host operations through `[host] sudo romper run create|list|show|message|steer|interrupt|stop|resume|events|diff|artifacts|agents`.
- Expose the same run state machine through two interfaces gated by revocable, repo-scoped bearer tokens (`runs:read`, `runs:create`, `runs:steer`, `runs:stop`, `runs:publish`):
  - **MCP tools**: `run_create`, `run_list`, `run_get`, `run_message`, `run_steer`, `run_interrupt`, `run_stop`, `run_resume`, `run_events`, `run_diff`, `run_artifacts`, and `agents_list`.
  - **REST, SSE, and signed webhooks**: `POST /v1/runs` (with `Idempotency-Key`), `GET /v1/runs`, `GET /v1/runs/{id}`, `POST /v1/runs/{id}/messages` (`delivery: "queue"` or `"steer"`), `POST /v1/runs/{id}/interrupt`, `POST /v1/runs/{id}/stop`, `POST /v1/runs/{id}/resume`, `GET /v1/runs/{id}/events` (resumable SSE with `Last-Event-ID`), `GET /v1/runs/{id}/diff`, `GET /v1/runs/{id}/artifacts`, `GET /v1/agents`, and HMAC-SHA256 signed outgoing webhooks with retry backoff.
- Ship worker adapters in `romper/runs/adapters/` that normalize vendor output into one event stream (`run.queued`, `run.started`, `message.user`, `message.assistant`, `tool.started`, `tool.finished`, `command.output`, `file.changed`, `approval.requested`, `artifact.created`, `usage.updated`, `run.finished`):
  - **Codex (`codex`)**: `codex app-server` over JSON-RPC stdio for live turn steering and interrupts, with `codex exec --json` and `codex exec resume` as fallback. See the [non-interactive Codex docs](https://developers.openai.com/codex/noninteractive).
  - **Claude Code (`claude`)**: `claude -p --output-format stream-json --input-format stream-json --resume <session-id>`.
  - **Grok Build (`grok`)**: `grok agent stdio` (Agent Client Protocol) and `grok -p --output-format streaming-json --session-id <id> --resume <id> --always-approve`.
  - **Antigravity (`agy`)**: `agy acp` (ACP stdio) and `agy -p --output-format stream-json --input-format stream-json --conversation <id>`.
  - **Cursor CLI (`cursor-agent`)**: `cursor-agent -p --output-format stream-json --stream-partial-output --resume <chatId> -f`.
  - **OpenCode (`opencode`)**: `opencode serve` and `opencode run --format json --session <id> --auto`.
  - **Hermes Agent (`hermes`)**: `hermes chat -q <prompt> --format stream-json --resume <id> --yolo`.
  - **Generic ACP and CLI adapters**: configurable command templates speaking the [Agent Client Protocol](https://agentclientprotocol.com/protocol/v1/session-setup) or newline-delimited JSON so new agents work without code changes.
- Support concurrent runs up to configured global and per-agent limits. Isolate each run in its own git worktree (`/var/lib/romper/runs/<id>/worktree`) from a bare repo cache on the host. Run each worker as a dedicated non-root `romper-run` user inside a bubblewrap (`bwrap`) or Docker sandbox that binds only the run's worktree read-write and mounts the chosen agent's sign-in files read-only. Never expose `/home/romper`, `/etc/romper/secrets/`, or `agent_root` privileges to a worker unless a profile explicitly enables root and the token holds `runs:root`.
- When a run requests a GUI profile, allocate an isolated `Xvfb :N` display and start an `ffmpeg` session recording from Slice 2, saving screenshots and the recording as run artifacts.
- Whenever a turn finishes, stops, or is interrupted, snapshot the worktree (including untracked files) into an immutable git commit and tree SHA inside the run repository. Return that revision SHA with `run_diff` and `GET /v1/runs/{id}/diff`. Record token usage from each run into `/var/lib/romper/usage/usage.sqlite3`.
- Update `ARCHITECTURE.md`, `docs/host.md`, and `docs/threat-model.md` with the run service, sandbox boundary, and token scopes.

## Prove multi-client and multi-worker runs

1. Cover the run state machine, idempotency keys, cursor pagination, SSE resumption, webhook HMAC signatures, worktree snapshotting with untracked files, and adapter event normalization in local pytest suites.
2. On the Ubuntu host, use two independent drivers over Tailscale: an MCP client and an HTTP/SSE coordinator client. Launch concurrent runs in an approved scratch repo across each installed worker adapter, reconnect with `Last-Event-ID` or event cursors, and verify that concurrent runs do not share worktrees or displays.
3. Steer an active turn with `delivery: "steer"`, interrupt a turn, and send a queued follow-up turn (`delivery: "queue"`) that modifies the existing diff. Fetch the final diff and confirm it includes newly created files and a pinned revision SHA.
4. Retry a start call with the same `Idempotency-Key` or request ID and confirm one worker runs. Restart `romper-runs.service` mid-run and verify that the interrupted run marks its state cleanly, kills child processes, preserves its worktree diff, and can be resumed.
5. Verify that unapproved repos, revoked tokens, and desktop or usage tokens are rejected with HTTP 401 or 403, and that the worker sandbox cannot read `/home/romper` or `/etc/romper/secrets/`.

Follow [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and post the sanitized readbacks and host diff in the pull request comment.

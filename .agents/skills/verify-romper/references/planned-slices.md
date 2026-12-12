# Proof for v1 slices 5-8 and v2 slices 1-5

Start the [host session](host-session.md) before setup or any host change. Keep private values in local evidence. Use `HOST`, `HOSTNAME`, `TAILNET_HOST`, `example.com`, and `TOPIC` in the pull request comment.

## v1 slice 5, computer-use MCP

Implemented. Use the [MCP recipe](../features/mcp.md) and `tests/mcp_smoke.py`.

## v1 slice 6, usage ledger and Mac sync

Implemented. Use the [usage recipe](../features/usage.md), `tests/usage_smoke.py`, and `tests/usage_parity.py`. A local smoke pass cannot establish live Access, Tailscale, firewall, or real-record parity.

## v1 slice 7, wall and notifications

Implemented. Use the [wall recipe](../features/wall.md), `tests/wall_smoke.py`, and the fixtures in `tests/fixtures/notify/`.

## v1 slice 8, WebRTC fast lane

Read the [fast lane guide](../../../../docs/fast-lane.md). The [build brief](../../../../docs/archive/slice-8-brief.md) records the original test and implementation gate.

The previous trial was rejected. On an existing deployment, run `[host] sudo romper fast-lane status --json` privately and check the stream, proxy, and socket units. If the trial is off, record that video and input require an opt-in deployment. Use the steps below for a new performance trial.

1. Acquire exclusive use of the desktop. Confirm the Mac and host are on the tailnet and that the Mac has Chrome. Save the initial screen size and Serve JSON privately. Record the CPU budget before you run the probe.
2. Set `fast_lane.enabled` in the trial configuration. Run `[mac] ./setup HOST` inside the host session. Compare the installed command and unit with this checkout. Run `[host] sudo romper fast-lane start` and `[host] sudo romper fast-lane status --json`. Keep the endpoint private.
3. Run the probe from the Mac.

   ```sh
   # [mac]
   uv run --locked --group smoke python -m romper.bench.stream_probe --help
   probe_rc=0
   uv run --locked --group smoke python -m romper.bench.stream_probe HOST \
     --websocket-url https://HOSTNAME/ --webrtc-url https://TAILNET_HOST:8444/ \
     --cpu-budget PERCENT --out "$proof/fast-lane" || probe_rc=$?
   printf 'Probe exit %s\n' "$probe_rc"
   ```

   Use the CPU budget you recorded. For the Cloudflare URL, pass an existing private Playwright login state with `--storage-state FILE`. If you use the SSH relay from `tests/stream_smoke.py`, pass its loopback URL and record the route. The probe requires direct UDP video from the host's Tailscale address on its configured media port. It runs five alternating 60-second trials per lane by default. Check observed frames, delivered input, resolution, delay, and CPU. Exit 1 records a measured rejection. Exit 2 records an inconclusive run. Finish cleanup for either result. Inspect both synthetic screenshots before posting them.
4. With both lanes open, verify that the main lane can resize the shared display and the fast lane cannot. Send input to the same synthetic window from each lane. Check clipboard behavior with synthetic content. If clipboard conflicts, disable fast-lane clipboard sync and repeat the check.
5. Capture the running host snapshot and Serve JSON. Require one added HTTPS port with the exact root-private Unix target from the ownership record. Use the [host session's separate Serve comparison](host-session.md) to check the frontend sockets and the rest of the host. Retain the raw comparator failure on the changed Serve line.
6. Use the probe verdict. Both gains must exceed the observed run-to-run variation and fit the CPU budget. Record the results in the fast lane guide. Stop a lane started for the trial with `[host] sudo romper fast-lane stop` unless you asked to keep it and it passed. After stopping it, check that the socket and stream are inactive and that Serve JSON matches the before state.
7. Restore the original screen size. Close the test windows and connections. Finish the host session even when the trial fails. Report missing prerequisites as **BLOCKED** and partial proof as **INCONCLUSIVE**.

## v2 slice 1, multi-agent catalog, sign-in checks, and hooks

Read the [slice 1 brief](../../../../docs/slices/v2-01-agents.md). When implemented, promote its Level 3 steps into [apps.md](../features/apps.md), [wall.md](../features/wall.md), and [usage.md](../features/usage.md).

- `[host] sudo romper apps list --json --verify` verifies pinned `agy` and `cursor-agent` installations, and `[host] romper apps list --json` reports `signed in`, `needs sign-in`, or `unknown` across `claude`, `codex`, `grok`, `opencode`, `hermes`, `cursor-agent`, and `agy`.
- `[host] romper notify hook AGENT` accepts `permission`, `idle`, `turn-done`, and `failed` payloads for `claude`, `codex`, `grok`, `opencode`, `hermes`, `cursor-agent`, `agy`, and `custom`, and `[host] sudo romper notify recent --since 10m --json` reads back the expected push titles.
- `[host] romper usage refresh` and `[mac] uv run --locked romper sync` collect and attribute records across all catalog CLI agents.

## v2 slice 2, human desktop MCP, per-agent displays, and session recording

Read the [slice 2 brief](../../../../docs/slices/v2-02-desktop.md) and the [desktop proof recipe](../features/mcp.md#v2-desktop-displays-and-recordings).

- `[mac] uv run --locked --group smoke python tests/mcp_smoke.py HOST --desktop --out "$proof/mcp"` exercises `a11y_tree`, `a11y_action`, `move`, `double_click`, `triple_click`, `drag`, `windows`, `clipboard`, `display_create`, `display_list`, `display_stop`, `record_start`, `record_stop`, and `record_list`, alongside `[host] sudo romper display start|stop|list|status` and `[host] sudo romper record start|stop|list`.
- Two concurrent agent sessions on separate displays (`:77` and `:78`) act simultaneously without cross-display window, pointer, or clipboard interference.
- `exec` is refused with HTTP 403 or a tool refusal unless the token carries `mcp:exec`, and the command length, UTF-8 SHA256, working directory, and token name are written to `/var/log/romper/mcp-audit.jsonl` before execution.
- Recorded `.mp4` files under `/var/lib/romper/recordings/` validate via `ffprobe` and play back through `romper-web`.

## v2 slice 3, cloud-agent run manager and live steering

Read the [slice 3 brief](../../../../docs/slices/v2-03-runs.md). When implemented, add a dedicated `features/runs.md` recipe.

- For Slice 3C, run the fixture suite and `tests/test_runs_codex_adapter_e2e.py` with bubblewrap and the egress helper. The latter uses the pinned stand-in for Codex. On the host, check `[host] sudo romper run agents --json` for `ready`, then run the real create and resume scenarios before spending any more model turns.
- `[host] sudo romper run create`, `list`, `show`, `message`, `steer`, `interrupt`, `stop`, `resume`, `events`, `diff`, `artifacts`, and `agents` work end-to-end across the built-in worker adapters (`codex`, `claude`, `grok`, `agy`, `cursor-agent`, `opencode`, `hermes`) and the generic ACP and CLI adapters.
- Both MCP run tools (`run_create`, `run_list`, `run_get`, `run_message`, `run_steer`, `run_interrupt`, `run_stop`, `run_resume`, `run_events`, `run_diff`, `run_artifacts`, `agents_list`) and REST endpoints (`POST /v1/runs`, `GET /v1/runs`, `GET /v1/runs/{id}`, `POST /v1/runs/{id}/messages`, `POST /v1/runs/{id}/interrupt`, `POST /v1/runs/{id}/stop`, `POST /v1/runs/{id}/resume`, `GET /v1/runs/{id}/events`, `GET /v1/runs/{id}/diff`, `GET /v1/runs/{id}/artifacts`, `GET /v1/agents`, and HMAC-SHA256 signed outgoing webhooks) drive the same `romper-runs.service` daemon.
- Concurrent runs in the same repository execute in isolated worktrees and `romper-run` sandboxes without reading `/etc/romper/secrets/` or `/home/romper` outside their worktree and read-only auth bind mounts.

## v2 slice 4, draft pull request publisher and bot triggers

Read the [slice 4 brief](../../../../docs/slices/v2-04-publish.md). When implemented, extend `features/runs.md` with the publish and trigger steps.

- `[host] sudo romper run publish RUN_ID`, the `run_publish` MCP tool, and `POST /v1/runs/{id}/pr` push `romper/<run-id>` and open or reconcile one draft pull request bound to the reviewed run revision SHA.
- Retrying after a simulated interruption after branch push or pull request creation reconciles idempotently without creating duplicate branches or pull requests, and refuses to overwrite a remote branch modified outside the publisher.
- `[host] sudo romper triggers serve` verifies inbound webhook HMAC signatures before starting a run with a dedicated `runs:create` token.

## v2 slice 5, operational alerts, persistent backup status, and web wall

Read the [slice 5 brief](../../../../docs/slices/v2-05-alerts.md). When implemented, promote its Level 3 steps into [backup.md](../features/backup.md) and [wall.md](../features/wall.md).

- `/var/lib/romper/status/backup.json` and `/var/lib/romper/status/restore-check.json` persist across `systemctl clean --what=state` and reboot while `/var/lib/romper/backup/` remains `root:root` `0700`.
- `OnFailure=romper-notify-failure@%n.service` (`[host] romper notify failure UNIT`) and quota thresholds (`[notify] quota_thresholds = [80, 95]` checked after `[host] romper usage refresh`) deliver rate-limited ntfy pushes without leaking secrets, repository URLs, or journal text.
- `tests/usage_ui_smoke.py` and `tests/wall_smoke.py` verify `romper/web/theme.css` across `/romper/`, `/romper/usage`, and `/romper/runs`, plus active runs, per-agent displays, and playable `.mp4` recordings on `/romper/`.

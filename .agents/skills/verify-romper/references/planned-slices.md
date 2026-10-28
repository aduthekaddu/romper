# Proof requirements for unimplemented slices

Slices 5 through 8 are specified in [docs/plan.md](../../../../docs/plan.md), but their command modules and drive scripts are absent in this checkout. Do not invent invocations, endpoints, flags, or a replacement CLI. These recipes stop at the implementation gate. After implementation, replace each gate with the new command's real help-derived steps before claiming its Level 3 proof is runnable.

For every slice, start the [host session](host-session.md) first. Run its gate on the Mac. A missing file means report **BLOCKED**, finish the host session, and stop that recipe. Files appearing later are a reason to read their implementation and help, not permission to guess their invocation.

## Slice 5, computer-use MCP

```sh
# [mac]
test -f romper/commands/mcp.py && test -f romper/mcp/server.py && test -f romper/mcp/tokens.py
```

After the gate can pass, the required proof sequence is as follows.

1. `[host]` Add a dedicated proof client with the implemented `romper token add` command. Deliver its bearer token through a private channel, never arguments, output capture, or URLs.
2. `[mac]` Through the real MCP client over Tailscale, call `launch_app` for `chrome`, call `key` with Ctrl+L, call `type` with the synthetic marker `romper-audit-redaction-proof`, then call `screenshot`. Verify the marker reached Chrome's address bar, clear it with Ctrl+A and Backspace, and do not press Enter. Preserve a sanitized Chrome image with the address bar redacted and all action results.
3. `[host]` Read the window independently with `sudo -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xdotool search --name Chrome`. Inspect `/var/log/romper/mcp-audit.jsonl` privately. Require all calls attributed to the proof token name, the raw marker is absent, and the type call records only its length and SHA256.
4. `[host]` Revoke only the proof token through the implemented revoke command. `[mac]` Repeat a request and require HTTP 401 on the next request.
5. `[mac]` Test the configured endpoint on the public host and through `https://HOSTNAME`. Require it unreachable as an MCP endpoint. `[host]` Require a nobody-account loopback request refused while the romper account succeeds.
6. Capture Tailscale serve before and after privately. Require only the precise romper-owned entry added, with all preexisting entries unchanged. Apply the host session's separate serve comparison because the current comparator rejects serve changes.
7. Revoke the run-created token, close its client, and finish the host session. Pass requires all readbacks, isolation checks, audit checks, and both host comparisons. No usable client or token path means BLOCKED.

## Slice 6, usage ledger and Mac sync

```sh
# [mac]
test -f romper/commands/usage.py && test -f romper/commands/sync.py && test -f romper/web/server.py
```

After the gate can pass, the required proof sequence is as follows.

1. Run `make check` including parser fixtures. `[host]` Compare one day of Claude and Codex token totals with `npx ccusage daily --json` and `npx @ccusage/codex daily --json`. Capture personal transcripts privately. Require exact token counts. Price both totals through the same pinned price table before comparing cost.
2. `[mac]` Run `curl -sI https://HOSTNAME/romper/usage` privately. Require an Access login redirect. In the authenticated page exercise hour, day, and month views and agent, model, and machine splits. Unknown quotas must remain `unknown`.
3. `[mac]` Before sync, privately snapshot `launchctl list`, the contents and names under `~/Library/LaunchAgents`, and `crontab -l`. Distinguish an absent crontab from another error.
4. `[mac]` Run the implemented `romper sync` with a private usage-sync token. `[host]` Read the Mac's rows back through the actual usage API. Compare returned counts and machine scope with the sync result.
5. `[mac]` Repeat the schedule snapshots. Require no new or modified Mac job, LaunchAgent, or crontab. Finish the host session. Pass requires parser coverage, exact live totals, priced cost comparison, Access protection, API readback, and both host and Mac comparisons.

## Slice 7, wall and notifications

```sh
# [mac]
test -f tests/wall_smoke.py && test -f romper/web/routes_wall.py && test -f remote/hooks/claude-notify.py && test -f remote/hooks/codex-notify.py
```

After the gate can pass, the required proof sequence is as follows.

1. `[mac]` Run `curl -sI https://HOSTNAME/romper/` privately and require an Access redirect.
2. `[mac]` Read `tests/wall_smoke.py --help` through uv and invoke its actual interface through an account-aware SSH relay. Require the thumbnail timestamp to advance between two reads and the desktop link to open the same desktop. Capture sanitized wall screenshots and both timestamps.
3. `[host]` Invoke the Claude hook through its implemented interface with a synthetic waiting event. `[mac]` Read the message back from the configured ntfy topic's JSON endpoint privately. Require the correct event and desktop link. Treat topic names and access tokens as private. If the Codex hook changes, exercise that entry point too.
4. Remove only run-created hook fixtures and proof client state. Finish the host session. Pass requires Access protection, live thumbnail changes, navigation, notification readback, and host comparison. Do not use a public topic as a stand-in.

## Slice 8, WebRTC fast lane

```sh
# [mac]
test -f romper/commands/fast_lane.py && test -f romper/bench/stream_probe.py && test -f docs/fast-lane.md
```

After the gate can pass, the required proof sequence is as follows.

1. `[mac]` Read the existing probe's help and the project's performance measurement instructions. Set the host CPU budget before running it. Do not choose a budget after seeing results.
2. `[mac]` Drive both lanes through the probe for the same scripted 60-second scene, with the same machine, viewport, input, and observation method. Record frame rate, input-to-display delay, and host CPU for each lane. Confirm actual frames and input work occurred and explain what limits each measurement.
3. `[host]` Require both lanes on the same desktop and only the main lane capable of resizing it. Exercise simultaneous input and clipboard behavior. If a conflict exists, verify the specified view-and-input-only fallback with clipboard sync off.
4. Keep the fast lane only when it improves both frame rate and delay within the predeclared CPU budget. Put the measured table in `docs/fast-lane.md`, with private values replaced by the approved placeholders.
5. Compare Tailscale serve precisely as for slice 5. Remove only the run-created serve entry or unit if the trial is rejected. Finish the host session. Pass requires measured improvement, CPU budget compliance, shared-display behavior, and both host comparisons.

No numbers, MCP request shapes, API routes, hook payloads, or probe flags are claimed verified here. They must come from the implementation when those slices exist.

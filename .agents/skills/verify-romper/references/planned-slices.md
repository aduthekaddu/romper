# Proof requirements for unimplemented slices

Slice 8 is specified in [docs/plan.md](../../../../docs/plan.md), but its command module and drive script are absent in this checkout. Its recipe stops at an implementation gate. A missing file means report **BLOCKED**, finish the host session, and stop that recipe. Files appearing later are a reason to read their implementation and help, not permission to guess their invocation.

For every slice, start the [host session](host-session.md) first. Run its gate on the Mac. After implementation, replace the gate with the new command's real help-derived steps before claiming its Level 3 proof is runnable. Keep the approved placeholders `HOST`, `HOSTNAME`, `TAILNET_HOST`, `example.com` and `TOPIC` in every tracked file and comment.

## Slice 5, computer-use MCP

Implemented. Use the [MCP recipe](../features/mcp.md) and `tests/mcp_smoke.py`.

## Slice 6, usage ledger and Mac sync

Implemented. Use the [usage recipe](../features/usage.md), `tests/usage_smoke.py`, and `tests/usage_parity.py`. A local smoke pass cannot establish live Access, Tailscale, firewall, or real-record parity.

## Slice 7, wall and notifications

Implemented. Use the [wall recipe](../features/wall.md), `tests/wall_smoke.py`, and the fixtures in `tests/fixtures/notify/`.

## Slice 8, WebRTC fast lane

The build order is [docs/slices/08-fast-lane.md](../../../../docs/slices/08-fast-lane.md). The gate below still decides whether a proof may run.

### Implementation gate

```sh
# [mac]
test -f remote/install.d/85-fast-lane.sh
test -f remote/units/romper-stream-fast.service
test -f romper/commands/fast_lane.py
test -f romper/bench/stream_probe.py
test -f docs/fast-lane.md
```

Any failed line means **BLOCKED**. The fast lane is published only on `TAILNET_HOST`, with no TURN server and no Cloudflare route. It shares the one desktop, keyboard, and pointer with the main lane.

### Host proof

1. `[mac]` Read the existing `stream_probe.py --help` and the project's performance measurement instructions. Set the host CPU budget before the run and record it. Do not choose a budget after seeing results.
2. `[mac]` Drive both lanes through the probe for the same scripted 60-second scene, with the same machine, viewport, input, and observation method. Record frame rate, input-to-display delay, and host CPU for each lane. Confirm that actual frames and input occurred, and explain what limits each measurement.
3. `[host]` Require both lanes on the same desktop and only the main lane capable of resizing it. Exercise simultaneous input and clipboard behavior. If a conflict exists, verify the specified view-and-input-only fallback with clipboard sync off.
4. Keep the fast lane only when it improves both frame rate and delay within the predeclared CPU budget. Put the measured table in `docs/fast-lane.md`, with private values replaced by the approved placeholders.
5. Compare Tailscale Serve precisely as for slice 5. Require exactly one added HTTPS port on `TAILNET_HOST` and no change to any preexisting entry. Retain the raw comparator failure for the changed Serve line. Remove only the run-created Serve entry or unit if the trial is rejected. Finish the host session and inspect the ownership diff.

Pass requires measured improvement in both frame rate and delay, CPU budget compliance, shared-display behavior with the resize and clipboard rules observed, and both host comparisons. No numbers, API routes, probe flags, or payload shapes are claimed verified here. They must come from the implementation when the slice exists.

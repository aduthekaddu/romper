# Proof requirements for unimplemented slices

Slices 7 and 8 are specified in [docs/plan.md](../../../../docs/plan.md), but their command modules and drive scripts are absent in this checkout. These recipes stop at the implementation gate. After implementation, replace each gate with the new command's real help-derived steps before claiming its Level 3 proof is runnable.

For every slice, start the [host session](host-session.md) first. Run its gate on the Mac. A missing file means report **BLOCKED**, finish the host session, and stop that recipe. Files appearing later are a reason to read their implementation and help, not permission to guess their invocation.

## Slice 5, computer-use MCP

Implemented. Use the [MCP recipe](../features/mcp.md) and `tests/mcp_smoke.py`.

## Slice 6, usage ledger and Mac sync

Implemented. Use the [usage recipe](../features/usage.md), `tests/usage_smoke.py`, and `tests/usage_parity.py`. A local smoke pass cannot establish live Access, Tailscale, firewall, or real-record parity.

## Slice 7, wall and notifications

```sh
# [mac]
test -f tests/wall_smoke.py && test -f romper/web/routes_wall.py && test -f romper/notify.py && test -f romper/commands/notify.py
```

After the gate can pass, the required proof sequence is as follows.

1. `[mac]` Run `curl -sI https://HOSTNAME/romper/` privately and require an Access redirect.
2. `[mac]` Read `tests/wall_smoke.py --help` through uv and invoke its actual interface through an account-aware SSH relay. Require the thumbnail timestamp to advance between two reads and the desktop link to open the same desktop. Capture sanitized wall screenshots and both timestamps.
3. `[host]` Invoke the Claude hook through its implemented interface with a synthetic waiting event. `[host]` Read the message back from the configured ntfy topic's JSON endpoint as root through `romper notify recent`, so the topic never leaves the host. Require the correct event and desktop link. Treat topic names and access tokens as private. If the Codex hook changes, exercise that entry point too.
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

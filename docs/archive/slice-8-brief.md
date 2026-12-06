# WebRTC fast lane build brief

This archived brief records the build order for the [v1 fast lane trial](v1-plan.md#slice-8-webrtc-fast-lane). See the [trial result](../fast-lane.md#ubuntu-trial-result). A turn that stops on a blocked prerequisite is a finished turn. Do not invent a Selkies flag, a probe flag, or a passing measurement.

The product rule and the keep-or-reject rule stay in the plan. The proof gate stays in [planned slices](../../.agents/skills/verify-romper/references/planned-slices.md). This page is only the order of work.

Read [AGENTS.md](../../AGENTS.md), [ARCHITECTURE.md](../../ARCHITECTURE.md), and the current stream unit `remote/units/romper-stream.service` before editing. That unit starts Selkies with `--mode=websockets` and `--enable-resize=true`. `remote/stream/selkies_launch.py` imports Selkies' `webrtc_mode` module so the resize clamp covers it. Confirm the real WebRTC flag from the pinned Selkies help before writing it into a unit.

## Turn 1. Reproduce the gap and add a failing test

1. Run this gate from the repository root before you add any slice 8 files. The five paths are missing on the baseline. Record the failures in the pull request comment.

   ```sh
   # [mac]
   test -f remote/install.d/85-fast-lane.sh
   test -f remote/units/romper-stream-fast.service
   test -f romper/commands/fast_lane.py
   test -f romper/bench/stream_probe.py
   test -f docs/fast-lane.md
   ```
2. Add `tests/test_fast_lane.py`. It fails while `remote/units/romper-stream-fast.service` is absent. When the files exist, the test requires all of the following.
   - The process is Selkies, through `selkies_launch.py`.
   - The mode is the WebRTC mode confirmed from the pinned Selkies help, not `websockets`.
   - Resize is off. Basic auth is off.
   - The listen address is `127.0.0.1`.
   - The unit does not mention `HOSTNAME` or a Cloudflare hostname.
   - The recorded Tailscale target is a `unix:` socket, not a TCP URL. The TCP port stays inside the `inet romper` table. `tailscaled` runs as root, and that table refuses root, so a TCP proxy cannot reach the lane.
   - Uninstall removes that Serve entry and does not remove the MCP entry.
3. Run the new test and paste the failure. Do not change product code in this turn.
4. Stop if the pinned Selkies build has no WebRTC mode that works without a TURN server. Report `BLOCKED` and name the help text you read. Do not add a tunnel or a public route to get past that.

## Turn 2. Make the test pass

1. Add only the files the plan names. `remote/install.d/85-fast-lane.sh`, `remote/units/romper-stream-fast.service`, `romper/commands/fast_lane.py`, `romper/bench/stream_probe.py`, and `docs/fast-lane.md`.
2. Publish the lane the way MCP is published. The TCP port stays behind nftables. Tailscale Serve proxies to a root-private Unix socket. Record that Serve entry, and make uninstall remove it without removing the MCP entry. Do not add a bearer token. Decision 5 makes tailnet membership the gate. Say that in `docs/threat-model.md` in this change. With `agent_root = true`, a tailnet client can drive the desktop as root. Do not change Cloudflare ingress, and do not turn resize on for this lane.
3. Make `tests/test_fast_lane.py` pass. Paste that output.
4. Run `make check`. Paste the summary line and the exit code.
5. Update the planned-slices page only after `romper` help for the new command is real. Derive the later host steps from that help. Do not guess flags.

Stop if making the unit test pass requires a public hostname, a TURN server, or a change to the main lane's resize behavior.

## Turn 3. Prove it, or reject it

Follow [verify-romper](../../.agents/skills/verify-romper/SKILL.md) at Level 1 and Level 3. The Level 3 steps are the host proof already written on the planned-slices page.

1. Choose the host CPU budget before you measure, and write it down before the run.
2. Drive both lanes with the same scene. Record frame rate, input-to-display delay, and host CPU. Paste the command output, with private values replaced by `HOST`, `HOSTNAME`, and `TAILNET_HOST`.
3. Keep the lane only when it beats the websocket lane on both frame rate and delay, inside that budget. Put the table in `docs/fast-lane.md`.
4. If it does not, stop and disable the unit, and remove only the Serve entry this run added. Report the lane as rejected. That is a valid result.
5. Diff `tailscale serve status --json` before and after. The only new entry is romper's. Finish the host session even when the lane is rejected.

Paste the verification comment in the form the skill specifies. Do not claim Level 3 if the host, the credentials, or the desktop were not available. Report `BLOCKED` and name the missing piece.

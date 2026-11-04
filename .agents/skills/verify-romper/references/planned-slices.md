# Proof for the last four slices

Start the [host session](host-session.md) before setup or any host change. Keep private values in local evidence. Use `HOST`, `HOSTNAME`, `TAILNET_HOST`, `example.com`, and `TOPIC` in the pull request comment.

## Slice 5, computer-use MCP

Implemented. Use the [MCP recipe](../features/mcp.md) and `tests/mcp_smoke.py`.

## Slice 6, usage ledger and Mac sync

Implemented. Use the [usage recipe](../features/usage.md), `tests/usage_smoke.py`, and `tests/usage_parity.py`. A local smoke pass cannot establish live Access, Tailscale, firewall, or real-record parity.

## Slice 7, wall and notifications

Implemented. Use the [wall recipe](../features/wall.md), `tests/wall_smoke.py`, and the fixtures in `tests/fixtures/notify/`.

## Slice 8, WebRTC fast lane

Read the [fast lane guide](../../../../docs/fast-lane.md). The [build brief](../../../../docs/slices/08-fast-lane.md) records the original test and implementation gate.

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
6. Use the probe verdict. Both gains must exceed the observed run-to-run variation and fit the CPU budget. Record the results in the fast lane guide. Stop a lane started for the trial with `[host] sudo romper fast-lane stop` unless the owner asked to keep it and it passed. After stopping it, check that the socket and stream are inactive and that Serve JSON matches the before state.
7. Restore the original screen size. Close the test windows and connections. Finish the host session even when the trial fails. Report missing prerequisites as **BLOCKED** and partial proof as **INCONCLUSIVE**.

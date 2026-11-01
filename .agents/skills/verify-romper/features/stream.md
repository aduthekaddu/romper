# Stream and desktop input

The browser receives real video frames at normal and oversized viewports. Terminal input reaches the desktop account.

## Sub-features

- `stream.frames` receives frames at 1280x800, 2830x1606, and 2830x1606 at 2x device scale.
- `stream.clamp` caps a 2x display request at the configured maximum. The smoke proves the client-side cap; `tests/test_stream.py` proves the server resize clamp.
- `stream.desktop` shows the top bar and dock.
- `stream.input` opens the dock terminal and creates a sudo proof marker through typed input.

## How to get to it (user POV)

Open `https://HOSTNAME` after Cloudflare Access. The proof script reaches the same stream through an account-aware SSH relay. Normal Access login remains a separate node check.

## Driving it with stream_smoke.py

Preconditions. Start the [host session](../references/host-session.md). Require Google Chrome on the Mac, an active desktop, stream, and firewall, and exclusive desktop use. The sudo input journey needs the owner's existing `agent_root = true` opt-in. Confirm that privately. If it is false, report the sudo journey BLOCKED. Do not grant root to make a test pass.

```sh
# [mac]
set -euo pipefail
screen_size=$(ssh "$HOST" 'sudo -n -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xrandr --current' | sed -nE 's/^Screen 0:.*current ([0-9]+) x ([0-9]+),.*/\1x\2/p')
[[ "$screen_size" =~ ^[0-9]+x[0-9]+$ ]]
restore_screen() {
  ssh "$HOST" "sudo -n -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xrandr --fb $screen_size"
  restored_size=$(ssh "$HOST" 'sudo -n -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xrandr --current' | sed -nE 's/^Screen 0:.*current ([0-9]+) x ([0-9]+),.*/\1x\2/p')
  [[ "$restored_size" == "$screen_size" ]]
}
trap restore_screen EXIT
uv run --locked --group smoke python tests/stream_smoke.py "$HOST" --out "$proof/stream" >"$proof/stream.private" 2>&1
```

Default port and maximum size are 8780 and 3840x2160. If the configured values differ, pass the script's existing `--port`, `--max-width`, and `--max-height` flags with the observed numeric values. Do not dump config to discover them.

Require exit zero and inspect `stream-smoke.json`. Each viewport must have positive fps, no waiting state, and an X screen size matching the expected clamped size within the script's ±16 px tolerance. Inspect all three viewport screenshots for the top bar and dock. Inspect `terminal-open.png` and `terminal-typed.png` for the input action and result.

Read the side effect independently.

```sh
# [mac]
ssh "$HOST" "sudo -n -u romper stat -c '%U %a' /home/romper/proof-sudo"
```

Require owner `romper` and an actual marker. The script removes an existing marker first. Use this journey only when that synthetic path is reserved for verification. Remove only the newly created marker after readback, close the terminal window created by this run, and finish the host session. The shell trap restores the screen size captured before the run and verifies it. Save sanitized screenshots with the PR comment for visible changes.

## Gotchas

- `[mac] uv run --locked --group smoke python tests/stream_smoke.py --help` lists the real supported flags. `--headed` is available for observation.
- The script changes the shared screen size and types into its terminal. A second browser or agent can disrupt it.
- A positive fps count proves delivery, not a performance comparison. Do not report a speedup from this smoke test.
- SSH relay success does not prove Cloudflare authentication. Complete `node.access` separately.

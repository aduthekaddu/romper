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
smoke_rc=0
(
set -uo pipefail
screen_size=$(ssh "$HOST" 'sudo -n -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xrandr --current' | sed -nE 's/^Screen 0:.*current ([0-9]+) x ([0-9]+),.*/\1x\2/p') || exit 1
[[ "$screen_size" =~ ^[0-9]+x[0-9]+$ ]] || exit 1
ssh "$HOST" 'sudo -n -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xrandr --current' |
  awk -v mode="$screen_size" '$1 == mode && /\*/ { found=1 } END { exit !found }' || exit 1
restore_screen() {
  rc=$?
  ssh "$HOST" "sudo -n -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xrandr --fb $screen_size --output screen --mode $screen_size" || exit 1
  restored_state=$(ssh "$HOST" 'sudo -n -u romper env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority xrandr --current') || exit 1
  restored_size=$(sed -nE 's/^Screen 0:.*current ([0-9]+) x ([0-9]+),.*/\1x\2/p' <<<"$restored_state")
  [[ "$restored_size" == "$screen_size" ]] || exit 1
  awk -v mode="$screen_size" '$1 == mode && /\*/ { found=1 } END { exit !found }' <<<"$restored_state" || exit 1
  exit "$rc"
}
trap restore_screen EXIT
uv run --locked --group smoke python tests/stream_smoke.py "$HOST" --out "$proof/stream" >"$proof/stream.private" 2>&1
) || smoke_rc=$?
```

The subshell restores the framebuffer size and the active output mode. The outer host session stays open for cleanup. If `smoke_rc` is nonzero, check for and remove the run's terminal window and marker before exiting with that status.

Default port and maximum size are 8780 and 3840x2160. For other settings, pass the observed numeric values with `--port`, `--max-width`, and `--max-height`. Do not dump config to discover them. The 2x case proves clamping only if its 5660x3212 request exceeds a configured limit.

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

# Proof requirements for unimplemented slices

Slices 7 and 8 are specified in [docs/plan.md](../../../../docs/plan.md), but their command modules and drive scripts are absent in this checkout. Each recipe below stops at an implementation gate. A missing file means report **BLOCKED**, finish the host session, and stop that recipe. Files appearing later are a reason to read their implementation and help, not permission to guess their invocation.

For every slice, start the [host session](host-session.md) first. Run its gate on the Mac. After implementation, replace the gate with the new command's real help-derived steps before claiming its Level 3 proof is runnable. Keep the approved placeholders `HOST`, `HOSTNAME`, `TAILNET_HOST`, `example.com` and `TOPIC` in every tracked file and comment.

## Slice 5, computer-use MCP

Implemented. Use the [MCP recipe](../features/mcp.md) and `tests/mcp_smoke.py`.

## Slice 6, usage ledger and Mac sync

Implemented. Use the [usage recipe](../features/usage.md), `tests/usage_smoke.py`, and `tests/usage_parity.py`. A local smoke pass cannot establish live Access, Tailscale, firewall, or real-record parity.

## Slice 7, wall and notifications

### Implementation gate

```sh
# [mac]
test -f tests/wall_smoke.py
test -f romper/wall.py
test -f romper/web/thumbnail.py
test -f romper/web/routes_wall.py
test -f romper/web/wall.html
test -f romper/notify.py
test -f romper/commands/notify.py
test -f remote/units/romper-notify.service
test -f remote/install.d/95-wall.sh
test -f docs/notify.md
test -f tests/test_wall.py
test -f tests/test_wall_web.py
test -f tests/test_notify.py
test -f .agents/skills/verify-romper/features/wall.md
```

Any failed line means **BLOCKED**. The slice build creates `features/wall.md` from the real `romper notify --help` and `tests/wall_smoke.py --help` output. Until that file exists, this section is the fallback specification, not a runnable recipe. Do not invent a command, flag, route, payload field, or socket path.

### Local proof

Run this before the host pass. It supplements Level 3 and cannot replace it.

```sh
# [mac]
uv run --locked --group smoke python tests/wall_smoke.py --local --out "$proof/wall-local"
```

Require exit zero. The script serves the real app with a fake wall whose capture returns a new PNG on each call. In every theme at 1440, 1024, and 390 pixels wide, require:

- `data-captured-at` advances between two reads 6 seconds apart.
- No horizontal page scroll, text contrast of at least 4.5:1, no console or CSP errors.
- `window.__xss` stays unset, the desktop link `href` is `/`, and a `null` section shows `unknown`.
- Bringing a second tab to the front causes zero thumbnail requests from the first tab over 12 seconds.

Review every saved screenshot. Local proof cannot establish Access, a real desktop capture, a real push, socket permissions, or the host diff.

### Host proof

1. `[mac]` Start the host session and deploy this checkout with `./setup HOST`. Record the deployed checkout SHA and the installed wheel version. Setup must not prompt for the ntfy topic.
2. `[mac]` Require an Access redirect for each of `https://HOSTNAME/romper/`, `https://HOSTNAME/romper/api/wall`, and `https://HOSTNAME/romper/api/wall/machines/host/thumbnail`. Keep raw headers private. On the host, require `nobody` to be refused on the configured web port while `romper` can read `/romper/api/wall`.
3. `[mac]` Run `uv run --locked --group smoke python tests/wall_smoke.py HOST --out "$proof/wall"`. The script reuses the stream smoke's account-aware relay. Require:
   - The capture time advances between two reads 6 seconds apart. The image is at most 640 pixels wide and has more than one color.
   - `memory_total_bytes` equals `MemTotal` from `/proc/meminfo`, and `cpu_percent` is from 0 to 100.
   - The backup state matches `systemctl show` for `romper-backup.service` and `romper-backup.timer`.
   - Today's tokens match `romper usage show` for `host` and the same UTC day. An incomplete cost shows the priced subtotal and marks it incomplete.
   - Every installed agent in `romper apps list --json` appears within 20 seconds. The script starts a GUI app with `romper apps launch ID` and a CLI as `romper` in a run-created `tmux` session, then closes only windows and sessions it recorded.
   - The **Open desktop** link points at `/`, and the stream port serves the desktop client.
   - Screenshots exist at 1440, 1024, and 390 pixels wide.

   Read the same health, backup, usage, and agent facts independently over SSH. Do not substitute a local fake for the host run.
4. `[host]` Copy the two fixtures from the Mac checkout to run-created host scratch files readable by `romper`, then exercise pushes with the implemented interfaces. Run both blocks in one host shell so `scratch` remains set. Delete the copies in cleanup.

   ```sh
   # [host]
   scratch=$(sudo -u romper mktemp -d)
   # Copy the two fixture files from the Mac checkout into "$scratch".
   sudo -u romper /opt/romper/bin/romper notify hook claude < "$scratch/claude-permission.json"
   sudo romper notify recent --since 2m --json
   ```

   Require exit 0 and empty stdout from the hook. As root, require one new message titled `Claude Code needs permission`. Compare its click link with `https://` plus the configured hostname inside the host process, and publish only the comparison result. Send the same event again immediately; `recent` must still show one Claude message because of the 30-second limit.

   Then send the Codex fixture through its argument form and require one `Codex is waiting for you` message:

   ```sh
   # [host]
   sudo -u romper /opt/romper/bin/romper notify hook codex "$(cat "$scratch/codex-turn-complete.json")"
   sudo romper notify recent --since 2m --json
   ```

   Require the relay socket to be `root romper` mode 0660, the topic file to be `root` mode 0600, and a connection as `nobody` to fail. Count topic and token matches in `journalctl -u romper-notify` inside the host process; the journal must contain neither.

   Capture one real waiting event per agent. As `romper`, in a run-created `tmux` session and a run-created scratch folder, start the pinned Claude Code with `--settings FILE`, where `FILE` is a run-created settings file whose `Notification` hook saves stdin. Ask it to run a shell command so it stops at a permission prompt. Start the pinned Codex with a `-c notify=[...]` override that saves its argument, and give it a one-line task so it finishes a turn. Read each pinned version's `--help` first to confirm the flags. Compare each saved payload with its fixture. If a field differs, fix the fixture and its failing parser test first, then fix the parser. Pipe each saved payload through the real hook and require its push in `recent`. Delete the saved payloads after the check because they can hold prompt text. If an agent is not signed in, or the owner declines the run, report that agent's real-event check as **BLOCKED**.

   Record `romper notify status --json` as `romper`, whatever it reports. Do not wire the hooks yourself.
5. Ask the owner to confirm that the phone push arrived and a tap opened the desktop, and that `https://HOSTNAME/romper/` opened the desktop with one click after the Access sign-in. If the owner wired the hooks, ask them to trigger one real Claude Code permission prompt and confirm its push. Report each check as confirmed, or as not run with the reason.
6. Cleanup: remove the fixtures copied to the host and close only the windows your run opened. Finish the host session. The host diff may show only `romper-notify.service` and its enable link, the changed `romper-web.service`, and no new TCP or UDP socket, package, nftables change, or Tailscale serve change.
7. Post the Level 3 comment in the verify skill's format with the sanitized screenshots attached. Fetch the comment and confirm each attachment has a remote URL. Update docs where the build differs from the plan. Keep the PR a draft.

Pass requires the Access redirects, the refused loopback request, an advancing capture time, independent readbacks for health, backup, usage, and every installed agent, a push read back from the configured topic for a real payload from each of Claude Code and Codex, the rate limit, the socket and secret permissions, the clean journal, the host diff, and the owner checks confirmed or listed as not run. A public topic is never a stand-in for the configured topic.

## Slice 8, WebRTC fast lane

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

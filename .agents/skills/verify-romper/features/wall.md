# Machine wall and phone pushes

Read [Get a phone push when an agent waits](../../../../docs/notify.md), [the wall design](../../../../docs/wall-design.md), [slice 7](../../../../docs/plan.md), and the [host session](../references/host-session.md). Runtime changes to `romper-web` also affect the usage page, and the relay adds a root unit. Use the usage and node recipes for those boundaries.

Entry points, from their `--help`:

```text
romper notify configure | serve | hook {claude,codex} [payload] | status [--home HOME] [--json] | recent [--since SINCE] [--json]
tests/wall_smoke.py [--local] --out OUT [--port PORT] [--stream-port STREAM_PORT] [host]
```

`hook` always exits 0 and prints nothing. `configure`, `serve` and `recent` re-run themselves with sudo. `recent` prints each message's time, title and click link, never the topic.

## Local proof

Run this before the host pass. It supplements Level 3 and cannot replace it.

```sh
# [mac]
uv run --locked --group smoke python tests/wall_smoke.py --local --out "$proof/wall-local"
```

Require exit zero and `PASS` in the command output. Read the results in `wall-smoke.json`. The script serves the real app with a fake wall whose capture returns a new PNG on each call. In every theme at 1440, 1024, and 390 pixels wide, require:

- `data-captured-at` advances between two reads 6 seconds apart.
- No horizontal page scroll, text contrast of at least 4.5:1, no console or CSP errors.
- `window.__xss` stays unset, the desktop link `href` is `/`, and a `null` section shows `unknown`.
- With the page hidden, zero thumbnail requests over 12 seconds, and at least one request after it is visible again. Playwright reports every tab as visible, so the script replaces `document.visibilityState` and sends the real `visibilitychange` event. `wall-smoke.json` records `"emulated": true`.

Review every saved screenshot. Local proof cannot establish Access, a real desktop capture, a real push, socket permissions, or the host diff.

## Host proof

1. `[mac]` Start the host session. If the stream or tunnel is stopped, follow the [node lifecycle precautions](node.md). For runtime changes, deploy with `[mac] ./setup HOST` and record the checkout SHA and installed wheel version. Setup must not prompt for the ntfy topic. For a docs-only check, use the existing deployment and record that limit.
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

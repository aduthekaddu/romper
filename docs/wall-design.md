# Machine wall and notifications design

This page explains slice 7 of [plan.md](plan.md). The build steps for it are in [slice-7-brief.md](slice-7-brief.md).

## Problem

The owner wants to know, from one glance on a phone or laptop, whether the machine is healthy and whether an agent needs them. Today they must open the full desktop to find out. They also learn that an agent is waiting only when they look.

The answer has two parts. The wall is a read-only page at `https://HOSTNAME/romper/`. A push to the owner's phone fires when Claude Code or Codex waits for the owner.

## What the owner sees

The wall shows one card per machine. In v0.1 there is one machine, `host`. The card holds the following parts:

- A thumbnail of the desktop with the time it was captured. A click on it opens the full desktop at `HOSTNAME/`.
- CPU use and memory use.
- The catalog agents that have a running process.
- Today's tokens and API-equivalent cost from the usage ledger, with a link to `/romper/usage`.
- The state of the backup: running, paused, last result, and next run.

The page asks for a new thumbnail every 5 seconds and new numbers every 10 seconds, and only while the tab is visible. A hidden or closed tab causes no screen captures.

A push says which agent waits and why, in fixed words such as "Claude Code needs permission". A tap on the push opens `https://HOSTNAME/`. By default the push carries nothing else, because the default ntfy server is a public third-party service. With `[notify] details = true`, it also names the tool, the project folder, a 4-character session tag, and up to 120 characters of what the agent said.

## Owner decisions

The owner settled these choices on 2026-11-02, before any slice 7 code.

1. **The ntfy server is a setting.** `[notify] server` defaults to `https://ntfy.sh`. The topic, and an access token when `[notify] token = true`, are typed at a setup prompt and stored in `/etc/romper/secrets/`, owned by root with mode 0600.
2. **Only root can read the topic.** Agents run as the `romper` user, so a hook cannot hold the topic. Hooks send a short event to a root relay. The relay owns the topic, the message text, the link, and a rate limit. An agent can cause a push, but it cannot learn the topic or change the words or the link.
3. **romper never edits agent settings.** Slice 6 set this rule for the Claude status line. romper installs the hook command and documents the settings lines in `docs/notify.md`. `romper notify status` reports whether each hook is wired in.
4. **The plan lands first in a docs pull request.** The slice code then branches from `main`.
5. **Details are opt-in.** On 2026-11-02, after seeing the first pushes, the owner asked for the tool name, the project folder, a session tag, and what the agent said. They accepted that this text reaches the ntfy server. `details` defaults to `false`, and the owner's own config turns it on.

## Data shape

Every reading is keyed by machine. `romper/wall.py` owns one constant, `MACHINES = ("host",)`, and the id matches the usage ledger's local machine. Later versions add rows to that list from synced machines. Nothing else in the page or the API assumes one machine.

`GET /romper/api/wall` returns this JSON:

```json
{
  "generated_at": "2026-11-02T10:15:04Z",
  "machines": [
    {
      "id": "host",
      "desktop_url": "/",
      "thumbnail_url": "/romper/api/wall/machines/host/thumbnail",
      "health": {"cpu_percent": 12.5, "memory_used_bytes": 4294967296, "memory_total_bytes": 17179869184},
      "agents": [{"id": "claude-code", "name": "Claude Code"}],
      "usage": {"day": "2026-11-02", "tokens": 1534200, "cost_usd": "4.12", "cost_complete": true},
      "backup": {"state": "ok", "last_finished": "2026-11-02T10:00:31Z", "next_run": "2026-11-02T11:00:00Z"}
    }
  ]
}
```

Each section comes from one reader in a table, `READERS`, that maps the section name to a function. When a reader fails with an expected error, its section is `null` and the page shows `unknown`. One broken source never hides the others, and the API never returns a 500 because one source failed. The API sends no error text, so internal paths do not reach the browser.

The backup section is a small state machine. `backup_state(configured, service, timer)` is a pure function over the properties that `systemctl show` prints for `romper-backup.service` and `romper-backup.timer`. It returns exactly one of the following states, checked in this order:

| State | Condition |
| --- | --- |
| `not-configured` | `ROMPER_BACKUP_CONFIGURED` is not `true`, or the timer is not loaded. |
| `running` | The service is `activating`, `active`, or `deactivating`. |
| `paused` | The timer is not `active`. |
| `no-run-since-boot` | The service has no exit timestamp. |
| `ok` | The last run's `Result` is `success`. |
| `failed` | Any other `Result`. |

The notification side has one event type. `Event` holds an `agent` (`claude` or `codex`) and a `kind` (`permission`, `idle`, or `turn-done`), plus four optional details: `tool`, `project`, `session`, and `said`. Each detail has a strict pattern: a tool name, a folder name without `/`, four hex digits, and at most 120 printable characters. Each hook turns its agent's native payload into an `Event`, or into nothing when the payload is not a waiting event. The relay rebuilds the `Event` from the line, so an unknown field or a detail outside its pattern is refused. One table maps each `(agent, kind)` pair to its title, so the words live in one place.

## Architecture

### The wall runs inside the existing web service

`romper-web.service` already serves `/romper/usage` as the `romper` user, on a loopback port behind slice 2's nftables rule and behind Cloudflare Access. Slice 6 already added the `/romper/*` path rule to the tunnel. The wall adds routes to the same Starlette app in `romper/web/routes_wall.py`. It needs no new port, no new firewall rule, and no Cloudflare change.

`/romper/` serves the wall. `/romper` redirects to `/romper/`. Before this slice, both redirected to `/romper/usage`.

The readers use sources that the `romper` user can already read:

- Health reads `/proc/stat` twice, 250 ms apart, and `/proc/meminfo`.
- Agents scan `/proc` for processes owned by `romper` whose executable or first arguments match a catalog app's installed binary. A script-installed app with a checkout, such as Hermes, runs as its own Python, so its process matches when its command line names the checkout. Chrome is a browser, not an agent, so the scan skips it.
- Usage opens the ledger with `Ledger(database, read_only=True)` and calls `report()` for today in UTC with `machine="host"`.
- Backup runs `systemctl show` for the backup service and timer. Unprivileged users can read unit properties over the system bus. The backup module and its root-only state directory stay untouched.

### The thumbnail is captured on request in a child process

The thumbnail route runs `python -I -m romper.web.thumbnail --max-width 640` in the desktop session's environment, through `desktop.as_desktop_user` and `desktop.current_env`. The child grabs the screen with `mss`, scales it down by keeping every n-th pixel in every n-th row, and writes a PNG. The child process matters because Xlib ends the whole process on an X connection error. A desktop restart must not kill the web server.

`downscale()` works on the raw BGRA bytes through `memoryview` slices, so it needs no new dependency and runs in C. A 3840x2160 screen becomes 640x360.

A small cache in the route shares one capture among requests that arrive within 2 seconds of each other, so two open tabs do not double the work. The route sets `X-Romper-Captured-At` to the capture time. The page shows that time, and the smoke test reads it.

`romper-web.service` has `PrivateTmp=true`, which hides the X socket file in `/tmp/.X11-unix`. The host repro showed that a capture still works under the same sandbox without extra mounts, so the unit needs no `BindReadOnlyPaths`. The X cookie is in `/run/romper/Xauthority`, owned by `romper`, which the service can already read.

### Pushes go through a root relay on a Unix socket

```text
Claude Code or Codex (romper user)
  -> romper notify hook claude|codex      parses the payload into an Event
  -> /run/romper-notify/notify.sock       root:romper 0660, one JSON line
  -> romper notify serve (root)           checks the peer, rate-limits, builds the text
  -> HTTPS POST {server}/{topic}          ntfy, with Title, Click and Tags headers
```

The hook command is `romper notify hook claude` or `romper notify hook codex`. It sends one `Event` line, waits at most 3 seconds, prints nothing, and always exits 0. A broken relay must never block or fail an agent. For Claude Code, the hook reads the tool name from the notification message and the last 256 KiB of the session transcript for the pending command or the last reply.

`romper-notify.service` runs `romper notify serve` as root with group `romper`. It binds the socket in its runtime directory and sets the socket to `root:romper` with mode 0660. It reads the peer's user id with `SO_PEERCRED` and accepts only `romper` and root. It reads one line of at most 2048 bytes, rebuilds the `Event`, and replies at once with `{"accepted": true}` or `{"accepted": false, "reason": "..."}`. It adds the details to the push only when `details = true`. It then publishes, as ntfy's JSON message format, in a background thread, so a slow ntfy server never holds a hook. It sends at most one push per agent every 30 seconds. It logs failures to the journal without the topic or the token.

The relay is a separate unit instead of a route on the root MCP service. The MCP app also answers on the socket that Tailscale proxies, so a route there would be reachable from the tailnet unless the app told its listeners apart. A Unix socket with a peer check has no network path at all. It also opens no TCP port, so the nftables rule and the host diff's socket list stay the same.

`romper notify recent --since 10m --json` reads the topic's JSON endpoint as root and prints each message's time, title, and click link, never the topic. The owner uses it to check that pushes arrive, and the proof uses it to read pushes back.

## Tradeoffs accepted

- The backup state comes from systemd, which forgets the last result after a reboot. Until the next scheduled run, which is at most an hour away by default, the wall shows `no-run-since-boot`. Reading restic or the root-only backup state would need a root reader or changes to slice 4.
- The web process can now read the screen. Anyone who passes Access already sees the full desktop through Selkies, so the wall gives no new access. A bug in the web process now also exposes the screen, and `docs/threat-model.md` must say so.
- Nearest-pixel scaling makes small text in the thumbnail jagged. The thumbnail is for "is anything happening", and a click opens the real desktop.
- The wall copies the theme rules from `usage.html` instead of sharing a stylesheet. A shared file would mean reworking the slice 6 page and its CSP. Both pages read the same `romper-usage-theme` key in `localStorage`, so a theme choice carries over.
- The hook starts the full `romper` CLI, which costs a Python start-up on each event. Waiting events are rare, and the hook does not block the agent beyond its 3-second limit.
- Hooks fire only on the host. Claude Code on the Mac has no relay, and the Mac runs nothing in the background.

## Alternatives considered

| Choice | Rejected option | Reason |
| --- | --- | --- |
| Capture on request | A timer that writes a thumbnail file | It captures while nobody looks, and the plan asks for captures only while the page is open. |
| Child process with `memoryview` scaling | Pillow in the web process | Pillow is a new dependency, and an in-process capture dies with the X server. |
| Separate root relay unit | A `/notify` route on the MCP service | That app also serves the Tailscale socket. |
| Root relay | A topic file readable by `romper` | The owner chose root-only secrets. Any `romper` process could copy the topic or send any text and link. |
| `romper notify hook` subcommand | Standalone scripts in `remote/hooks/` | The scripts would copy the socket client and could not import the tested parsers from the package. |
| Documented hook lines | romper merges its hook into `settings.json` and `config.toml` | The owner chose that romper never edits agent settings. |

## Risks and how the build checks them

The hook payloads are the main unknown. The field names below are known from public documentation, but nobody has checked them against the pinned versions, Claude Code 2.1.304 and Codex 0.163.0. The first fixtures come from the Codex source at the pinned tag and from the Claude hooks reference, so fixture tests alone cannot prove that a real waiting event sends a push. The host proof closes that gap. With the owner's approval, it runs each pinned agent once with a run-created hook override that saves the real payload, then feeds that payload through the real hook to the relay. romper never edits the agents' settings files for this. If an agent is not signed in, or the owner declines, the push check for that agent is BLOCKED, not passed.

- Claude Code's `Notification` hook is expected to send JSON on stdin with `hook_event_name` and a `notification_type`, such as `permission_prompt` or `idle_prompt`.
- Codex's `notify` setting is expected to run a program with one JSON argument whose `type` is `agent-turn-complete`.

Process matching for agents is the second unknown. Native binaries, Electron apps, and script-installed CLIs show up differently in `/proc`. With the owner's approval, the host proof starts every installed catalog agent that is not already running and requires the wall to list each one. An agent the wall misses fails the check by name.

Local tests cover the readers, the backup states, scaling, the routes, the page, the parsers, the message table, the rate limit, the relay's peer check, and the hook's silent exit. Live proof also needs Access, a real desktop capture, a real push read back from the configured topic, socket permissions, and a host diff. Local fixtures cannot prove those.

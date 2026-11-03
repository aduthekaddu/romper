# Build slice 7: machine wall and notifications

Historical build brief. Slice 7 landed in pull request 15. Do not follow these steps. Current behavior is in [the architecture](../../ARCHITECTURE.md), [notify](../notify.md), and [the wall design](../wall-design.md).

This brief is for the model that built slice 7. The design and its reasons are in [the wall design](../wall-design.md).

## Goal

The owner opens `https://HOSTNAME/romper/` and sees, in one card, a live thumbnail of the desktop, CPU and memory, the running agents, today's usage, and the backup state. One click opens the desktop. The owner's phone gets a push when Claude Code or Codex waits for them. The slice is done when that works on the real host and the draft PR carries the proof.

## Read first

1. `AGENTS.md`, and slice 7 in `docs/plan.md`.
2. `docs/wall-design.md`. It holds the data shape, the backup state table, and the relay protocol. This brief does not repeat them.
3. `.agents/skills/verify-romper/SKILL.md`, its `references/host-session.md`, and the slice 7 section of `references/planned-slices.md`.
4. The code you extend: `romper/web/server.py`, `romper/web/usage.html` (theme rules and the `romper-usage-theme` key), `romper/desktop.py` (`current_env`, `as_desktop_user`), `romper/mcp/capture.py`, `romper/usage/store.py` (`Ledger.report`), `romper/provision/host.py` (`secret`, `write_private`), `romper/config.py` (`backup_section` is the pattern for `[notify]`), `remote/install.d/70-backup.sh` and `90-usage.sh` (the patterns for `95-wall.sh`), `remote/units/romper-web.service`, and `tests/stream_smoke.py` (its `Host` class and `relay_server`).

## Rules for every change

- Work on the branch `feat/machine-wall`, cut from `main` after the docs PR that adds this brief has merged.
- Follow test-driven development for each unit below. Write the test, run it, and see it fail for the stated reason. Then write the smallest code that makes it pass. Record the failing run and the passing run for the PR.
- Test what a caller can observe, such as JSON returned, headers, a socket reply, or a request sent to a fake ntfy. Do not assert on private helpers.
- Add no new dependency. `pyproject.toml` and `uv.lock` stay unchanged.
- Keep comments only for a reason the code cannot show.
- Use the placeholders `HOST`, `HOSTNAME`, `TAILNET_HOST`, `example.com`, and `TOPIC` in every tracked file and every PR comment. Never print a topic, a token, or a value from `romper.toml`.
- Never write to `/home/romper/.claude` or `/home/romper/.codex`. The owner wires the hooks.
- Run `make check` before each push.
- If a fact in this brief is wrong when you test it, such as a payload field or a systemd property, trust what you observed. Fix the code and correct `docs/wall-design.md` in the same PR, and list the correction in your report.

## Files

### Create

| Path | Contents |
| --- | --- |
| `romper/wall.py` | `MACHINES`, the readers, `backup_state`, `READERS`, `snapshot()`, and the `Wall` bundle that routes use. |
| `romper/web/thumbnail.py` | `downscale()` and a `main()` that captures, scales, and writes a PNG to stdout. |
| `romper/web/routes_wall.py` | The page route, `/romper/api/wall`, and the thumbnail route with its 2-second cache. |
| `romper/web/wall.html` | The wall page, one file with inline style and script under the CSP nonce. |
| `romper/notify.py` | `Event`, the two payload parsers, the message table, `Limiter`, `publish()`, `recent()`, the relay server, the socket client, and `wiring()`. |
| `romper/commands/notify.py` | The `romper notify` subcommands listed below. |
| `remote/units/romper-notify.service` | The root relay unit, as given below. |
| `remote/install.d/95-wall.sh` | Installs or disables the relay and checks that the wall answers. |
| `docs/notify.md` | How the owner creates a topic, stores it, subscribes on the phone, wires each hook, and checks with `status` and `recent`. |
| `tests/test_wall.py` | Reader, backup-state, and snapshot tests. |
| `tests/test_wall_web.py` | Route, header, cache, and CSP tests through the ASGI app. |
| `tests/test_notify.py` | Parser, message, limiter, publisher, relay, hook, wiring, and config tests. |
| `tests/fixtures/notify/` | `claude-permission.json`, `claude-idle.json`, `claude-other.json`, `codex-turn-complete.json`, `codex-other.json`, and `ntfy-poll.jsonl`. |
| `tests/wall_smoke.py` | The `[mac]` Playwright script with a `--local` mode and a `HOST` mode. |
| `.agents/skills/verify-romper/features/wall.md` | The Level 3 recipe for the wall and pushes, from the real `--help` output. |

Do not create `romper/web/assets/` or `remote/hooks/`. The design replaced both, and `docs/plan.md` already says so.

### Change

| Path | Change |
| --- | --- |
| `romper/web/server.py` | `create_app(database, *, wall=None)` adds the wall routes. `/romper` redirects with 307 to `/romper/`. `/romper/` serves the wall. |
| `remote/units/romper-web.service` | Add `BindReadOnlyPaths=/tmp/.X11-unix` in turn 1. The host repro in turn 2 keeps the line or removes it. |
| `romper/config.py` | Add `NotifyConfig(server="https://ntfy.sh", token=False)`, `Config.notify`, and `ROMPER_NOTIFY_CONFIGURED` in `Config.env()`. Accept only `https://` servers with no path, query, or user info. |
| `config/romper.example.toml` | Add a commented `[notify]` section with `server` and `token`. |
| `tests/test_usage_web.py` | `/romper` now returns 307 to `/romper/`, and `/romper/` returns 200. Keep every other assertion. |
| The existing config tests | Add `[notify]` cases next to the backup ones. |
| `remote/uninstall.sh` | Change it only if it does not already remove every owned unit. Treat the ntfy secrets exactly like the backup secrets. |
| `docs/threat-model.md` | Add the relay socket and the web process's screen access. Neither opens a new door to root. |
| `README.md` | Add a short "Wall and notifications" section that links `docs/notify.md`, and update the status line to slice 7. |
| `.agents/skills/verify-romper/SKILL.md` and `features/README.md` | Point the wall row at `features/wall.md` and drop "currently BLOCKED" for slice 7. |
| `.agents/skills/verify-romper/references/planned-slices.md` | Mark slice 7 implemented and link the recipe, as slices 5 and 6 are. |
| `docs/plan.md` | Edit slice 7 only where the build differs from it. |

### Do not change

- `romper/mcp/`. The relay is not an MCP route, and `capture.py` stays as it is.
- `romper/backup.py`, `romper/commands/backup.py`, and the backup units. The wall reads backup state from systemd.
- `romper/usage/` and `romper/web/usage.html`. The wall only calls `Ledger(..., read_only=True).report()`.
- `romper/provision/cloudflare.py`. The `/romper/*` path rule already exists.
- `remote/install.d/10-base.sh` through `90-usage.sh`, `remote/host-diff.sh`, and the nftables rule. The relay opens no TCP port.
- `catalog/`, `pyproject.toml`, `uv.lock`, and `remote/versions.env`.
- Anything for slice 8.

## Interfaces to build

### Wall

`Wall` holds `readers: Mapping[str, Callable[[], dict | list]]`, `capture: Callable[[], bytes]`, and `clock: Callable[[], datetime]`. `Wall.default(database)` builds the real ones. Tests pass fakes. `snapshot(wall)` returns the JSON in the design's data shape. It calls each reader once. When a reader raises `OSError`, `ValueError`, `sqlite3.Error`, or `subprocess.SubprocessError`, its section is `null`. Any other error propagates.

Readers take their sources as arguments, so tests can point them at a fake `/proc` tree in `tmp_path`:

- `cpu_percent(before: str, after: str) -> float` and `memory(meminfo: str) -> tuple[int, int]` are pure. Used memory is `MemTotal` minus `MemAvailable`, in bytes.
- `running_agents(proc: Path, uid: int, apps: Mapping[str, tuple[str, Path]]) -> list[dict]` maps each catalog id other than `chrome` to its name and installed binary from `apps.binary_path()`. A process matches when its real user id is `uid` and its `exe` link, or its `argv[0]` or `argv[1]`, resolves to that binary. Unreadable process entries are skipped. The result is sorted by name, one entry per app. If `apps.read_state()` cannot be read as `romper`, use each recipe's pinned version and say so in the report.
- `usage_today(database: Path, now: datetime) -> dict` reads today's UTC totals for `machine="host"`. Pass `start` and `end` for today's UTC midnight and the next one. `Ledger.report()` falls back to the whole month when they are missing. `tokens` is the sum of the four counts. `cost_usd` is `None` when nothing is priced.
- `backup_state(configured: bool, service: dict[str, str], timer: dict[str, str]) -> dict` follows the state table in the design. `last_finished` and `next_run` are ISO UTC strings or `None`. The reader around it runs `systemctl show UNIT --timestamp=utc --property=...` once for each unit.

### Routes

| Route | Response |
| --- | --- |
| `GET /romper/` | `wall.html` with a fresh nonce. Same headers as the usage page, and the CSP adds `img-src blob:`. |
| `GET /romper/api/wall` | The snapshot JSON, `Cache-Control: no-store`. The readers run in a worker thread. |
| `GET /romper/api/wall/machines/{machine}/thumbnail` | 200 `image/png` with `Cache-Control: no-store` and `X-Romper-Captured-At`. 404 for an id not in `MACHINES`. 503 with `{"error": "desktop unavailable"}` when capture fails. |

The thumbnail cache returns the previous capture when it is less than 2 seconds old. One `anyio.Lock` makes concurrent requests share one capture. The real capture runs `[sys.executable, "-I", "-m", "romper.web.thumbnail", "--max-width", "640"]` through `desktop.as_desktop_user(argv, desktop.current_env())` with a 10-second timeout.

`downscale(bgra: bytes, width: int, height: int, max_width: int) -> tuple[bytes, int, int]` returns RGB bytes and the new size. The step is `ceil(width / max_width)`. Output pixel `(x, y)` is input pixel `(x * step, y * step)`. Use `memoryview(...).cast("I")` row slices and `bytearray` slice assignment for the BGRA to RGB swap. Do not loop over pixels in Python.

### Page

- Fetch `/romper/api/wall` every 10 seconds and the thumbnail every 5 seconds, only while `document.visibilityState` is `visible`. Stop both timers on `visibilitychange` to hidden, and fetch at once when the tab becomes visible again.
- Load the thumbnail with `fetch`, show it from `URL.createObjectURL`, and revoke the previous URL. Put the capture time from `X-Romper-Captured-At` in an element with `data-captured-at` set to the ISO value, and show it as local `HH:MM:SS`.
- The thumbnail and an **Open desktop** link both go to `desktop_url` in the same tab.
- Tile labels are one word each: `CPU`, `Memory`, `Agents`, `Today`, `Backup`. Write no helper text or taglines. A `null` section shows `unknown`. An incomplete cost shows the priced subtotal, marked the same way the usage page marks it. `Today` links to `/romper/usage`.
- Write every value with `textContent`. Never use `innerHTML` with data.
- Copy the theme variables and the theme switch from `usage.html`, and use the same `romper-usage-theme` key.
- Keep the last good data on screen when a fetch fails, and show one alert line.

### Notifications

The command surface is fixed:

```text
romper notify configure                 [host] As root. Asks for each missing ntfy secret.
romper notify serve                     [host] As root. The relay that romper-notify.service runs.
romper notify hook claude               [host] Claude Code Notification hook. Reads stdin.
romper notify hook codex PAYLOAD        [host] Codex notify program. Reads its last argument.
romper notify status [--json]           [host] Configured, relay active, hooks wired.
romper notify recent [--since 10m] [--json]   [host] As root. Recent messages on the topic.
```

- `configure` stores `ntfy-topic` with `host.secret`. It asks for `ntfy-token` only when `[notify] token = true`. It rejects a topic that does not match `[A-Za-z0-9_-]{1,64}`.
- `hook` reads at most 1 MiB, sends one `Event` line to `/run/romper-notify/notify.sock` with a 3-second limit, prints nothing on stdout, and exits 0 in every case. It sends nothing for a payload that maps to no event.
- `serve` follows the relay protocol in the design. Read `hostname` and `[notify]` from `/etc/romper/romper.toml` and the secrets from `/etc/romper/secrets/`.
- `publish()` sends `POST {server}/{topic}` with the machine id as the body and the headers `Title` and `Click: https://HOSTNAME/`, plus `Authorization: Bearer TOKEN` when a token exists. A response outside 2xx raises `NotifyError`, and the message never contains the topic or the token.
- `recent()` calls `GET {server}/{topic}/json?poll=1&since=DURATION` and returns `time`, `title`, and `click` for each `message` event. Confirm the endpoint against the ntfy documentation before you write the test.
- `wiring(home)` returns `{"claude": bool, "codex": bool}`. Claude counts as wired when any `hooks.Notification[*].hooks[*].command` in `home/.claude/settings.json` splits with `shlex` into `romper notify hook claude`, by bare name or as `/opt/romper/bin/romper`. Codex counts as wired when the top-level `notify` list in `home/.codex/config.toml` is that command for `codex`. Missing or malformed files count as not wired.

The message table is the only place push text lives:

| Agent and kind | Title |
| --- | --- |
| `claude`, `permission` | `Claude Code needs permission` |
| `claude`, `idle` | `Claude Code is waiting for you` |
| `codex`, `turn-done` | `Codex is waiting for you` |

The relay unit is the following file. Keep it unless the host proves a line wrong.

```ini
[Unit]
Description=romper notification relay
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=root
Group=romper
UMask=0007
EnvironmentFile=/etc/romper/romper.env
RuntimeDirectory=romper-notify
RuntimeDirectoryMode=0750
ExecStart=/opt/romper/bin/romper notify serve
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
CapabilityBoundingSet=
AmbientCapabilities=
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true

[Install]
WantedBy=multi-user.target
```

`95-wall.sh` mirrors `70-backup.sh`. When `ROMPER_NOTIFY_CONFIGURED` is not `true`, it disables `romper-notify.service` if romper owns it, logs one line, and goes on to the wall check. Otherwise it runs `romper notify configure`, installs the unit with `unit`, enables and restarts it, and waits up to 10 seconds for the socket to exist as `root romper 660`. Last, it runs `runuser -u romper -- curl -fsS -o /dev/null --max-time 5 "http://127.0.0.1:$ROMPER_WEB_PORT/romper/api/wall"` with the same retry loop as `90-usage.sh`.

## Turn 1: build and prove locally

Make no change to the host in this turn.

1. Run `make check` on the fresh branch and keep the log as the baseline.
2. **Repro.** Add a test in `tests/test_wall_web.py` that `GET /romper/` returns 200 HTML containing `id="wall"`. Run it. It must fail because the route returns 307 to `/romper/usage`. Update the redirect test in `tests/test_usage_web.py` to the new contract in the same step.
3. **Readers.** Write tests first for `cpu_percent`, `memory`, `running_agents` (a fake `/proc` with a matching process, one owned by another user, one script run through an interpreter, one `chrome`, and one with a broken `exe` link), `usage_today` (a real `Ledger` in `tmp_path` and a fixed `now` of 2026-11-15T12:00Z, with records for `host` today, `host` on 2026-11-14 and 2026-11-03, and `sync-mac` today, where only the `host` record from today counts), and one `backup_state` case per row of the state table, plus `running` winning over `paused`. Build `romper/wall.py` until they pass.
4. **Snapshot.** Test that a reader raising `OSError` gives `null` for its section and keeps the others, and that the JSON keys match the design exactly. Make it pass.
5. **Scaling.** Test `downscale` on a small synthetic BGRA frame with known colors. Expect the output size and the color at each sampled position from the rule above. Also test that a frame narrower than `max_width` keeps its size. Build `romper/web/thumbnail.py`.
6. **Routes.** With a fake `Wall`, test the snapshot route, the 404, the 503, `no-store`, the CSP with `img-src blob:` and a nonce, the trusted-host rule, and the cache. Two requests within 2 seconds give one capture and the same `X-Romper-Captured-At`. A request after the clock moves 2 seconds gives a new capture. Build `romper/web/routes_wall.py` and wire it into `server.py`.
7. **Notifications.** Build the fixtures before the parsers. For Codex, read the notify payload type in the `codex-rs` source at the tag for the pinned 0.163.0 release, and cite the file and commit in the PR. For Claude Code, read the hooks reference for the `Notification` input. Mark both fixtures as built from source and docs until turn 2 replaces them with checks against real payloads. Then write the tests for the parsers, the message table (no fixture text, cwd, or session id may appear in any push field), `Limiter` with a fake clock, `publish` and `recent` with a fake `urlopen`, the relay over a socket in `tmp_path` (accepted event, oversized line, extra field, and a peer whose user id is not allowed), `hook` exiting 0 with no stdout when the socket is missing, `wiring`, and `[notify]` parsing. Build `romper/notify.py` and `romper/commands/notify.py` until they pass.
8. **Install.** Add `romper-notify.service`, the `BindReadOnlyPaths` line in `romper-web.service`, `95-wall.sh`, the config example, and any uninstall change. `make check` runs ShellCheck on the new script.
9. **Page.** Build `wall.html`. Build `tests/wall_smoke.py --local --out DIR`. It serves the real app on loopback with a fake `Wall` whose capture returns a new PNG each call and whose agent list holds the name `<img src=x onerror="window.__xss=1">`. In every theme at 1440, 1024, and 390 pixels wide, it requires that `data-captured-at` advances between two reads 6 seconds apart, no horizontal scroll, text contrast of at least 4.5:1, no console or CSP errors, `window.__xss` unset, the link `href` equal to `/`, and `unknown` for a `null` section. It then brings a second tab to the front and requires zero thumbnail requests from the first tab over 12 seconds. It saves a screenshot per size.
10. **Docs.** Write `docs/notify.md` and the other doc changes in the table. Write `features/wall.md` from the real `--help` output of `romper notify` and `tests/wall_smoke.py`.
11. Run `make check` and the local smoke. Commit in this order, each commit green: wall core, routes and page, notifications, install, docs. Push, and open a draft PR titled `feat(wall): add the machine wall and waiting pushes`. Its body opens with `## Why`, which states the goal above.
12. Post a PR comment with the Level 1 proof in the verify skill's format, plus the local screenshots after you review them. Say that Level 3 has not run.
13. Ask the owner to do the following before turn 2, then stop:
    - Add a `[notify]` section to `romper.toml`.
    - Store the topic from a private terminal with hidden input: `ssh -t HOST 'read -rsp "ntfy topic: " t && printf "%s\n" "$t" | sudo -n install -m 0600 -o root -g root /dev/stdin /etc/romper/secrets/ntfy-topic'`. Store `ntfy-token` the same way when `token = true`. `docs/notify.md` explains how to pick a long random topic.
    - Subscribe to the topic in the ntfy phone app.
    - Confirm that you may drive the host desktop, start every installed catalog agent for the agent check, and run Claude Code and Codex once each to capture a real waiting event. Those two runs use the owner's signed-in accounts and a small amount of their plan usage.

## Turn 2: prove on the host

Run every step inside one host session from `references/host-session.md`. Check every exit code. Keep raw output in `.proof/` and publish only reviewed assertions.

1. **Repro on the old deploy, before setup.**
   - As `romper`, `curl` the loopback web port at `/romper/`. Require a 307 to `/romper/usage`.
   - Run the existing `romper.mcp.capture` module as `romper` through `systemd-run --wait --pipe --collect` with the same sandbox properties as `romper-web.service`, and with `DISPLAY` and `XAUTHORITY` taken from the desktop session. Record whether it fails. Run it again with `-p BindReadOnlyPaths=/tmp/.X11-unix` and require a PNG. If the first run already succeeds, remove `BindReadOnlyPaths` from the unit and say so in the report.
   - Search the pinned Claude Code binary for the field names that the Claude fixtures use, such as `notification_type` and `permission_prompt`, without running it. Fix the fixtures and parsers if a name is missing.
2. **Deploy.** `[mac]` Run `./setup HOST` from this checkout. It must not prompt for the topic. Record the deployed commit.
3. **Access.** `curl -sI https://HOSTNAME/romper/`, `/romper/api/wall`, and the thumbnail URL must each return a redirect to the Access login. As `nobody` on the host, `curl -m 3` to the web port must be refused.
4. **Wall.** Run `tests/wall_smoke.py HOST --out DIR`. It reuses the relay from `tests/stream_smoke.py`. It must show the following, each checked against an independent readback over SSH:
   - The capture time advances between two reads 6 seconds apart, and the image is at most 640 pixels wide with more than one color.
   - `memory_total_bytes` equals `MemTotal` from `/proc/meminfo`, and `cpu_percent` is from 0 to 100.
   - The backup state matches what `systemctl show` prints for both units.
   - Today's tokens match `romper usage show` for `host` and the same UTC day.
   - For every agent in `romper apps list --json` that is installed, the script requires the wall to list it within 20 seconds. If the agent is not already running, the script starts it first. A GUI app starts with `romper apps launch ID`. A CLI starts as `romper` inside a run-created `tmux` session. The script then closes only the windows and `tmux` sessions it created, by recorded PID or session name. The report names each agent and its result.
   - The **Open desktop** link points at `/`, and the stream port serves the desktop client.
   - Screenshots at 1440, 1024, and 390 pixels wide.
5. **Pushes.**
   - As `romper`, pipe `tests/fixtures/notify/claude-permission.json` into `romper notify hook claude`. Require exit 0 and empty stdout.
   - As root, run `romper notify recent --since 2m --json`. Require one new message with the title `Claude Code needs permission`. Compare its click link with `https://` plus the configured hostname inside the host process, and publish only the result.
   - Send the same event again at once. Require that `recent` still shows one message for Claude, because of the rate limit.
   - Run `romper notify hook codex` with the Codex fixture and require one `Codex is waiting for you` message.
   - Require the socket to be `root romper 660` and the topic file to be `root 600`. A connection as `nobody` must fail with a permission error. `journalctl -u romper-notify` must not contain the topic. Count the matches inside the host process.
   - Capture one real event per agent. As `romper`, in a run-created `tmux` session and a run-created scratch folder, start Claude Code with `--settings FILE`. `FILE` is a run-created settings file whose `Notification` hook saves stdin to the scratch folder. Ask Claude Code to run a shell command, so it stops at a permission prompt. Start Codex with a `-c notify=[...]` override that saves its argument the same way, and give it a one-line task so it finishes a turn. Read each pinned version's `--help` first to confirm the flag names. Compare the saved payloads with the fixtures. If a field differs, fix the fixture and the parser test first, see the test fail, then fix the parser. Pipe each saved payload into the real `romper notify hook` and require its push in `romper notify recent`. Delete the saved payloads after the check, because they can hold prompt text. If an agent is not signed in, report its real-event check as BLOCKED.
   - Record `romper notify status --json` as `romper`, whatever it reports. Do not wire the hooks yourself.
6. **Owner checks.** Ask the owner to confirm two things. The push arrived on the phone and a tap opened the desktop. The wall at `https://HOSTNAME/romper/` opened the desktop with one click after the Access sign-in. If the owner wired the hooks, ask them to trigger one real Claude Code permission prompt and confirm its push. Report each check as confirmed, or as not run with the reason.
7. **Cleanup.** Remove the fixtures you copied to the host, and close only the windows your run opened. Finish the host session. The host diff may show only `romper-notify.service` and its enable link, the changed `romper-web.service`, and no new TCP or UDP socket, package, nftables change, or Tailscale serve change.
8. Post the Level 3 PR comment in the verify skill's format, with the sanitized screenshots attached. Fetch the comment and confirm that each attachment has a remote URL. Update docs where the build differs from the plan. Push, keep the PR a draft, and stop.

## Turn 3: reserve

Use this turn only to fix a failed check from turn 2, or to finish an owner check that was still pending. Rerun the failed step and every step after it, then post a new proof comment at the new head.

## Done means

- `make check` passes locally and in CI at the final head.
- Every unit above has a test that failed first for the stated reason and passes now.
- The Level 3 comment shows the Access redirects, the refused loopback request, an advancing capture time, the independent readbacks for health, backup, usage, and every installed agent, a push read back from the configured topic for a real payload from each of Claude Code and Codex, the rate limit, the socket and secret permissions, the clean journal, and a host diff that passes.
- The two owner checks are confirmed, or listed as not run with the reason.
- `docs/notify.md`, `docs/threat-model.md`, `README.md`, the verify skill files, and any corrected design facts are in the PR.
- The PR is a draft. You did not merge it or mark it ready.

## Report

End each turn with a short report to the owner in plain English. Give the PR link, what passed, what failed, what is blocked and why, any fact in this brief that turned out wrong, and what the owner must do next. Then stop.

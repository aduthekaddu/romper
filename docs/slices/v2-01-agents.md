# Multi-agent catalog, sign-in checks, and hooks

v1 installed five coding CLIs (`claude-code`, `codex`, `grok`, `opencode`, `hermes`) and wired waiting pushes only for Claude Code and Codex. It also checked Codex sign-in by testing only whether `~/.codex/auth.json` existed on disk. This slice removes vendor lock-in across the catalog, sign-in checks, notifications, and usage collection, and closes [#18](https://github.com/aduthekaddu/romper/issues/18).

## Expand the catalog and verify logins

- Add pinned Ubuntu 24.04 x86_64 recipes in `catalog/agy.toml` for the Google Antigravity CLI (`agy`) and `catalog/cursor-agent.toml` for the Cursor CLI (`cursor-agent`). Pin each download by version and SHA256, disable built-in auto-updaters, and add desktop launchers on the `romper` account's `PATH`.
- Replace file-existence checks in `romper/apps.py` with active or token-expiry sign-in checks for `[host] romper apps list` and `[host] romper apps list --json`. See the [pinned Codex login check](https://github.com/openai/codex/blob/rust-v0.163.0/codex-rs/cli/src/login.rs#L2311) for why a saved file alone does not prove a usable session.
- For each catalog CLI (`claude`, `codex`, `grok`, `opencode`, `hermes`, `cursor-agent`, `agy`), check token expiry or run the tool's non-interactive status check as `romper` with a short timeout. Report `signed in` when valid, `needs sign-in` when missing, expired, or rejected, and `unknown` when the check cannot run. Keep credential values out of command output and logs.
- Widen `romper/notify.py` and `[host] romper notify hook AGENT` so every catalog agent (`claude`, `codex`, `grok`, `opencode`, `hermes`, `cursor-agent`, `agy`) and a generic `custom` agent key can send `permission`, `idle`, `turn-done`, and `failed` events through `/run/romper-notify/notify.sock`. Update `[host] romper notify status` to report hook and notify wiring across all installed agents without editing their config files.
- Add usage parsers in `romper/usage/parsers/` for `agy` and `cursor-agent` where local session files record token counts, so `[host] romper usage refresh` and `[mac] uv run --locked romper sync` ingest them alongside existing agents. Keep unverified or absent counts as `unknown` in `/var/lib/romper/usage/usage.sqlite3`.
- Update `docs/apps.md`, `docs/notify.md`, and `docs/usage.md` with the new catalog IDs, sign-in checks, and hook commands.

## Prove catalog parity and sign-in checks

1. Cover valid logins, expired tokens, logged-out files, and timed-out status checks across all seven CLIs in `tests/test_apps.py`. Cover event parsing, rate limiting, and title formatting for every agent in `tests/test_notify.py`.
2. On the Ubuntu host, run `[mac] ./setup HOST`, then run `[host] sudo romper apps list --json --verify`. Confirm that `agy` and `cursor-agent` install with matching SHA256 digests alongside the existing catalog apps.
3. Exercise a working login, an expired or revoked login file, and an offline check for `codex` ([#18](https://github.com/aduthekaddu/romper/issues/18)) and the other installed CLIs. Confirm that `[host] romper apps list --json` matches what each CLI reports at start-up.
4. Feed a waiting or turn-complete payload for each catalog agent into `[host] romper notify hook AGENT` and read back the delivered pushes with `[host] sudo romper notify recent --since 10m --json`.

Follow [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and post the sanitized readbacks and host diff in the pull request comment.

# Apps

`[host]` marks a command on the Ubuntu machine. `[mac]` marks a command on the Mac.

setup installs the apps listed under `[apps]` in `romper.toml`. The default is all of them. Each recipe in [catalog/](../catalog/) pins a version and the SHA256 of its download. setup refuses a download that does not match.

- Desktop apps are Google Chrome, Claude, ChatGPT with Codex, Cursor, and Hermes Desktop.
- CLIs are Claude Code (`claude-code`), Codex (`codex`), OpenCode (`opencode`), Grok Build (`grok`), Hermes Agent (`hermes`), Google Antigravity (`agy`), and Cursor CLI (`cursor-agent`). Run Claude Code as `claude` in a terminal.

Each app gets a dock icon. A CLI icon opens a terminal. The CLIs are on the `romper` account's `PATH` only.

The apps do not update themselves. romper turns their updaters off and keeps their vendors' apt sources out. To move a pin, change the recipe's version and SHA256 together, run `[mac] ./setup HOST`, then update on the host.

setup installs an app that is missing or incomplete. It does not change the version of an app it has already recorded. `[host] romper apps update` does that.

- `[host] romper apps update --all` moves every recorded app to the version its recipe pins.
- `[host] romper apps list` shows each app's version, whether it matches its recipe, whether you have signed in, and what keeps its sandbox on. Add `--json` for the details, or `--verify` to hash every binary again.
- `[host] romper apps launch ID` opens an app on the desktop and waits for its window.
- `[host] romper apps remove ID` removes an app and the packages its install added that nothing else needs. Files in the app's settings folders stay.

## Sign in

Open each app from the dock and follow its sign-in prompts. Hermes signs in to a model provider. Run `hermes setup` in a terminal.

Run `[host] romper apps list` or add `--json` to check CLI sign-ins. romper checks token expiry or runs a short status command as the `romper` user. It reports `signed in` for a valid check and `needs sign-in` when credentials are missing, expired, or rejected. It reports `unknown` when a check times out, the service is unreachable, or the credential has no expiry and the CLI cannot confirm it. The output contains only the result of the sign-in check.

Apps store credentials in the desktop keyring or in the `romper` home directory. Anyone who controls the `romper` account can use them.

Hermes Desktop has no published Linux build. setup builds it from the same pinned Hermes commit as the CLI, as the `romper` user, and installs the result where only root can change it.

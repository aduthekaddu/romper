# Apps

`[host]` marks a command on the Ubuntu machine. `[mac]` marks a command on the Mac.

setup installs the apps listed under `[apps]` in `romper.toml`. The default is all of them. Each recipe in [catalog/](../catalog/) pins a version and the SHA256 of its download. setup refuses a download that does not match.

- Desktop apps are Google Chrome, Claude, ChatGPT with Codex, Cursor, and Hermes Desktop.
- CLIs are Claude Code (`claude`), Codex (`codex`), OpenCode (`opencode`), Grok Build (`grok`), and Hermes Agent (`hermes`).

Each app gets a dock icon. A CLI icon opens a terminal. The CLIs are on the `romper` account's `PATH` only.

The apps do not update themselves. romper turns their updaters off and keeps their vendors' apt sources out. To move a pin, change the recipe's version and SHA256 together, run `[mac] ./setup HOST`, then update on the host.

setup installs an app that is missing or incomplete. It does not change the version of an app it has already recorded. `[host] romper apps update` does that.

- `[host] romper apps update --all` moves every recorded app to the version its recipe pins.
- `[host] romper apps list` shows each app's version, whether it matches its recipe, whether you have signed in, and what keeps its sandbox on. Add `--json` for the details, or `--verify` to hash every binary again.
- `[host] romper apps launch ID` opens an app on the desktop and waits for its window.
- `[host] romper apps remove ID` removes an app and the packages its install added that nothing else needs. Files in the app's settings folders stay.

## Sign in

Open each app from the dock and sign in once. A CLI's sign-in opens Chrome on the desktop. `romper apps list` shows `needs sign-in` until you have. Hermes signs in to a model provider. Run `hermes setup` in a terminal.

The apps keep their sign-ins in a keyring that opens with the desktop session without a password. The CLIs keep theirs in files in the `romper` home directory. Anyone who controls the `romper` account can read them.

Hermes Desktop has no published Linux build. setup builds it from the same pinned Hermes commit as the CLI, as the `romper` user, and installs the result where only root can change it.

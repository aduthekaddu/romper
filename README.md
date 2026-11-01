# romper

A remote desktop where you and your agents work on a whole Linux machine from a browser.

romper sets up an Ubuntu machine with a full desktop, streams it to your browser behind Cloudflare Access, and installs agent apps such as Claude Desktop, ChatGPT/Codex, Cursor and Hermes, along with their CLIs. Agents on other machines can drive the desktop through a computer-use MCP server over Tailscale. romper also keeps encrypted backups and tracks usage and cost across your agents and machines.

Status: early development. The desktop node, app catalog, encrypted backup, computer-use MCP server, and usage ledger are implemented through slice 6. Slice 7, the machine wall and phone pushes, is in progress. Live backup installation and usage proof are pending. See [docs/plan.md](docs/plan.md) for the slices and [docs/decisions.md](docs/decisions.md) for the reasons behind them.

## Install

`[mac]` marks a command you run on your Mac, and `[host]` one you run on the Ubuntu machine.

You need:

- An Ubuntu 24.04 x86_64 machine you can reach over SSH as a user with sudo, for example `ubuntu@HOST`.
- A domain on Cloudflare. The desktop gets an address in it, such as `romper.example.com`.
- [uv](https://docs.astral.sh/uv/) on your Mac.

1. `[mac]` Copy `config/romper.example.toml` to `romper.toml` in this folder and fill it in. Git ignores `romper.toml`.
2. In the Cloudflare dashboard, open **My Profile**, then **API Tokens**, and create a custom token with these permissions, limited to your account and your zone:
   - Account, Access: Apps and Policies, Edit
   - Account, Access: Organizations, Identity Providers, and Groups, Edit
   - Account, Cloudflare Tunnel, Edit
   - Zone, Zone, Read
   - Zone, DNS, Edit
3. `[mac]` Run setup and paste the token when it asks:

   ```sh
   ./setup ubuntu@HOST
   ```

   setup sends the token to the host, which keeps it in `/etc/romper/secrets/`, readable by root only. setup never writes it on your Mac. On a host without Tailscale, setup also asks for a Tailscale auth key. Run setup again at any time to update the host. It asks only for what the host does not have yet.
4. Open `https://HOSTNAME` in your browser. Cloudflare Access sends a code to the email in `romper.toml`. After you enter it, the desktop fills the window.
5. Sign in to each app once, on the desktop. See [Apps](#apps).

### Root access for agents

With `agent_root = true` in `romper.toml`, the `romper` account gets passwordless sudo and polkit approval, so agents on the desktop can administer the machine. Anyone who passes Access, holds an MCP token, or controls the `romper` account then has root on the host. It is off by default.

### Apps

setup installs the apps listed under `[apps]` in `romper.toml`, all of them by default. Each one has a recipe in [catalog/](catalog/) that pins its version and the SHA256 of its download, and setup refuses a download that does not match.

- Desktop apps: Google Chrome, Claude, ChatGPT (with Codex), Cursor and Hermes Desktop.
- CLIs: Claude Code (`claude`), Codex (`codex`), OpenCode (`opencode`), Grok Build (`grok`) and Hermes Agent (`hermes`).

Each app gets an icon in the dock. A CLI's icon opens it in a terminal. The CLIs are on the `romper` account's PATH only, so other accounts on the host keep their own versions.

The apps do not update themselves: romper turns their updaters off and keeps their vendors' apt sources out. To update, change a recipe's version and SHA256 together, run `./setup HOST`, then:

- `[host]` `romper apps update --all` moves every app to the version its recipe pins. setup itself never changes an installed app's version.
- `[host]` `romper apps list` shows each app's version, whether it matches its recipe, whether you have signed in, and what keeps its sandbox on. Add `--json` for the details, or `--verify` to hash every binary again.
- `[host]` `romper apps launch ID` opens an app on the desktop and waits for its window.
- `[host]` `romper apps remove ID` removes an app and the packages its install added that nothing else needs. Your files in the app's settings folders stay.

#### Sign in

Open each app from the dock and sign in once. A CLI's sign-in opens Chrome on the desktop. `romper apps list` shows `needs sign-in` until you have. Hermes signs in to a model provider: run `hermes setup` in a terminal.

The apps keep their sign-ins in a keyring that opens with the desktop session without a password, and the CLIs keep theirs in files in the `romper` home folder. Anyone who controls the `romper` account can read them.

Hermes Desktop has no published Linux build, so setup builds it from the same pinned Hermes commit as the CLI, as the `romper` user, and installs the result where only root can change it.

### Computer-use MCP

Agents on your Mac can drive the desktop over Tailscale with their own revocable bearer tokens. See [Connect an agent to the desktop](docs/mcp.md) for setup and the [threat model](docs/threat-model.md) for the access a token grants.

### Usage

Open `https://HOSTNAME/romper/usage` for token counts and API-equivalent cost by hour, day, or month. The host refreshes on a timer. `[mac]` Run `romper sync https://TAILNET_HOST:8443` when you want to add the Mac's local records. Sync prompts for a dedicated usage token and installs no Mac schedule. See [Track agent usage](docs/usage.md) for quotas, monthly plan values, and source limits.

Cursor's local transcripts have no verified token counts, so its usage and quota remain `unknown`. Hermes exposes cumulative totals without per-call timestamps, so its historical hourly allocation remains `unknown`.

### Wall and notifications

Open `https://HOSTNAME/romper/` to see the desktop thumbnail, CPU and memory, the running agents, today's usage and the backup state. One click opens the desktop. To get a phone push when Claude Code or Codex waits for you, see [Get a phone push when an agent waits](docs/notify.md).

### Day to day

- `[host]` `romper stop` stops streaming and keeps it off across reboots. The desktop session and its apps keep running. From the Mac, run it as `ssh ubuntu@HOST romper stop`.
- `[host]` `romper start` starts streaming again.
- `[host]` `romper backup now` creates an encrypted snapshot. See [Backup](docs/backup.md) for setup, retention and restores.
- `[mac]` `uv run romper uninstall ubuntu@HOST` removes the units, the firewall table, `/opt/romper`, and the sudoers and polkit files that setup created, and nothing else of the same name. Add `--cloudflare` to also delete the Access app, tunnel and DNS record setup created. It leaves the ones setup reused, and it always keeps the account's Zero Trust team and one-time PIN login, which other Access apps may use. The `romper` account, its home folder, the packages romper installed, and Tailscale stay.

### What setup changes on the host

- The `romper` account, which runs the desktop, and `romper-tunnel`, which runs cloudflared.
- The packages listed in `/var/lib/romper/packages`, installed without recommended extras.
- `/var/lib/romper`, where setup records each account, unit, firewall table, root-access file, `/etc/romper` folder and Tailscale apt file it creates. Setup refuses to reuse `/etc/romper` or overwrite a Tailscale apt file without its ownership record. With `--cloudflare`, uninstall removes only romper's known files from `/etc/romper` and removes its folders only when empty. It keeps any other files and leaves Tailscale's apt files in place.
- `/opt/romper`, `/etc/romper`, and the units `romper-desktop`, `romper-stream`, `romper-firewall` and `romper-tunnel`.
- With `[backup]`, the pinned restic binary, `romper-backup` and `romper-restore-check` services and timers, their owned schedule and repository overrides, and private state in `/var/lib/romper/backup`. Backup credentials and the encryption key stay in `/etc/romper/secrets`. Uninstall preserves the repository, credentials, key and backup state.
- The apps: their packages and the packages those need, `/opt/romper/apps`, and `/var/lib/romper/apps.json`, which records what each app's install added. For the vendors' packages, `/etc/default/google-chrome`, `/etc/default/claude-desktop` and `/etc/default/chatgpt`, which keep each vendor from adding its apt source, and the AppArmor profiles and apt keyrings those packages install. `romper apps expected` lists those profiles and keyrings.
- `/etc/profile.d/romper-apps.sh`, which puts the CLIs on the `romper` account's PATH, and two AppArmor profiles that each let one binary use user namespaces for its sandbox: `romper-hermes-desktop` for Hermes Desktop, and `romper-codex-bwrap` for the bubblewrap that Codex runs its commands in, which only root and `romper` may run.
- In the `romper` home folder: the Hermes checkout in `~/.hermes`, the keyring, and the dock's record of the launchers it added.
- The `romper-mcp` service, a protected loopback MCP port, a root-private Unix socket, and one owned Tailscale Serve HTTPS entry. Token hashes stay under `/etc/romper/secrets/`; the audit log is `/var/log/romper/mcp-audit.jsonl`. Uninstall preserves hashes and audit records.
- The `romper-web` service, its protected loopback port, the host-only `romper-usage` service and timer, and the private usage ledger under `/var/lib/romper/usage`. The existing Tailscale entry also carries scoped usage sync. Uninstall preserves the ledger.
- With `[notify]`, the root `romper-notify` service and its Unix socket in `/run/romper-notify`. The ntfy topic and token stay in `/etc/romper/secrets`. Uninstall removes the service and keeps the secrets.
- An nftables table, `inet romper`. It lets only `romper` and `romper-tunnel` connect to romper's loopback ports. It changes no other table.
- With `agent_root = true`, `/etc/sudoers.d/romper` and `/etc/polkit-1/rules.d/49-romper.rules`.

romper leaves every other service, port, firewall rule, and Tailscale setting alone. The host comparator rejects the MCP Serve addition. Compare that exact entry separately, then compare the other sections as described in the [host verification session](.agents/skills/verify-romper/references/host-session.md). To check, `[mac]` take a snapshot of the host before and after setup and compare them:

```sh
ssh ubuntu@HOST sudo bash -s < remote/host-diff.sh > before.txt
./setup ubuntu@HOST
ssh ubuntu@HOST sudo bash -s < remote/host-diff.sh > after.txt
ssh ubuntu@HOST bash -s deps /var/lib/romper/packages < remote/host-diff.sh > deps.txt
ssh ubuntu@HOST romper apps expected > expected.txt
bash remote/host-diff.sh compare before.txt after.txt deps.txt expected.txt
```

## Develop

You need [uv](https://docs.astral.sh/uv/) 0.12 or later, [ShellCheck](https://www.shellcheck.net/) 0.11, and [gitleaks](https://github.com/gitleaks/gitleaks) 8.19 or later, the first release with `gitleaks git`. Backup integration tests also need restic on PATH. CI uses uv 0.12.10, ShellCheck 0.11.0, gitleaks 8.30.1 and restic 0.19.1. Then run:

```sh
make check
```

It runs ShellCheck, Ruff, pytest, and gitleaks over the full git history. CI runs the same target on every pull request.

To drive a host's desktop stream in Chrome, check video at three window sizes, and run `sudo` in its terminal, run this on your Mac. It needs Google Chrome:

```sh
uv run --group smoke python tests/stream_smoke.py ubuntu@HOST --out smoke/
```

To open every installed app on the desktop, screenshot each one through the stream, check its sandbox, and compare `romper apps list` with the recipes, run:

```sh
uv run --group smoke python tests/apps_smoke.py ubuntu@HOST --out smoke/
```

## License

MIT. See [LICENSE](LICENSE).

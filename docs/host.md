# The host

`[mac]` marks a command on the Mac. `[host]` marks a command on the Ubuntu machine. `HOST` is the SSH target.

## Day to day

- `[host] romper stop` stops both streams and keeps them off across reboots. The desktop session and its apps keep running. From the Mac, run `ssh HOST romper stop`.
- `[host] romper start` starts streaming again.
- `[host] romper backup now` creates an encrypted snapshot when backup is configured, unless backup is paused. See [Encrypted backup](backup.md).
- `[host] sudo romper display start` starts an extra desktop and returns its display number. Replace `DISPLAY` below with that number. Use `[host] sudo romper display list` and `[host] sudo romper display status DISPLAY` to inspect it. `[host] sudo romper display stop DISPLAY` stops that extra desktop and its apps.
- `[host] sudo romper record start --display DISPLAY` records that desktop. `[host] sudo romper record list` shows recording IDs. `[host] sudo romper record stop ID` finishes one recording. See [Desktop control](mcp.md) for playback and limits.
- `[mac] uv run romper uninstall HOST` removes the units, the firewall table, `/opt/romper`, and the sudoers and polkit files that setup created, and nothing else of the same name. Add `--cloudflare` to also delete the Access app, tunnel, and DNS record setup created. It leaves the ones setup reused. It always keeps the account's Zero Trust team and one-time PIN login, which other Access apps may use. The `romper`, `romper-tunnel`, and `romper-run` accounts, the `romper` home directory, the packages romper installed, and Tailscale stay.

## What setup changes

- The `romper` account, which runs the desktop, `romper-tunnel`, which runs cloudflared, and `romper-run`, set aside for coding runs. `romper-run` is only in its own group, never `romper` or `sudo`. Setup stops when a `romper-run` account exists that setup did not create, or when `romper-run` is in any other group.
- The packages listed in `/var/lib/romper/packages`, installed without recommended extras.
- `/var/lib/romper`, where setup records each account, unit, firewall table, root-access file, `/etc/romper` directory, and Tailscale apt file it creates. Setup refuses to reuse `/etc/romper` or overwrite a Tailscale apt file without its ownership record. With `--cloudflare`, uninstall removes only romper's known files from `/etc/romper` and removes its directories only when they are empty. It keeps any other files and leaves Tailscale's apt files in place.
- `/opt/romper`, `/etc/romper`, and the units `romper-desktop`, `romper-stream`, `romper-firewall`, and `romper-tunnel`.
- With `[backup]`, the pinned restic binary, the `romper-backup` and `romper-restore-check` services and timers, their owned schedule and repository overrides, and private state in `/var/lib/romper/backup`. Backup credentials and the encryption key stay in `/etc/romper/secrets`. Uninstall preserves the repository, credentials, key, and backup state.
- The apps, their packages, `/opt/romper/apps`, and `/var/lib/romper/apps.json`, which records what each install added. For the vendors' packages, `/etc/default/google-chrome`, `/etc/default/claude-desktop`, and `/etc/default/chatgpt` keep each vendor from adding its apt source. The AppArmor profiles and apt keyrings those packages install stay. `[host] romper apps expected` lists those profiles and keyrings.
- `/etc/profile.d/romper-apps.sh`, which puts the CLIs on the `romper` account's `PATH`, and the two AppArmor profiles the apps need. `romper-hermes-desktop` lets Hermes Desktop use user namespaces. `romper-codex-bwrap` lets the bubblewrap that Codex runs its commands in use them, and only root and `romper` may run that binary.
- In the `romper` home directory, the Hermes checkout in `~/.hermes`, the keyring, and the dock's record of the launchers it added.
- The `romper-mcp` service, a protected loopback MCP port, a root-private Unix socket, and one owned Tailscale Serve HTTPS entry. Token hashes stay under `/etc/romper/secrets/`. The audit log is `/var/log/romper/mcp-audit.jsonl`. Uninstall preserves hashes and audit records.
- Additional display and recording services, private per-display runtime state under `/run/romper/`, and recordings under `/var/lib/romper/recordings/`. The desktop dependencies include X11 input and clipboard tools, AT-SPI2, ffmpeg, and a version and SHA256 pinned agent-desktop binary. An extra display uses its own cookie and session bus. Its optional stream remains on loopback.
- The [fast lane](fast-lane.md) service and its Unix socket proxy. When you opt in, setup reserves a loopback TCP port and a tailnet UDP port. Starting the lane adds one separately recorded Tailscale Serve entry.
- The `romper-web` service, its protected loopback port, the host-only `romper-usage` service and timer, and the usage ledger under `/var/lib/romper/usage`. The existing Tailscale entry also carries usage sync. Uninstall preserves the ledger.
- With `[notify]`, the root `romper-notify` service and its Unix socket in `/run/romper-notify`. The ntfy topic and token stay in `/etc/romper/secrets`. Uninstall removes the service and keeps the secrets.
- The root `romper-runs` service, which owns coding runs, and its lock in `/run/romper-runs`. Runs live in `/var/lib/romper/runs`, owned by `root` with group `romper-run` and mode 0710: a run worker passes through it to the two directories of its own run and cannot list any other run. The runs database, the snapshot repositories, the locks and the audit log `/var/log/romper/runs-audit.jsonl` stay readable by root alone. Setup stops the daemon before it replaces romper's code, which interrupts the runs going at the time, and starts it again at the end. systemd creates `/run/romper-runs` with the service and deletes it with everything in it on the next stop, so setup stops when anything is already at that path: remove it, then run setup again. Setup and uninstall also stop when systemd will not say whether the daemon is still running, because it may still own the runs. Each run's worker runs in its own transient scope, `romper-run-<run id>-<turn>.scope`, bound to the service and ordered before it, as the `romper-run` account inside the sandbox copy below. The two directories the worker writes, `worktree` and `home`, belong to that account; nothing else of the run does. A stop, a restart and a crash recovery each signal that one scope by name. `romper run create --agent codex` runs romper's bundled Codex fixture, never a vendor coding CLI. Uninstall stops the daemon and removes the service; it keeps the runs and the audit log.
- The `bubblewrap` package, which runs each run's worker in a sandbox, and a copy of it at `/opt/romper/libexec/romper-run-bwrap`, owned by `root` with group `romper-run` and mode 0750. A third AppArmor profile, `romper-run-bwrap`, lets that copy alone create user namespaces, so only root and `romper-run` can reach the grant. Setup stops when the installed bubblewrap has no `--bind-fd` option, because without it a run's directories cannot be mounted safely. It stops as well when another file in `/etc/apparmor.d` names the `romper-run-bwrap` profile, because AppArmor keeps one policy per profile name and the policy loaded under that name could be that file's: rename the profile in that file, then run setup again. The copy stays as it is until the next setup, so a bubblewrap security update reaches it only when you run setup again. Uninstall unloads and removes the profile and the copy and keeps the package.
- An nftables table, `inet romper`. It lets only `romper` and `romper-tunnel` connect to romper's loopback ports. It rejects traffic from `romper-run` to every local and broadcast address of this host, loopback and the local DNS resolver included. It also rejects `romper-run` traffic to link-local and cloud metadata addresses and to the tailnet. It changes no other table.
- With `agent_root = true`, `/etc/sudoers.d/romper` and `/etc/polkit-1/rules.d/49-romper.rules`.

romper leaves every other service, port, firewall rule, and Tailscale setting alone. The host comparator rejects changes to Serve. Compare the owned entry on its own, then compare the other sections as the [host verification session](../.agents/skills/verify-romper/references/host-session.md) describes.

`[mac]` To check a setup run, take a snapshot before and after, from the checkout. `umask 077` keeps the snapshots private. They can contain tailnet names and local account names. Do not commit them, and do not paste them.

```sh
umask 077
ssh HOST sudo bash -s < remote/host-diff.sh > before.txt
./setup HOST
ssh HOST sudo bash -s < remote/host-diff.sh > after.txt
ssh HOST bash -s deps /var/lib/romper/packages < remote/host-diff.sh > deps.txt
ssh HOST romper apps expected > expected.txt
bash remote/host-diff.sh compare before.txt after.txt deps.txt expected.txt
```

`compare` exits 1 when Tailscale Serve changed. An owned Serve entry shows up as an unexpected `tailscale-serve` line. Read that line and confirm it is the entry romper recorded. Every other added or removed line must be a unit, package, firewall table, or socket romper owns. A second unexpected Serve line is a failure.

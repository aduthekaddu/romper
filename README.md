# romper

A remote desktop where you and your agents work on a whole Linux machine from a browser.

romper sets up an Ubuntu machine with a full desktop, streams it to your browser behind Cloudflare Access, and installs agent apps such as Claude Desktop, ChatGPT/Codex, Cursor and Hermes, along with their CLIs. Agents on other machines can drive the desktop through a computer-use MCP server over Tailscale. romper also keeps encrypted backups and tracks usage and cost across your agents and machines.

Status: early development. The desktop node (slice 2) installs; agent apps, backups, the MCP server and the usage ledger come in later slices. See [docs/plan.md](docs/plan.md) for the slices and [docs/decisions.md](docs/decisions.md) for the reasons behind them.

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

### Root access for agents

With `agent_root = true` in `romper.toml`, the `romper` account gets passwordless sudo and polkit approval, so agents on the desktop can administer the machine. Anyone who passes Access, or controls the `romper` account, then has root on the host. It is off by default.

### Day to day

- `[host]` `romper stop` stops streaming and keeps it off across reboots. The desktop session and its apps keep running. From the Mac, run it as `ssh ubuntu@HOST romper stop`.
- `[host]` `romper start` starts streaming again.
- `[mac]` `uv run romper uninstall ubuntu@HOST` removes the units, the firewall table, `/opt/romper`, and the sudoers and polkit files that setup created, and nothing else of the same name. Add `--cloudflare` to also delete the Access app, tunnel and DNS record setup created. It leaves the ones setup reused, and it always keeps the account's Zero Trust team and one-time PIN login, which other Access apps may use. The `romper` account, its home folder, the packages romper installed, and Tailscale stay.

### What setup changes on the host

- The `romper` account, which runs the desktop, and `romper-tunnel`, which runs cloudflared.
- The packages listed in `/var/lib/romper/packages`, installed without recommended extras.
- `/var/lib/romper`, where setup records each account, unit, firewall table, root-access file, `/etc/romper` folder and Tailscale apt file it creates. Setup refuses to reuse `/etc/romper` or overwrite a Tailscale apt file without its ownership record. With `--cloudflare`, uninstall removes only romper's known files from `/etc/romper` and removes its folders only when empty. It keeps any other files and leaves Tailscale's apt files in place.
- `/opt/romper`, `/etc/romper`, and the units `romper-desktop`, `romper-stream`, `romper-firewall` and `romper-tunnel`.
- An nftables table, `inet romper`. It lets only `romper` and `romper-tunnel` connect to romper's loopback ports. It changes no other table.
- With `agent_root = true`, `/etc/sudoers.d/romper` and `/etc/polkit-1/rules.d/49-romper.rules`.

romper leaves every other service, port, firewall rule and Tailscale setting alone. To check, `[mac]` take a snapshot of the host before and after setup and compare them:

```sh
ssh ubuntu@HOST sudo bash -s < remote/host-diff.sh > before.txt
./setup ubuntu@HOST
ssh ubuntu@HOST sudo bash -s < remote/host-diff.sh > after.txt
ssh ubuntu@HOST bash -s deps /var/lib/romper/packages < remote/host-diff.sh > deps.txt
bash remote/host-diff.sh compare before.txt after.txt deps.txt
```

## Develop

You need [uv](https://docs.astral.sh/uv/) 0.12 or later, [ShellCheck](https://www.shellcheck.net/) 0.11, and [gitleaks](https://github.com/gitleaks/gitleaks) 8.19 or later, the first release with `gitleaks git`. CI uses uv 0.12.10, ShellCheck 0.11.0 and gitleaks 8.30.1. Then run:

```sh
make check
```

It runs ShellCheck, Ruff, pytest, and gitleaks over the full git history. CI runs the same target on every pull request.

To drive a host's desktop stream in Chrome, check video at three window sizes, and run `sudo` in its terminal, run this on your Mac. It needs Google Chrome:

```sh
uv run --group smoke python tests/stream_smoke.py ubuntu@HOST --out smoke/
```

## License

MIT. See [LICENSE](LICENSE).

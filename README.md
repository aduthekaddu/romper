# romper

romper turns one Ubuntu machine into a browser desktop for you and your agents.

- Stream an Xfce desktop to a browser behind Cloudflare Access.
- Install pinned agent apps and CLIs, and leave their own updaters off.
- Let an agent on another machine drive that desktop with a revocable token over Tailscale.
- Run coding agents on your repositories in a sandbox, and follow, steer or stop each run from the host or over Tailscale.
- Keep encrypted restic backups when you configure a repository.
- Show token use and API-equivalent cost, plus a one-machine wall.
- Send a phone push when Claude Code or Codex on the host is waiting, when you configure ntfy.

See the [WebRTC trial result](docs/fast-lane.md#ubuntu-trial-result) and the [v2 plan](docs/plan.md).

## Requirements

| Need | Required | What it is for |
| --- | --- | --- |
| Ubuntu 24.04 x86_64 | Yes | The host. SSH must already accept a key. The account can use sudo. Setup does not prompt for an SSH password. |
| A domain on Cloudflare | Yes | The desktop address, such as `romper.example.com`. |
| uv on the Mac | Yes | `./setup` runs from the checkout. |
| Cloudflare API token | Yes | Typed when setup asks. The host stores it. |
| Tailscale | Yes | Setup reuses a logged-in client, or installs one and asks for an auth key. |
| A restic repository | No | Encrypted backups. The documented default is Cloudflare R2. |
| An ntfy topic | No | Phone pushes. |
| Google Chrome on the Mac | No | Browser smoke tests for the stream, the apps, the wall, and usage. |

Development tools are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Install

`[mac]` means you run the command on your Mac. `[host]` means you run it on the Ubuntu machine.

1. `[mac]` Clone this repository and enter it.

   ```sh
   git clone https://github.com/aduthekaddu/romper.git
   cd romper
   ```

2. `[mac]` Copy `config/romper.example.toml` to `romper.toml` in this directory and fill it in. Git ignores `romper.toml`.
3. In the Cloudflare dashboard, open **My Profile**, then **API Tokens**, and create a custom token limited to your account and zone.
   - Account, Access: Apps and Policies, Edit
   - Account, Access: Organizations, Identity Providers, and Groups, Edit
   - Account, Cloudflare Tunnel, Edit
   - Zone, Zone, Read
   - Zone, DNS, Edit
4. `[mac]` Run setup and paste the token when it asks.

   ```sh
   ./setup HOST
   ```

   `HOST` is the SSH target. Setup sends the token to the host, which keeps it in `/etc/romper/secrets/`, readable by root only. Setup does not write the token on the Mac. On a host without Tailscale, setup also asks for a Tailscale auth key. Run setup again to update the host. It asks only for what the host does not have yet.
5. Open `https://HOSTNAME` in your browser. Cloudflare Access sends a code to the email in `romper.toml`. After you enter it, the desktop fills the window.
6. Sign in to each app once, on the desktop. See [Apps](docs/apps.md).

With `agent_root = true` in `romper.toml`, the `romper` account gets passwordless sudo and polkit approval. Anyone who passes Access, holds an MCP token, or controls that account then has root on the host. The setting is off by default.

Next, read [the guide index](docs/README.md), [what the host change includes](docs/host.md), [how an agent connects](docs/mcp.md), [how to run a coding agent on a repository](docs/runs.md), and [how the pieces fit](ARCHITECTURE.md).

The license is MIT. See [LICENSE](LICENSE).

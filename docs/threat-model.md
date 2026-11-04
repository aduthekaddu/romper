# Access to the desktop

An MCP bearer token gives a client control of the `romper` desktop. The six tools are `screenshot`, `click`, `type`, `key`, `scroll`, and `launch_app`. There is no shell tool, but a client can open a terminal and type commands into it.

With `agent_root = true`, a token means root on the host. The `romper` account has passwordless sudo and polkit approval. Cloudflare Access, an MCP token, fast-lane access, and control of the `romper` account can each grant that power. With `agent_root = false`, desktop actions run as `romper` and have that account's permissions. A token can still read its files, app sign-ins, and browser sessions.

## Network access

MCP uses the official Python SDK's Streamable HTTP transport. It listens on a loopback port protected by the `inet romper` nftables table. Only the `romper` and `romper-tunnel` accounts can connect to that port. Other local accounts, including root through an ordinary TCP connection, receive a reset.

Tailscale Serve connects to the same application through a root-private Unix socket. This lets the root-owned Tailscale daemon reach MCP without an exception to the loopback firewall. The socket's parent directory is mode 0700. MCP is available on a dedicated HTTPS port of `TAILNET_HOST`. It is never added to the Cloudflare Tunnel. Tailnet access and a valid bearer token are both required. Host checks accept the configured endpoint, the local listener, and the exact `localhost` host used by the Unix socket proxy. Origin checks accept only the configured endpoint and local listener origins.

Setup records the exact Tailscale Serve entry it creates. It refuses an occupied port, including an entry that looks identical but has no ownership record. Repeated setup and removal preserve other Serve entries. A changed owned entry stops reconciliation so romper cannot remove someone else's route.

Each Serve update carries the version of the configuration that passed the ownership check. Tailscale rejects the update if another writer has changed that version. Romper leaves the competing configuration intact.

## WebRTC fast lane

Anyone who can reach the fast lane over the tailnet can view and drive the desktop. The fast lane has no bearer token or browser login. Limit both its HTTPS port and its UDP media port to trusted clients in the tailnet rules. With `agent_root = true`, those clients can run commands as root through the desktop.

Tailscale Serve reaches the fast lane through a separate root-private Unix socket. The proxy runs as `romper` and connects to Selkies on loopback. The `inet romper` table restricts the UDP media port to the Tailscale interface. The fast lane has no Cloudflare route or TURN relay. Its Serve entry has a separate ownership record, so stopping the trial leaves MCP available.

## Tokens

Each client has a unique name and a random token. The host stores hashes under `/etc/romper/secrets/`, readable only by root. A token is shown once in a private terminal. Treat it like an SSH key and give each client its own name.

Every HTTP request reads the current token state. Revocation takes effect on the next request, including requests through an existing client connection. An action that already started can finish. Revocation does not undo desktop input or close apps that a client opened.

## Audit records

The service runs as root so it can read token hashes and append to `/var/log/romper/mcp-audit.jsonl`. The file is owned by root with mode 0600, outside the desktop home. Desktop actions run as `romper`. App launches resolve an installed catalog ID rather than a client-supplied executable.

Each tool call records its UTC time, token name, tool, and arguments before the desktop action. Typed text is replaced by its character count and the SHA256 of its UTF-8 bytes. An audit write failure refuses the action. Typed content stays out of process arguments and server error messages.

Audit storage retains the current file and one previous file, `mcp-audit.jsonl.1`, each limited to 10 MiB and mode 0600. Older records expire as the files fill. A record larger than the limit is refused before the action. Both files survive uninstall.

Hashes conceal the full text but do not make short or predictable text secret. Other arguments, such as key combinations and app IDs, remain readable in the audit. Screenshots contain whatever is visible on the desktop. Clients must protect screenshots and their own conversation logs.

## Wall and push relay

The wall at `https://HOSTNAME/romper/` shows a live thumbnail of the desktop. `romper-web` captures it as `romper`, in a child process, only when the open page asks for it. Anyone who passes Access already sees the full desktop through the stream, so the wall opens no new door. A bug in `romper-web` can now expose the screen as well as usage totals.

`romper-notify` runs as root and listens only on `/run/romper-notify/notify.sock`, owned by `root:romper` with mode 0660. It reads the connecting process's user with `SO_PEERCRED` and accepts only `romper` and root. It accepts one line of at most 2048 bytes that names an agent and an event kind from a fixed table, plus optional details that each match a strict pattern. The ntfy topic and token stay in `/etc/romper/secrets/`, readable only by root, so an agent can cause a push but cannot read the topic, choose the title, or change the link. With `details = true`, the push body carries the project folder name and up to 120 characters of agent output, such as a pending shell command. The ntfy server stores that text, and on a public server anyone with the topic can read it. Each agent gets at most one push every 30 seconds. The relay opens no TCP port and has no network path in.


Clients share one display, pointer, keyboard, and app session. The server serializes individual actions. A sequence of calls can still interleave with another client or the owner. Use one driver at a time for tasks that depend on focus.

This protects the endpoint from clients without a token and keeps desktop operations under the desktop account. It does not protect the machine from its owner, root, or a client that has root through `agent_root = true`. Root can change token hashes, audit records, service code, and firewall rules. Back up data independently of a root-enabled agent's session.

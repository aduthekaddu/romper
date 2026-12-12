# Access to the desktop

An MCP bearer token with the `mcp` scope gives a client control of the `romper` desktops. Tools can capture screens, send input, manage windows and clipboards, and inspect or act on named accessibility controls. A client can open a terminal and type commands into it. The separate `exec` tool requires both `mcp` and `mcp:exec` scopes.

With `agent_root = true`, a token means root on the host. The `romper` account has passwordless sudo and polkit approval. Cloudflare Access, an MCP token, fast-lane access, and control of the `romper` account can each grant that power. With `agent_root = false`, desktop actions run as `romper` and have that account's permissions. A token can still read its files, app sign-ins, and browser sessions.

## Network access

MCP uses the official Python SDK's Streamable HTTP transport. It listens on a loopback port protected by the `inet romper` nftables table. Only the `romper` and `romper-tunnel` accounts can connect to that port. Other local accounts, including root through an ordinary TCP connection, receive a reset.

Tailscale Serve connects to the same application through a root-private Unix socket. This lets the root-owned Tailscale daemon reach MCP without an exception to the loopback firewall. The socket's parent directory is mode 0700. MCP is available on a dedicated HTTPS port of `TAILNET_HOST`. It is never added to the Cloudflare Tunnel. Tailnet access and a valid bearer token are both required. Host checks accept the configured endpoint, the local listener, and the exact `localhost` host used by the Unix socket proxy. Origin checks accept only the configured endpoint and local listener origins.

Setup records the exact Tailscale Serve entry it creates. It refuses an occupied port, including an entry that looks identical but has no ownership record. Repeated setup and removal preserve other Serve entries. A changed owned entry stops reconciliation so romper cannot remove someone else's route.

Each Serve update carries the version of the configuration that passed the ownership check. Tailscale rejects the update if another writer has changed that version. romper leaves the competing configuration intact.

The run service has its own door of the same shape: a second owned Serve entry, on its own HTTPS port of `TAILNET_HOST`, 8445 by default, reaching a root-private Unix socket at `/run/romper-runs/http.sock` in a directory only root can enter. It has its own ownership record, so publishing or removing one endpoint never touches the other. Nothing listens on a TCP port for it. `ports.runs`, 8786 by default, is reserved and unused: the number keeps a display stream off it. The run service is never added to the Cloudflare Tunnel, so tailnet access and a valid run token are both required.

## WebRTC fast lane

Anyone who can reach the fast lane over the tailnet can view and drive the desktop. The fast lane has no bearer token or browser login. Limit both its HTTPS port and its UDP media port to trusted clients in the tailnet rules. With `agent_root = true`, those clients can run commands as root through the desktop.

Tailscale Serve reaches the fast lane through a separate root-private Unix socket. The proxy runs as `romper` and connects to Selkies on loopback. The `inet romper` table restricts the UDP media port to the Tailscale interface. The fast lane has no Cloudflare route or TURN relay. Its Serve entry has a separate ownership record, so stopping the trial leaves MCP available.

## Tokens

Each client has a unique name and a random token. The host stores hashes under `/etc/romper/secrets/`, readable only by root. A token is shown once in a private terminal. Treat it like an SSH key and give each client its own name.

`[host] sudo romper token add NAME --scope mcp,mcp:exec` creates a token allowed to run non-interactive host commands as `romper`. The ordinary `mcp` scope is refused by `exec`. This extra scope controls direct command execution. It does not prevent a desktop client from using a terminal. With `agent_root = true`, either route can reach root.

Every HTTP request reads the current token state. Revocation takes effect on the next request, including requests through an existing client connection. An action that already started can finish. Revocation does not undo desktop input or close apps that a client opened.

Run tokens are a separate store, under `/etc/romper/secrets/runs-tokens`, owned by root with mode 0700 and one file per token. A run token drives no desktop tool and a desktop MCP token reaches no run, so neither store's holder inherits the other's power. `[host] sudo romper run token add NAME --scope LIST --repo LIST` names both halves of what a token may do, and there is no wildcard for either. The five scopes are `runs:read`, `runs:create`, `runs:steer`, `runs:stop` and `runs:publish`, which authorizes nothing yet. `--repo` lists the approved repository slugs this token may reach. A request about a run of any other slug is refused with 403, and a run id that exists nowhere answers 404, so a holder who already has an id can tell a run of another repository from no run at all. Run ids are not guessable.

`runs:read` reads code. A run's events carry the worker's own output and a settled run's diff carries the patch, so a read-only run token sees the contents of every repository it lists. Treat it as read access to those repositories, not as a status token.

A run token reaches a root process, and it is not another door to root. Its requests act on run rows and on sandboxed workers of the repositories it lists, and no route reaches the desktop account, `agent_root`'s sudo, or a file outside the run tree. Every request that changes a run records the token's name in `/var/log/romper/runs-audit.jsonl` before it acts. A read is not recorded, so the audit says who started, steered and stopped a run, not who read it.

Every request reads the current token record, so revoking a run token takes effect on its next request. An open event stream rechecks the same record every second and closes when the token is revoked, replaced by a new bearer of the same name, or narrowed so it no longer covers the run it is watching. A turn already running keeps running: stop the run to end it.

## Audit records

The service runs as root so it can read token hashes and append to `/var/log/romper/mcp-audit.jsonl`. The file is owned by root with mode 0600, outside the desktop home. Desktop actions run as `romper`. App launches resolve an installed catalog ID rather than a client-supplied executable.

Each tool call records its UTC time, token name, tool, and arguments before the action. Typed text, clipboard writes, and accessibility text are hashed instead of logged in full. `exec` records command length, UTF-8 SHA256, working directory, and token name before starting the command. An audit write failure refuses the action. Server error messages do not echo supplied text.

Audit storage retains the current file and one previous file, `mcp-audit.jsonl.1`, each limited to 10 MiB and mode 0600. Older records expire as the files fill. A record larger than the limit is refused before the action. Both files survive uninstall.

Hashes conceal the full text but do not make short or predictable text secret. Other arguments, such as key combinations and app IDs, remain readable in the audit. Screenshots contain whatever is visible on the desktop. Clients must protect screenshots and their own conversation logs.

## Wall and push relay

The wall at `https://HOSTNAME/romper/` shows a live thumbnail of the desktop. `romper-web` captures it as `romper`, in a child process, only when the open page asks for it. Anyone who passes Access already sees the full desktop through the stream, so the wall opens no new door. A bug in `romper-web` can now expose the screen as well as usage totals.

`romper-notify` runs as root and listens only on `/run/romper-notify/notify.sock`, owned by `root:romper` with mode 0660. It reads the connecting process's user with `SO_PEERCRED` and accepts only `romper` and root. It accepts one line of at most 2048 bytes that names an agent and an event kind from a fixed table, plus optional details that each match a strict pattern. The ntfy topic and token stay in `/etc/romper/secrets/`, readable only by root, so an agent can cause a push but cannot read the topic, choose the title, or change the link. With `details = true`, the push body carries the project folder name and up to 120 characters of agent output, such as a pending shell command. The ntfy server stores that text, and on a public server anyone with the topic can read it. Each agent gets at most one push every 30 seconds. The relay opens no TCP port and has no network path in.


## Outgoing webhooks

romper's run manager makes no outward request of its own until this is configured. It stays off until `[runs.webhooks] url` is set in `romper.toml` and a signing key exists; with either one missing nothing is queued, so no socket is opened and no event waits to go out.

Each request carries one run event: a version, a delivery id, the run id, the repository slug, and the same event object the event page and the stream carry. A worker's own output is in that payload, so a destination sees the code and the text of the runs whose events you asked for. `events` in the config chooses which of the twelve event types go out, and it defaults to `run.queued`, `run.started` and `run.finished`. No host name, no tailnet name and no path to this host is in the body.

The destination is config, never an argument. Nothing a client, a token holder or a worker says can name where a delivery goes. The URL must be `https://` with a host and no userinfo, query or fragment, and it is parsed when the config is read, not when a request is sent. Before any socket, romper resolves the host and requires every address the lookup answers with to be globally routable or listed in `allow_addresses`, and refuses a multicast address whichever it is, because no multicast address is a receiver. One refused address refuses the whole destination, so a name that answers with a public address and a private one reaches nothing. `allow_addresses` is your opt-in for a receiver on the tailnet or a private network, and nothing but the config can add to it. The connection is TLS to one address that passed, with the configured host as the name the certificate must carry, and no redirect is followed, so the signed body never reaches an address the destination chose.

`X-Romper-Signature-256: sha256=<hex>` is an HMAC-SHA256 over `<timestamp>.<body>`, keyed with the 64 characters of `/etc/romper/secrets/runs-webhook.key`, which is `0600 root:root` and never leaves the host except to the receiver you give it to. `X-Romper-Timestamp` carries that timestamp and `X-Romper-Delivery` a stable id for the event. The signature proves the body came from a holder of the key and that neither the body nor its timestamp changed. It proves nothing about which host sent it, and anyone with the key can mint one.

A receiver must compare the signature with a constant-time compare, refuse a timestamp more than 300 seconds old, and discard a repeated `X-Romper-Delivery`: a delivery romper retries after a crash carries the id the receiver already saw. `[host] sudo romper run webhook key rotate` prints a new key once. Every delivery after it is signed with the new key, so a receiver still holding the old one rejects them: give it the new key first. `romper run webhook status` reports the counts and the last failure without printing the key or the destination.

## What a run worker can reach

Bubblewrap gives each sandboxed worker its own Linux user namespace and uses `--disable-userns` to stop processes inside it from creating another. Codex commands rely on romper's sandbox under [decision 33](decisions.md). Commands can write to the worker's thread history, which Codex can read on resume.

A coding run worker reaches the public internet and nothing else. The `inet romper` table refuses every `romper-run` socket to this host's own addresses, to link-local, cloud metadata and tailnet addresses, to the private, shared, documentation, benchmark, multicast and reserved ranges, to the one public address Azure virtual machines use for their platform services, and to every route of this host's main table except the default routes. That last rule is what keeps a worker away from the machines beside this one: on a link with a global IPv6 prefix, the neighbours sit in a public range that the other rules allow.

The one opening inside the refused ranges is UDP and TCP port 53 to each resolver listed in `[runs.egress] dns`. Listing a private resolver is the operator's opt-in, and it opens more than name lookups: a worker can send any bytes to that address's port 53, and can resolve every private name that server answers. A public resolver needs no opening, because a worker already reaches public addresses. romper does not inspect what a worker asks a resolver.

The loaded ruleset carries the digest of the plan it enforces, so rules of one plan on a host that now has another can be told apart. A host whose on-link prefix changes, as some home connections do, therefore needs `[mac] ./setup HOST` again before runs work.

A worker's way out is a helper beside its sandbox, not a route of its own. `slirp4netns` runs in the host's network namespace as the same `romper-run` account and holds the other end of a tap device inside the sandbox, so every packet it sends out is a socket of that account and the rules above judge it like any other. It is attached before the worker can send a byte, and it ends with the launch that started it, so no way out outlives a turn. The host's own namespace stays out of reach: a loopback listener and an abstract socket belong to the namespace the worker left, and the helper carries nothing back into it.

A worker reads its resolvers from an `/etc/resolv.conf` romper renders in memory for each launch and binds from a descriptor. It is never the host's file, and it carries no search or domain line, so a short name the host's own resolver would complete resolves to nothing inside a sandbox. The host's certificate store is mounted read-only, which is what lets a worker check a public name. Both mounts sit under an `/etc` romper makes itself and then remounts read-only, so a worker with a way out gains no writable directory over one without.

A worker writes into five mounts and nowhere else: its checkout at `/work`, its home at `/home/run`, `/tmp`, its Codex home at `/run/codex`, and `/dev/shm`. bubblewrap makes the sandbox root and `/dev` for itself, and a directory it makes belongs to the worker, which can widen any mode that directory was given, so romper remounts the root and `/dev` read-only once every other mount is in place. A remount reaches one mount alone, so the five above stay writable. `--dev` also brings a devpts instance of its own, so a worker can still open a terminal under `/dev/pts` while `/dev` around it is read-only; that instance is the sandbox's, holds no terminal of the host, and ends with it. The run's own tests read the whole set back from inside a sandbox, through the mounts a worker can make a directory in.

`/dev/shm` is a mount of its own because POSIX shared memory and semaphores live there, and `/dev` around it is read-only. Without it a worker's `multiprocessing.Lock()`, and the pools, browsers and test runners built on one, fail with a read-only file system. It is in-memory scratch with the same reach as `/tmp`: it starts empty, holds nothing of the host, and ends with the sandbox. A worker can fill it with memory, as it can fill `/tmp`, and neither tmpfs carries a size of its own.

romper starts no worker unless the rules the kernel holds enforce the plan this host has now, and it asks again every five seconds while one runs. A difference fails the running turn at once, with none of the grace a cancelled turn gets, stops the turns queued behind it, and refuses the next launch until setup runs again.

## Run credentials

Each coding agent's run credential is typed at a prompt on the host and stored in `/etc/romper/secrets/runs/`, owned by root with mode 0600. It never reaches a command line, an environment variable, the audit log or the terminal. The audit log records the action, the agent and the kind alone. Every romper process that reads or writes a credential first sets its core limit to 0 and clears its own dumpable flag, so it leaves no core file and no other process of the same user can read it.

`credential clear` writes an empty credential under one lock on the directory, and waits for every read and every hand-off already under way. A readiness probe holds the shared lock from the read until the agent has taken the key, bounded by the 30 second handshake deadline, so a `clear` waits at most that long. After it returns, no later worker and no later probe receives the credential it replaced. A turn already running keeps the copy it holds until it ends, and no cleanup can take back a copy a worker made. Stop the runs or revoke the key at the provider when you need an immediate cut.

An account login is the other kind of credential a host can hold, and it carries more risk than an API key: it is the whole account, and it refreshes itself. A worker holds the account file while its turn runs, so it can read the refresh token and, with a way out, send it anywhere it can reach or copy it into its checkout, where the snapshot keeps it. The damage is the account until its owner revokes it, which is why `romper run credential login` tells the operator to sign in an account used for nothing else. A refresh the agent makes during a turn is written into that turn's own tmpfs and dies with it; the next turn is staged from the stored login again.

`credential login` runs the agent's own CLI inside the same sandbox a worker gets, as `romper-run`, with the worker's way out, because a device code has to reach the provider. The sandbox has no run directory, its home and its Codex home are tmpfs that end with it, and it gets no terminal: its stdin is `/dev/null`, its output is a pipe, and `--new-session` leaves it no controlling terminal to open. romper copies that output to the operator with every byte but printable ASCII, tab and newline removed, and at most 64 KiB in all, so the login can show its URL and code and cannot move the cursor or send an escape sequence. The login writes its account file into the sandbox's own tmpfs; romper's wrapper hands it out on a pipe root created, and root parses it, bounded at 64 KiB, and stores it only while the stored credential is still the generation the login started from. Root never execs the agent and never opens a path a `romper-run` process could have created. A login that is killed leaves nothing: the sandbox dies with its parent, the egress helper with the sandbox, and nothing was written outside `/etc/romper/secrets/runs/`.

A probe and a turn pass the API key to Codex over stdin with its credential store set to `ephemeral`. The key stays in Codex's memory. For an account login, bubblewrap copies the stored file from a memory file descriptor into the sandbox's private Codex home. Commands inside that sandbox can read the account file until the turn ends. Each process inherits a hard core limit of 0. A probe runs as `romper-run` with no scope or run directory and both homes on tmpfs. An API key probe uses an empty network namespace. Only a local CLI readiness request can start an account probe. That probe uses the worker's egress to reach the provider. REST and MCP report the credential kind and skip the handshake.

A probe that hands over an account login is the one handshake with a way out, because the agent reads such a login through the provider: with no network its own request answers that it could not discover where the account belongs, and nothing about the stored login can be told. So that probe gets the worker's egress helper and the rendered resolver file, like a device-code login, and the account file it holds is in its reach the whole time, as a worker's own copy is while a turn runs. The exposure is that one request's length: the probe asks which account the login names and is then ended, it has no run directory and no checkout to write anything into, and the helper dies with it. An API key handshake keeps the empty network namespace, because naming the account behind a key needs nothing.

romper changes only what it created, so it leaves the host's swap alone. On a host with swap in use, pages of a process that holds a credential, and of a worker's private in-memory home, can be written to swap, and freed swap is not wiped, so a credential can outlive the process that held it. Use no swap, or encrypted swap, on a host that runs real coding agents.

## Codex home of a run worker

Each sandboxed run worker gets its own Codex home at `/run/codex`, a tmpfs with mode 0700 that exists only inside its sandbox. Everything Codex writes there, such as `auth.json`, a refreshed copy of it and `installation_id`, stays in memory and is gone when the sandbox ends. A worker runs one turn, so this home lasts one turn. Two things outlive it, in the run's home directory: the thread rollouts in `codex-sessions`, which appear inside the sandbox at `/run/codex/sessions`, and Codex's databases in `codex-state`. They hold the run's conversation in plain text, prompts included, and the run store's prompt clearing does not reach them. bubblewrap makes the sessions directory and its link inside the sandbox, as the account the worker runs as, so a link a worker leaves in its run home points only within its own sandbox. The run daemon names no path inside a run's home when it starts a worker.

A credential reaches a worker only as `/run/codex/auth.json`, mode 0600, which bubblewrap copies from a memfd the daemon filled. It never passes through a file on disk, an argument or an environment variable, and a worker without the sandbox gets none. A worker can still copy the credential it holds while its turn runs, and no cleanup undoes that.

The kernel can write pages of `/run/codex`, and of any romper process that holds a credential, to swap, and it does not wipe freed swap, so a credential can outlive the sandbox on a host that swaps. romper leaves the host's swap alone. On a host that runs real adapters, turn swap off or encrypt it.

The run daemon refuses to start unless its bubblewrap lists `--bind-fd`, `--unshare-net`, `--file`, `--perms`, `--symlink` and `--ro-bind-data` in its help.

## The agent's own executables

A sandboxed Codex has two executables, not one. Its binary is bound read-only at `/opt/codex/codex`, and the code-mode host it spawns to run an agent's commands is bound read-only beside it at `/opt/codex/codex-code-mode-host`, where Codex looks for it. Without that second file Codex's code mode fails closed: the agent gets no way to run a command at all, which is what the first real turn measured before romper installed it.

Both files come from one pinned release, the app catalog installs each with the digest it pins, and romper hashes both before it mounts either. A file that is not the one this host pins is `binary_mismatch`, and no sandbox starts. Both are owned by root and read-only inside the sandbox, and neither is in a mount a worker can write, so a worker can replace neither and leave nothing behind in them.

The second executable adds one root-owned program of the pinned release to what runs inside a worker's sandbox, and nothing else. It runs as `romper-run`, in the worker's own namespaces, with the same five writable mounts, the same way out, and no new user namespace. It is the agent's own code running the commands the agent chose, which is what the agent does with or without it; the boundary around it is unchanged.

## Display and recording access

Each extra display has its own Xauthority cookie, session bus, clipboard, pointer, focused window, and accessibility state. The server serializes actions within a display. A sequence of calls can still interleave with another client on that display or your browser session on `:77`. Use one driver per display for tasks that depend on focus. Accessibility references become stale when the active window or tree changes.

Every display runs as `romper`. Clients share that account's home, installed apps, credentials, and permissions. A token is not restricted to the display it created. Isolated displays prevent input collisions. They do not isolate hostile clients from each other.

Recordings can contain files, browser sessions, and anything else visible on the captured screen. Files under `/var/lib/romper/recordings/` are owned by `root:romper` with mode `0640`. Anyone who passes Cloudflare Access can view recordings through `romper-web`. Duration and disk limits bound storage. Retention can remove completed recordings, so copy any recording you need to keep through a private channel.

This protects the endpoint from clients without a token and keeps desktop operations under the desktop account. It does not protect the machine from root or a client that has root through `agent_root = true`. Root can change token hashes, audit records, service code, and firewall rules. Back up data independently of a root-enabled agent's session.

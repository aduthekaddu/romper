# The host

`[mac]` marks a command on the Mac. `[host]` marks a command on the Ubuntu machine. `HOST` is the SSH target.

## Day to day

- `[host] romper stop` stops both streams and keeps them off across reboots. The desktop session and its apps keep running. From the Mac, run `ssh HOST romper stop`.
- `[host] romper start` starts streaming again.
- `[host] romper backup now` creates an encrypted snapshot when backup is configured, unless backup is paused. See [Encrypted backup](backup.md).
- `[host] sudo romper display start` starts an extra desktop and returns its display number. Replace `DISPLAY` below with that number. Use `[host] sudo romper display list` and `[host] sudo romper display status DISPLAY` to inspect it. `[host] sudo romper display stop DISPLAY` stops that extra desktop and its apps.
- `[host] sudo romper record start --display DISPLAY` records that desktop. `[host] sudo romper record list` shows recording IDs. `[host] sudo romper record stop ID` finishes one recording. See [Desktop control](mcp.md) for playback and limits.
- `[host] sudo romper run create --repo SLUG --agent AGENT --prompt TEXT` starts a coding run. `[host] sudo romper run list` shows the runs, `[host] sudo romper run show RUN_ID` reads one, and `[host] sudo romper run stop RUN_ID` ends it. See [Run a coding agent on a repository](runs.md).
- `[mac] uv run romper uninstall HOST` removes the units, the firewall table, `/opt/romper`, and the sudoers and polkit files that setup created, and nothing else of the same name. Add `--cloudflare` to also delete the Access app, tunnel, and DNS record setup created. It leaves the ones setup reused. It always keeps the account's Zero Trust team and one-time PIN login, which other Access apps may use. The `romper`, `romper-tunnel`, and `romper-run` accounts, the `romper` home directory, the packages romper installed, and Tailscale stay. [What an uninstall leaves](#what-an-uninstall-leaves) lists which run data and secrets each of the two keeps.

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
- The root `romper-runs` service, which owns coding runs, and its lock in `/run/romper-runs`. Runs live in `/var/lib/romper/runs`, owned by `root` with group `romper-run` and mode 0710: a run worker passes through it to the two directories of its own run and cannot list any other run. The runs database, the snapshot repositories, the locks and the audit log `/var/log/romper/runs-audit.jsonl` stay readable by root alone. Setup stops the daemon before it replaces romper's code, which interrupts the runs going at the time, and starts it again at the end. systemd creates `/run/romper-runs` with the service and deletes it with everything in it on the next stop, so setup stops when anything is already at that path: remove it, then run setup again. Setup and uninstall also stop when systemd will not say whether the daemon is still running, because it may still own the runs. Each run's worker runs in its own transient scope, `romper-run-<run id>-<turn>.scope`, bound to the service and ordered before it, as the `romper-run` account inside the sandbox copy below. The two directories the worker writes, `worktree` and `home`, belong to that account; nothing else of the run does. A stop, a restart and a crash recovery each signal that one scope by name. `[host] sudo romper run create --agent codex` uses the configured worker. The bundled Codex fixture is the default. Two runs may hold a slot at once, and one per agent, until `[runs] max_concurrent` and each agent's own limit say otherwise; a run that waits keeps its place in its agent's queue, and `[host] sudo romper run show RUN_ID` says how many runs of that agent are ahead of it and which limit is full. A turn's token counts reach the usage ledger only when its adapter reports them, which today is Codex alone: `[host] romper run agents` prints `usage=none` for every other worker, and `[host] romper usage` counts no run spend for those. Uninstall stops the daemon and removes the service; it keeps the runs and the audit log.
- The run service inside that daemon, which answers over the tailnet. It listens on the root-private Unix socket `/run/romper-runs/http.sock`, mode 0600 in a directory only root can enter, and setup publishes one owned Tailscale Serve entry for it on `ports.runs_https`, 8445 by default. The record of that entry is `/etc/romper/runs-serve.json`, with `runs-serve.lock` beside it, and uninstall removes the entry it recorded and that record. `ports.runs`, 8786 by default, is reserved and nothing listens on it: the number keeps a display stream off it and the firewall table already protects it. Setup creates `/etc/romper/secrets/runs-tokens`, owned by root with mode 0700 and empty, and records it as romper's; `run token add` writes one record per token in it, and creates the directory itself on a host whose setup predates it. `run webhook key rotate` creates `/etc/romper/secrets/runs-webhook.key`, mode 0600; setup does not, because a host with no destination signs nothing. Uninstall keeps the token records, and it keeps the key unless you add `--cloudflare`. See [Drive runs over the tailnet](#drive-runs-over-the-tailnet).
- One credential per coding agent, under `/etc/romper/secrets/runs/`, owned by root with mode 0600. `[host] sudo romper run credential set codex` asks for an API key at a prompt and shows nothing as you type it. For `claude`, `grok`, `opencode` and `hermes` it asks for the file that agent's own sign-in writes, one JSON object on one line or several; `hermes` takes its three files in one object, under the keys `auth.json`, `nous_auth.json` and `shared/nous_auth.json`. The prompt waits until the object is complete and is one that agent uses. So a wrong file, or one over 64 KiB, leaves it waiting. Ctrl-D on an empty line ends the wait and stores nothing. `[host] sudo romper run credential login codex` signs the agent's own CLI in with a device code instead: it runs that CLI inside the run sandbox, prints the URL and the code for you to open, and keeps the login the CLI writes. Use an account you use for nothing else. While a turn runs, its worker holds that account's refresh token and can send it anywhere it can reach, so one run that goes wrong costs you the whole account until you revoke it. A `set`, a `login` and a `clear` replace each other: the host holds one credential per agent, and a `set` or a `clear` made while you are signing in wins, which makes the login refuse `credential_changed` and store nothing. `[host] sudo romper run credential status codex` prints `api_key`, `account` or `absent`, never the value. `[host] sudo romper run credential clear codex` stores an empty credential, so no later worker or readiness check receives the one it replaces; a turn already running keeps the copy it holds until it ends, so stop the runs or revoke the key or the login at the provider when you need an immediate cut. The audit log records the action, the agent and the kind, never the value. Uninstall keeps every agent's credential unless you add `--cloudflare`.
- A readiness report per coding agent. `[host] sudo romper run agents` prints, for each agent, the worker its runs would use, the version of the binary behind it, which kind of credential this host holds, what that worker can do, how many of its runs may hold a slot and hold one now, the checks that passed, and either `ready` or every prerequisite that is missing. A client asks the same question with the `agents_list` tool or `GET /v1/agents`, which need `runs:read` and name no repository. With no `[runs.agents.AGENT]` table an agent runs romper's bundled fixture and is always ready. With `[runs.agents.codex] worker = "codex"`, turns use the pinned app-server and code-mode host, and `worker` set to `claude`, `grok`, `agy`, `cursor-agent`, `opencode` or `hermes` runs that CLI instead. A `cli` or `acp` worker runs a command you pin yourself. The `agy` and `cursor-agent` rows have no file a sandbox can carry a credential in, so each reports `credential_channel_absent` and `create` refuses it. Readiness checks the files and their digests, the stored credential, the sandbox and the loaded egress rules. It then probes the worker inside the sandbox, where that worker's protocol has a handshake that needs no network: today the Codex app-server alone has one, so a report of another worker names no handshake among the checks that passed. Only the local CLI probes an account login with the worker's egress. REST and MCP report the account kind without running the handshake. The API key probe uses an empty network namespace. The report prints the credential kind. `[host] sudo romper run create` checks the prerequisites without starting a probe. If a check fails, it returns `agent_not_ready` before saving a run. Each probe starts a sandbox for the agent it asks about, so the tailnet door runs two readiness requests at a time: a third request is refused with the reason `readiness_busy` until one of the two finishes. `GET /v1/agents` carries that reason as HTTP 503. An `agents_list` call carries the same reason in a tool result marked as an error, because a tool call has no status line to put a code on. The local CLI has no such limit.
- The `bubblewrap` package, which runs each run's worker in a sandbox, and a copy of it at `/opt/romper/libexec/romper-run-bwrap`, owned by `root` with group `romper-run` and mode 0750. A third AppArmor profile, `romper-run-bwrap`, lets that copy alone create user namespaces, so only root and `romper-run` can reach the grant. Setup stops when the installed bubblewrap has no `--bind-fd` option, because without it a run's directories cannot be mounted safely. It stops as well when another file in `/etc/apparmor.d` names the `romper-run-bwrap` profile, because AppArmor keeps one policy per profile name and the policy loaded under that name could be that file's: rename the profile in that file, then run setup again. The copy stays as it is until the next setup, so a bubblewrap security update reaches it only when you run setup again. Uninstall unloads and removes the profile and the copy and keeps the package.
- An nftables table, `inet romper`. It lets only `romper` and `romper-tunnel` connect to romper's loopback ports. It rejects traffic from `romper-run` to every local and broadcast address of this host, loopback and the local DNS resolver included. It also rejects `romper-run` traffic to link-local and cloud metadata addresses and to the tailnet. It changes no other table.
- The worker egress plan, in the same table. A coding run worker reaches the public internet and nothing else: the table refuses `romper-run` traffic to the private, shared, documentation, benchmark, multicast and reserved ranges, to Azure's platform address, and to every route of this host's main table except the default routes, so a worker cannot reach the machines beside this one on its links. The one opening inside those ranges is UDP and TCP port 53 to each resolver you list in `[runs.egress] dns`. Without a list, a worker uses this host's own upstream servers and only the public ones, so on a host whose only server is private, setup stops and names that key. `[host] sudo romper run egress-plan` prints the plan as JSON, with the digest the loaded table carries as a comment on it. The loaded table is the only record of the plan, so comparing the two says whether this host still enforces the plan it has. A prefix that changes after setup makes them differ until `[mac] ./setup HOST` runs again. While they differ romper starts no run. It compares them about every five seconds during a turn, and a turn fails at the first comparison that finds a difference.
- The `slirp4netns` package and its `libslirp0` library, which carry what a worker sends out of its own network namespace as the `romper-run` account, so the rules above judge each of its sockets. Uninstall keeps both packages.
- A second copy of the pinned Hermes tree, for coding runs, in a directory named for its version under `/opt/romper/apps/hermes-run`, owned by `root` with no write bit for anyone else. A run's sandbox mounts nothing of the `romper` home, so a run cannot use the Hermes the desktop uses, and the sign-ins in that home stay out of a run's reach. Setup runs the same install script from the same commit that the app catalog pins, as root with that tree as its home, then checks that the checkout it made is at that commit. The script runs with none of romper's own environment, no answer to read and an hour's limit, and nothing of the desktop's install is read, changed or removed. A tree at that path that romper did not record is somebody else's: setup leaves it exactly as it is and builds nothing in its place. If any of that fails, setup removes the tree it built, says so, and leaves the rest of the host alone: `[host] sudo romper run agents` then reports `hermes` as not ready for the reason `runtime_absent`, and runs of every other agent are unaffected. Uninstall removes the copies romper created and keeps the desktop's install. A copy romper did not record goes with `/opt/romper`, which romper created and removes whole, and uninstall names it as it goes.
- The `romper-run-display@.service` unit, the private screen a run gets with `[host] sudo romper run create --gui`. One instance is one `Xvfb` as the `romper-run` account, with no Xfce, no stream, no TCP port and nothing of the desktop. Its cookie is written by `/opt/romper/libexec/romper-run-xauth` into the runtime directory systemd makes for that instance, mode 0700 and owned by the run account, before the server starts. The run daemon reserves the number through the same allocator the desktop displays use, so a run screen and a desktop screen can never take one number, and records it in `/run/romper-displays` beside the size the unit reads. Setup installs the unit and starts no instance: a host whose `romper.toml` has no `[runs.gui] enabled = true` refuses every `--gui` request with `gui_unavailable`. A screen is asked for on this host's own command line and nowhere else: `POST /v1/runs` and the `run_create` tool take a repository, an agent and a prompt, so every run a tailnet client starts is headless. The daemon starts an instance when such a run starts and stops that instance when the run settles, and a release that cannot be carried out leaves the run's row naming the display to end rather than forgetting it. Uninstall removes the unit and the cookie helper.
- Each GUI run's own `artifacts/` directory inside `/var/lib/romper/runs`, which appears with the first recording that run makes. The directory is owned by `root` with mode 0700 and each file in it has mode 0600, so neither the run account nor the desktop account can read one. A run recording is not a desktop recording: it is never under `/var/lib/romper/recordings`, and `romper-web` neither lists nor serves it. One turn of a GUI run leaves one `.mp4` when its recording succeeds, bounded by `[runs.gui] max_recording_seconds` and by a ceiling of 2 GiB on one file. `[host] sudo romper run artifacts RUN_ID` lists what a run left and `--out DIR` writes the bytes into a directory you name; a tailnet client reads the same files through `GET /v1/runs/ID/artifacts` with a run token that holds `runs:read` and the run's repository. Nothing prunes them, so a host that records many GUI turns gains up to one file per turn and keeps every one of them for as long as its run directory stands: remove the runs you no longer need. The recorder itself is a transient unit named for the artifact it writes, and a recording that fails is the artifact's own failure and never the run's.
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

## What an uninstall leaves

`[mac] uv run romper uninstall HOST` stops the run service, which interrupts the runs going at the time, and keeps what a later setup can use again. That includes every sign-in and key you stored. With `--cloudflare` it also deletes what the table below marks as removed. The backup's credentials and encryption key stay either way.

The next `[mac] ./setup HOST` publishes the run service and the desktop's MCP service on your tailnet again. It does not start the fast lane. Run `[host] sudo romper fast-lane start` if you had it on. An uninstall also removes the agent programs in `/opt/romper/apps`, and setup installs only the apps named in `[apps] install`. Add any other again with `[host] sudo romper apps install APP`.

| On the host | Without the flag | With `--cloudflare` |
| --- | --- | --- |
| `/etc/romper/romper.toml`, the settings | kept | removed |
| `/etc/romper/secrets/runs`, each agent's sign-in or key | kept | removed |
| `/etc/romper/secrets/runs-webhook.key`, the key that signs webhooks | kept | removed |
| `/etc/romper/secrets/runs-tokens`, a digest of each run token | kept | kept |
| `/etc/romper/secrets/mcp-tokens`, a digest of each desktop token | kept | kept |
| `/var/lib/romper/runs`, the runs, their snapshots and recordings | kept | kept |
| `/var/log/romper/runs-audit.jsonl`, the record of who changed a run | kept | kept |

So before you hand a host to someone else, use `--cloudflare`, revoke the stored sign-ins at each provider, and remove what the table says stays. A deleted file does not end a sign-in that a run has already copied.

## Drive runs over the tailnet

The run service answers at `https://TAILNET_HOST:8445` for a client that is on the same tailnet and holds a run token. REST routes are under `/v1`, and the same actions are MCP tools at `/mcp`. Nothing listens on a TCP port of the host: Tailscale Serve reaches the service through its root-private socket, and the service is never added to the Cloudflare Tunnel.

### Give a client a run token

Run tokens are their own store. A run token drives no desktop tool, and a desktop MCP token reaches no run.

```sh
# [host]
sudo romper run token add claude-mac --scope runs:read,runs:create,runs:steer --repo scratch
sudo romper run token list
sudo romper run token revoke claude-mac
```

`add` prints the bearer once and refuses redirected input or output, so no file and no log keeps it. The record holds only the bearer's SHA-256 digest, so a lost bearer is replaced, never read back. `list` shows each name with its scopes and repositories, never a digest. `revoke` takes effect on the token's next request and closes an open event stream within a second. `--all` revokes every run token.

`--repo` is a comma list of the `[runs.repos.SLUG]` names this token may reach, and there is no wildcard. `--scope` is a comma list of these five.

| Scope | What it allows |
| --- | --- |
| `runs:read` | List and read runs, read their events, read a settled run's diff, list and fetch the files it left, and ask which agents this host could run. The diff and the events carry the repository's code. |
| `runs:create` | Start a run, and start a settled one again with one more turn. |
| `runs:steer` | Queue one more turn of a run, steer the turn it runs now, and interrupt that turn. |
| `runs:stop` | Stop a run, and interrupt the turn it runs now. |
| `runs:publish` | Nothing yet. It is accepted so a token written today needs no change when publishing arrives. |

### Tools a run client gets

Every run token lists these tools at `/mcp`, whatever its scopes, and a call is refused when the token lacks the scope its action needs. Each tool calls the same code its REST route calls, so the two cannot authorize differently.

| Tool | Arguments | What it does |
| --- | --- | --- |
| `agents_list` | none | List every coding agent this host can run, and whether each is ready. |
| `run_create` | `repo`, `agent`, `prompt`, `idempotency_key` | Queue a run of one approved repository and answer at once. |
| `run_list` | `repo`, `state` | List the runs this token may see, newest first. |
| `run_get` | `run_id` | Read one run with its turns and its events. |
| `run_events` | `run_id`, `after_seq`, `limit` | Read one page of a run's events, from a cursor. |
| `run_diff` | `run_id` | Read the file changes and patch of a settled run. |
| `run_artifacts` | `run_id` | List the recordings a run left, with their sizes and SHA-256 digests. |
| `run_message` | `run_id`, `prompt`, `delivery`, `idempotency_key` | Queue one more turn, or steer the turn running now. |
| `run_steer` | `run_id`, `prompt`, `idempotency_key` | Steer the turn a run is running now. |
| `run_resume` | `run_id`, `prompt`, `idempotency_key` | Start a settled run again with one more turn. |
| `run_interrupt` | `run_id` | End the turn a run is running now. |
| `run_stop` | `run_id` | Stop a run and let it settle. |

No tool returns a recording's bytes. A client fetches them with `GET /v1/runs/ID/artifacts/ARTIFACT_ID`. There is no streaming tool either. A tool client follows a run by calling `run_events` again with the `next_cursor` of the last page it read as its `after_seq`, while `has_more` is true and until the run settles. A client that wants the live stream asks the REST route `GET /v1/runs/ID/events` for `text/event-stream` and resumes it with `Last-Event-ID`. A tool client sends no headers either, so the replay key is the `idempotency_key` argument instead of the `Idempotency-Key` header.

### Publish and remove the endpoint

```sh
# [host]
sudo romper run serve status
sudo romper run serve enable
sudo romper run serve disable
```

Setup publishes the entry itself once the socket answers, so these are for repairing or removing it. `enable` refuses a port another Serve entry holds. `disable` removes only the entry romper recorded and leaves every other one alone, the desktop MCP entry included. `status` prints the endpoint, whether it is published, and the port it read from the settings. Each takes `--json`.

### Send run events to a receiver

With `[runs.webhooks]` set in `romper.toml`, romper posts one signed HTTPS request per run event you asked for. Nothing is queued until both a destination and a key exist.

```sh
# [host]
sudo romper run webhook key rotate
sudo romper run webhook status
```

`key rotate` prints one new signing key and refuses redirected input or output. Give the receiver the new key before the next event goes out: every later delivery is signed with it. `status` prints whether a destination and a key are configured, how many deliveries are pending, delivered and failed, and the reason the last failure gave. It never prints the key or the destination's path. Read [the threat model](threat-model.md) for what leaves the host and what a receiver must check.

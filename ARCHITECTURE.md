# Architecture

romper is one Python package and a bash installer. `[mac] ./setup HOST` reads `romper.toml`, builds a wheel, copies it to the host over SSH, and runs `remote/install.sh` as root. That script installs the wheel under `/opt/romper` and runs `remote/install.d/*.sh` in order. Later features add a numbered script, a systemd unit, and a command module. They do not register themselves in `romper/cli.py`. The loader imports every module in `romper/commands/`.

The host is Ubuntu 24.04 x86_64. The desktop user is `romper`. The tunnel user is `romper-tunnel`. The workers of coding runs are `romper-run`. Root runs install, the firewall, MCP, the run service, the notify relay, usage refresh, backup, and the monthly restore check. `agent_root` defaults to false. When it is true, setup writes passwordless sudo and a polkit rule for `romper`.

## How a browser reaches the desktop

A request for `https://HOSTNAME` hits Cloudflare Access, then the tunnel. `cloudflared` runs as `romper-tunnel`. The path `/romper` goes to the web service. Every other path on that hostname goes to Selkies. Both rules require an Access token. Anything else is HTTP 404. The Python processes do not check Access themselves.

On the host, the desktop unit starts Xvfb and Xfce on the display in `ROMPER_DISPLAY`. Selkies, as `romper`, serves that display on `127.0.0.1` in websocket mode, with resize on. The default stream port is 8780. The nftables table `inet romper` resets TCP to romper's loopback ports unless the connecting user is `romper` or `romper-tunnel`.

`[host] romper stop` disables the tunnel and both streams. The desktop session keeps running. `[host] romper start` starts the firewall, the desktop, and the main stream. It starts the tunnel when the tunnel token file exists.

## How the fast lane reaches the desktop

`[host] sudo romper fast-lane start` starts a second Selkies process in WebRTC mode on the same X display. The fast lane follows the display size set by the main lane. Tailscale Serve sends HTTPS to a root-private Unix socket. A systemd proxy connects from that socket to Selkies on loopback as `romper`. The `inet romper` table protects the loopback port and admits the WebRTC media port only through `tailscale0`.

The fast lane has its own Serve ownership record. `[host] sudo romper fast-lane stop` stops the lane and removes that entry. Setup leaves the trial off until you start it.

## How an agent drives the desktop

MCP is not on the Cloudflare tunnel. `romper-mcp` runs as root, listens on `127.0.0.1` port 8782, and on a root-only Unix socket. Tailscale Serve publishes `https://TAILNET_HOST:8443` and proxies to that socket, so the tailnet can reach MCP without an exception in the loopback firewall. A request needs one `Authorization: Bearer` header. `/mcp` requires the `mcp` scope. A missing token, an unknown token, or a `usage-sync` token gets HTTP 401, and no tool runs.

The tools capture the screen, move and click the pointer, drag, type, press keys, scroll, manage windows, read and write the clipboard, and launch installed apps. `a11y_tree` reads named controls through AT-SPI2 and the pinned agent-desktop binary. `a11y_action` acts on a control from that tree. A changed active window or tree invalidates the reference.

Desktop and accessibility calls accept a `display` argument that defaults to `:77`. Each display has its own X server, Xauthority cookie, session bus, accessibility state, and input lock. The root MCP process selects one Xfce session for each action and runs its commands as `romper`. A replacement X server uses a new Xauthority file and cookie, so a pending command cannot connect to it with the old session's credentials. Different displays can accept actions concurrently. Calls on one display share its pointer and focus.

`exec` runs non-interactive commands as `romper`. It requires both `mcp` and `mcp:exec` token scopes. An ordinary `mcp` token cannot use it. The audit log records the command's UTF-8 length, SHA256, working directory, and token name before execution. Text supplied to desktop tools is hashed instead of logged in full. If the audit write fails, the action does not run. Revoking a token takes effect on the next HTTP request. It does not cancel a request that already passed the gate.

The same Tailscale port accepts usage sync on `/usage-sync` with a `usage-sync` token. That route does not call the desktop tools.

## How an agent drives a coding run

A coding run gives one coding agent a copy of one approved repository and a prompt. [Run a coding agent on a repository](docs/runs.md) is the user's page. `romper-runs` is a root service, apart from desktop MCP. It keeps every run, turn and event in one SQLite database in WAL mode under `/var/lib/romper/runs`, and it starts queued runs in order as slots come free.

A client has three ways in, and all three call the same code. `[host] sudo romper run` works on the host as root. REST with server-sent events under `/v1`, and MCP at `/mcp`, share one root-private Unix socket, `/run/romper-runs/http.sock`. Tailscale Serve publishes that socket at `https://TAILNET_HOST:8445`, with an ownership record of its own. The service is not on the Cloudflare tunnel. A run token names some of five scopes, `runs:read`, `runs:create`, `runs:steer`, `runs:stop` and `runs:publish`, and the repositories it may reach. One table says which scope each action needs. A run token drives no desktop tool, and a desktop token reaches no run. With `[runs.webhooks]` set, romper also sends signed run events to one receiver.

The worker is the agent's own CLI, or a program the operator pins. It runs as `romper-run` in a bubblewrap sandbox with its own network namespace, inside a systemd scope of its own. The sandbox mounts the run's checkout and a private home, and nothing of the desktop account. A helper carries the worker's traffic out as `romper-run`, and the `inet romper` table lets that account reach the public internet and no address of the host, its local networks or the tailnet, except port 53 of each name server that `[runs.egress] dns` lists. An adapter for each agent turns what its CLI prints into the run's twelve event types.

romper does not trust the worker's checkout. When a turn ends, it copies the files into `snapshots.git`, a Git store of that run that only root can enter. The patch is read from that store. A resumed run goes on in its checkout only while the checkout still matches the last snapshot.

A run started with `--gui` gets a private Xvfb that runs as `romper-run`, with no desktop session on it. romper records each of its turns into the run's own `artifacts/` directory, which only root can read. When a recording fails, romper marks it failed and the turn goes on. Every request that changes a run is written to `/var/log/romper/runs-audit.jsonl` before it acts.

## Isolated displays and recordings

`romper/display.py` manages additional Xvfb and Xfce sessions through systemd. `[host] sudo romper display start` creates a session. The `list`, `status`, and `stop` commands inspect and stop those sessions. MCP exposes the same lifecycle through `display_create`, `display_list`, and `display_stop`. The primary browser desktop stays on `:77`. Stopping an extra display must preserve the primary session. An optional Selkies port streams the extra display without publishing a new Cloudflare or Tailscale route.

These displays separate input and window state. They run under the same `romper` account and share its files and most app credentials. Chrome uses a persistent profile for each extra display number so it opens its window on the requested display. All displays share the same account permissions.

`romper/record.py` captures an active display with ffmpeg's X11 input. `[host] sudo romper record start`, `stop`, and `list` use the same recorder as MCP's `record_start`, `record_stop`, and `record_list`. Recordings live at `/var/lib/romper/recordings/<id>.mp4`, owned by `root:romper` with mode `0640`. Duration and disk limits bound capture and retention. Retention preserves active captures. `romper-web` lists recordings and serves completed videos with browser playback controls.

## What is stored

The usage ledger is SQLite at `/var/lib/romper/usage/usage.sqlite3`. Rows are events keyed by machine, agent, and event identity. Reports group those events into hours, days, or months. `romper-web`, running as `romper`, serves the wall at `/romper/` and the usage page at `/romper/usage`. A timer refreshes the ledger on the host. `[mac] romper sync` runs only when you type it.

When backup is configured, restic 0.19.1 sends the configured paths under `/home/romper` to the repository. The password and cloud credentials stay in `/etc/romper/secrets/`. A restore is written under `/home/romper/restored/` and does not replace the original path.

`romper-notify` runs as root and listens on `/run/romper-notify/notify.sock`. It accepts only root and `romper`. It reads the ntfy topic from the secrets directory and posts to the configured server, `https://ntfy.sh` unless `[notify]` says otherwise.

Runs, their snapshots and their recordings stay under `/var/lib/romper/runs` until someone removes them. The credentials that runs use are in `/etc/romper/secrets/runs/`, one file for each agent.

## Request map

This map shows the request paths above.

```mermaid
flowchart LR
  browser[Browser] --> access[Cloudflare Access]
  access --> tunnel[cloudflared]
  tunnel --> selkies[Selkies]
  selkies --> desktop[Xfce on Xvfb]
  tunnel --> web[Web pages]
  agent[Mac agent] --> tailscale[Tailscale]
  tailscale --> mcp[MCP]
  tailscale --> fast[Selkies WebRTC]
  tailscale --> runs[Run service]
  runs --> worker[Coding agent in a sandbox]
  fast --> desktop
  mcp --> desktop
```

## One desktop request

The chart below is the drawing saved for [docs/models/McpRequest.tla](docs/models/McpRequest.tla). TLC found 15 distinct states and 25 steps. The chart draws 10 states and 14 arrows. The rules that hold are `TypeOK`, `NoActionWithoutMcp`, `UsageTokenNeverActs`, `MissingTokenNeverActs`, `AuditFailureNeverActs`, `BadArgumentsNeverActs`, `RevokeDoesNotCancel`, and `NoDeadlock`.

The model is one request after it reaches the process. It leaves out Cloudflare, Tailscale, the firewall, the pixels, display and recording lifecycles, and the additional `mcp:exec` scope check. A pass means those rules hold in the model. It does not prove the running host.

The chart hides the `Settled` steps that keep a finished request in place. Every other step is drawn. Audit success is its own arrow, so a refusal cannot be read as a desktop action.

```mermaid
---
title: "One desktop request"
---
stateDiagram-v2
  state "Legend" as legend {
    lg0: Closed
    lg1: In flight
    lg2: Stopped
    lg3: Finished
  }
  class lg0 blue
  class lg1 orange
  class lg2 tan
  class lg3 teal
  s0: Waiting for a request
  s1: Admitted. The audit write is next
  s2: Refused. The desktop does not move
  s3: Stopped. The audit write failed
  s4: Audit recorded
  s5: Token revoked, before the audit write
  s6: Stopped. The arguments were rejected
  s7: Desktop action finished
  s8: Desktop action failed
  s9: Token revoked, after the audit write
  [*] --> s0
  s0 --> s1: you send a request with an MCP token
  s0 --> s2: you send a request without an MCP token
  s1 --> s3: the audit write fails
  s1 --> s4: the audit write succeeds
  s1 --> s5: the token is revoked
  s4 --> s6: the arguments are rejected
  s4 --> s7: the desktop action finishes
  s4 --> s8: the desktop action fails
  s4 --> s9: the token is revoked
  s5 --> s3: the audit write fails
  s5 --> s9: the audit write succeeds
  s9 --> s6: the arguments are rejected
  s9 --> s7: the desktop action finishes
  s9 --> s8: the desktop action fails
  class s0 blue
  class s1 orange
  class s2 blue
  class s3 tan
  class s4 orange
  class s5 orange
  class s6 tan
  class s7 teal
  class s8 teal
  class s9 orange
```

| Arrow | Code |
| --- | --- |
| you send a request with an MCP token | `BearerGate` accepts one bearer with the `mcp` scope. |
| you send a request without an MCP token | The same gate returns 401 for a missing token or a `usage-sync` token. |
| the audit write fails | `audit.record` raises before the tool runs. |
| the audit write succeeds | The record is written, then arguments are checked. |
| the arguments are rejected | An unknown tool or invalid arguments return an error and do not touch the desktop. |
| the desktop action finishes, or fails | `DesktopTools` runs as `romper`. |
| the token is revoked | The next request reads the token files. This request still finishes. |

The rules are checked with TLC 2.19 from the TLA+ tools release [v1.7.4](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4). Download [tla2tools.jar](https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar). Its SHA256 is `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`.

TLC needs Java 11 or later. The check for this page used Eclipse Temurin 25.0.5. From `docs/models`, run:

```sh
curl -fsSL -o /tmp/tla2tools.jar https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar
java -XX:+UseParallelGC -cp /tmp/tla2tools.jar tlc2.TLC -workers 1 -fp 0 -lncheck final McpRequest
```

A passing run says `No error has been found` and `15 distinct states found`.

TLC checks the rules. It does not draw the chart. `docs/models/view.mjs` names the states and the arrows. `docs/models/chart.mmd` is the drawing saved with this page. `tests/test_architecture_chart.py` fails if the page and that file differ.

## Stack

![romper stack](docs/images/stack.png)

The dark rendering is [docs/images/stack-dark.png](docs/images/stack-dark.png). The HTML source is [docs/diagrams/stack.html](docs/diagrams/stack.html). Selkies uses a generic cast mark because the diagram has no square Selkies logo. The Cloudflare mark on the tiles is the wide cloud logo, scaled down.

MCP on the picture is the root service. The desktop tools still run as `romper`. The relay is `romper-notify` on the host. The push leaves the host for the ntfy server, then the phone. The picture is older than the fast lane and the run service and shows neither ([#114](https://github.com/aduthekaddu/romper/issues/114)). The nftables arrow is drawn to the web page. The same table also covers the stream port and the MCP port.

systemd starts the units. The services and the pages are Python 3.12. uv installs the package on the host and runs the CLI on the Mac. The picture leaves out exact versions, CLI flags, and the catalog pins. Those live in `remote/versions.env`, `catalog/`, and `romper --help`.

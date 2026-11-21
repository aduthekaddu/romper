# Connect an agent to the desktop

Commands marked `[mac]` run on your Mac. Commands marked `[host]` run on the Ubuntu machine.

1. `[mac]` Run `./setup HOST` to install this checkout. Tailscale must already be signed in. Publishing also requires tailnet Serve and HTTPS authorization.
   If setup cannot publish because Serve is disabled, run the following on the host after setup has installed the MCP service and recorded its entry. Use your configured HTTPS port if it differs from 8443.

   ```sh
   # [host]
   sudo tailscale serve --bg --https=8443 unix:/run/romper-mcp/http.sock
   ```

   Open its activation link in a browser on your Mac, signed into Tailscale, and approve Serve and HTTPS for the host. Then rerun `[mac] ./setup HOST`. The link and authorization are for the remote host; the browser can run on the Mac.

2. `[host]` Run `sudo romper mcp status` in a private terminal. The endpoint is `https://TAILNET_HOST:8443/mcp` by default. Your Mac must be on the same tailnet with permission to reach that HTTPS port.
3. `[host]` Run `sudo romper token add claude-mac` in a private, unrecorded terminal. It shows the new bearer once. Redirected output is refused. Give each client its own name.
4. `[mac]` Register the endpoint with Claude Code. The single quotes preserve the variable reference in the saved configuration.

   ```sh
   claude mcp add --transport http --scope user romper https://TAILNET_HOST:8443/mcp \
       --header 'Authorization: Bearer ${ROMPER_MCP_TOKEN}'
   ```

5. `[mac]` In your terminal, run the following, paste the bearer at the hidden input, and press Enter. The bearer stays in the shell environment for this session.

   ```sh
   read -rs ROMPER_MCP_TOKEN
   export ROMPER_MCP_TOKEN
   claude
   unset ROMPER_MCP_TOKEN
   ```

6. In Claude Code, inspect `/mcp`, then ask it to launch Chrome and take a screenshot. `launch_app` and `screenshot` use the primary desktop unless you supply another `display`.

Claude Code expands environment variables in HTTP headers as described in its [MCP configuration documentation](https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcpjson). Other Streamable HTTP clients need the same endpoint and an `Authorization: Bearer` header. Send credentials through a private client input, outside command history and URLs.

A token controls every romper desktop. With `agent_root = true`, it means root on the host. Read the [threat model](threat-model.md) before giving one to an agent. Clients on the same display share the pointer, keyboard, and focused window. Use one driver per display for tasks that depend on focus.

## Desktop tools

Desktop and accessibility tools accept `display`, which defaults to `:77`. Use an active local display such as `:78`. Remote X server names are refused.

| Tool | Action |
| --- | --- |
| `screenshot` | Capture the selected desktop as PNG. |
| `move`, `click`, `double_click`, `triple_click`, `drag` | Move the pointer and perform gestures. Clicks can hold modifier keys. |
| `type`, `key`, `scroll` | Type text, press a key combination, or scroll. |
| `windows` | List, focus, move, resize, or close windows on the selected display. |
| `clipboard` | Read or write selection text on the selected display. |
| `launch_app` | Launch an installed catalog app in the selected session. |
| `a11y_tree` | Inspect named accessibility controls through AT-SPI2. |
| `a11y_action` | Act on a control from an accessibility tree. |

Use `a11y_tree` before an accessibility action. If the active window or tree changes, an old control reference is refused. Read a new tree and choose the control again. Apps must expose their accessibility tree. Chromium apps may need `--force-renderer-accessibility`, as described in the [agent-desktop Linux guide](https://agent-browser.dev/desktop/platforms/linux).

## Use an extra desktop

`display_create` starts an isolated Xvfb and Xfce session. `display_list` shows the available displays. Pass the returned display to desktop tools, then call `display_stop` when finished. The primary browser display stays on `:77`.

The host CLI exposes the same lifecycle through `[host] sudo romper display start`, `list`, `status`, and `stop`. Extra displays have separate session buses, Xauthority cookies, pointers, focused windows, and clipboards. An input action stays on the session that it selected. If the session ends during the action, the action can fail, and a replacement session will receive no input from it.

All displays share the `romper` account's files and most app credentials. Chrome keeps a persistent profile for each extra display number and uses the account's usual profile on the primary display. The displays separate input between agents and share the same account permissions.

An extra display can have an optional Selkies stream port on loopback. Creating it does not publish a new Cloudflare or Tailscale route. Check `[host] sudo romper display start --help` for the stream option.

## Run a host command

`exec` runs a non-interactive command as `romper`, with a working directory and a bounded timeout. A standard `mcp` token receives a tool refusal. To allow direct execution, create a dedicated token in a private terminal.

```sh
# [host]
sudo romper token add NAME --scope mcp,mcp:exec
```

The scope check happens before execution. The audit records the token name, command length, UTF-8 SHA256, and working directory before the command starts. It does not store the command text. This scope controls direct execution, while ordinary desktop clients can still type into a terminal.

## Record a session

`record_start` captures an active display. Keep the returned recording ID and pass it to `record_stop` to finish the video. `record_list` reports recording state. Host commands are `[host] sudo romper record start`, `stop`, and `list`. The `duration` field is the requested capture limit in seconds. Video metadata reports the elapsed duration.

Completed videos are available at `https://HOSTNAME/romper/recordings`. That page uses the same Cloudflare Access gate as the desktop. Files are stored at `/var/lib/romper/recordings/<id>.mp4`, owned by `root:romper` with mode `0640`. Recordings stop at the duration limit. Disk retention runs when a new recording starts and removes older completed recordings while preserving active captures. Videos older than `max_age` remain until then. A screen recording can contain private data, so inspect it before sharing.

The `[recording]` section in `romper.toml` sets `max_duration` in seconds, `max_bytes` for the retained disk budget, and `max_age` in seconds. Defaults are 3600 seconds, 5368709120 bytes, and 604800 seconds. A new recording reserves up to one quarter of the disk budget. A full budget refuses another capture until completed files can be removed. Run `[mac] ./setup HOST` to apply changed limits.

## Revoke a client

`[host]` Run `sudo romper token revoke claude-mac`. Its next HTTP request receives 401. Existing actions can finish. To revoke every MCP client, run `[host] sudo romper token revoke --all`. Usage-sync tokens stay valid until revoked by name.

## Remove the endpoint

1. `[host]` Run `sudo romper mcp unpublish`. It removes only the recorded Tailscale Serve entry and refuses to remove a changed entry.
2. `[host]` Run `sudo systemctl disable --now romper-mcp.service`.

The token hashes and audit log stay on the host. `[mac] romper uninstall HOST` also removes the recorded Serve entry before it removes the service. It preserves unrelated Tailscale settings. To publish again, run `[host] sudo systemctl enable --now romper-mcp.service`, then `[host] sudo romper mcp publish`.

Publishing and removal use the version of the Serve configuration that passed the ownership check. If another writer changes that configuration before the update, romper refuses the update without overwriting it.

## Settings and audit

`[ports]` in `romper.toml` has `mcp = 8782` for protected loopback HTTP and `mcp_https = 8443` for Tailscale HTTPS. All configured ports must differ. To change the HTTPS port, unpublish the old entry before running setup with the new setting.

`[host] sudo romper mcp status --json` reports the recorded endpoint, whether its Serve entry matches, and client names. Status always prints JSON. It does not prove that the desktop is ready. `[host] sudo romper mcp publish --json` reports `published` and `endpoint`. `[host] sudo romper mcp unpublish --json` reports `published` as false. Publish and unpublish print text without the flag. The long-running `[host] sudo romper mcp serve` command does not accept `--json`.

Tool calls are appended to `/var/log/romper/mcp-audit.jsonl`, owned by root with mode 0600. Typed text, clipboard writes, accessibility text, and commands are replaced by lengths and UTF-8 SHA256 values. The current file and one previous file, `mcp-audit.jsonl.1`, each retain at most 10 MiB. Older records expire as those files fill. A record larger than 10 MiB is refused, and any audit write failure refuses the action. Both files stay on the host after uninstall. Inspect them in a private terminal.

The MCP service is independent of streaming. `[host] romper stop` keeps the desktop and MCP service running.

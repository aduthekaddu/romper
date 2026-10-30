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

6. In Claude Code, inspect `/mcp`, then ask it to launch Chrome and take a screenshot. The tool names are `launch_app`, `screenshot`, `click`, `type`, `key`, and `scroll`.

Claude Code expands environment variables in HTTP headers as described in its [MCP configuration documentation](https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcpjson). Other Streamable HTTP clients need the same endpoint and an `Authorization: Bearer` header. Send credentials through a private client input, outside command history and URLs.

A token controls the whole desktop. With `agent_root = true`, it means root on the host. Read the [threat model](threat-model.md) before giving one to an agent. Clients share the pointer, keyboard, and focused window. Use one driver at a time.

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

Tool calls are appended to `/var/log/romper/mcp-audit.jsonl`, owned by root with mode 0600. Typed text is replaced by its character count and UTF-8 SHA256. The current file and one previous file, `mcp-audit.jsonl.1`, each retain at most 10 MiB. Older records expire as those files fill. A record larger than 10 MiB is refused, and any audit write failure refuses the desktop action. Both files stay on the host after uninstall. Inspect them in a private terminal.

The MCP service is independent of streaming. `[host] romper stop` keeps the desktop and MCP service running.

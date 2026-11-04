# Computer-use MCP, slice 5

Use the [host session](../references/host-session.md) before setup or desktop input. Require the doctor, the desktop and firewall service checks, and an active desktop session. The stream service is not needed for the MCP tools, but start it if the drive also uses the stream recipe. Acquire exclusive use of the desktop. Run this recipe serially with every other desktop recipe.

## Deploy and drive

1. Capture the before snapshot, including Tailscale Serve. For runtime changes, run `[mac] ./setup HOST` from the final checkout. Record the head SHA and compare hashes of the installed MCP Python files with this checkout. For a docs-only check, use the existing deployment and record that limit.
2. `[host]` Run `sudo romper mcp status --json` privately. Require a published endpoint. Check `systemctl is-active --quiet romper-mcp.service`. Do not print its private hostname or client names.
3. `[mac]` Run the real SDK client through the script below inside the host session. Its token passes through a private host PTY and an SSH pipe into client memory. It is not written to a Mac file or command argument.

   ```sh
   # [mac]
   uv run --locked python tests/mcp_smoke.py HOST --out "$proof/mcp"
   ```

The script creates a dedicated named proof token through `romper token add`, initializes the official SDK client over Tailscale HTTPS, and lists exactly six tools. It calls `launch_app` for `chrome` and finds Chrome independently with `xdotool` over SSH. It opens a proof window before desktop input, calls `click` and reads back the pointer coordinates, calls `scroll`, uses `key` to focus the address bar, and calls `type` with `romper-audit-redaction-proof`. It then calls `screenshot` and requires a PNG of at least 1024x768. It clears the marker without pressing Enter and saves another image.

Inspect `marker.private.png` locally. Require the synthetic marker in Chrome's address bar. Inspect `chrome.private.png` for Chrome and for private account names, URLs, and sign-in state before publication. Publish only a reviewed sanitized copy. Keep the raw images private.

The script reads the audit independently over SSH. Require all six tools under its proof token name, the raw marker is absent, and the `type` entry contains only its length and SHA256. It checks root ownership and mode 0600. It revokes its token through the CLI and requires HTTP 401 on the next request through the same HTTP client. Cleanup revokes only that token and closes only proof-created Chrome windows. A closed Chrome window can leave Chrome running, so stop only a process this drive started, by recorded PID.

Require the script's isolation checks. A loopback request as `romper` receives 401 without a token. Requests as nobody and ordinary root must make curl fail; the script treats any nonzero exit as refusal, so confirm `runuser` exists. The script posts plain HTTP to both ports on the public host address and requires the connection to fail; a TLS-only listener on the HTTPS port would not be detected by that probe. A request through `https://HOSTNAME/mcp` must return 401, 403, 404, or a redirect; that proves unauthenticated rejection, not that no route exists. The script derives private connection values internally and prints assertions only. If the SSH alias does not resolve to a public IP, that public-address check is BLOCKED and needs a separately reviewed equivalent.

## Compare host changes

Finish the host session on success or failure. Retain the raw comparator failure for the changed `tailscale-serve` line. Compare the JSON separately using `compare_serve` in `tests/mcp_smoke.py`. It requires exactly one added HTTPS port and one root handler targeting `unix:/run/romper-mcp/http.sock`. Every preexisting key must match. For a rerun against an already published installation, require identical Serve JSON instead and label the addition path unexercised.

After the exact Serve JSON check passes, read `Self.TailscaleIPs` from the host status privately. Use `without_serve_sockets` in `tests/mcp_smoke.py` on copies of both snapshots. It removes only the configured HTTPS port on those exact addresses, with unit `tailscaled.service` and executable `tailscaled`. Require the expected frontend listeners, and retain their raw diff. Remove the `tailscale-serve` lines from the same copies. Require the existing comparator to pass for every other section, and inspect its actual changes against the ownership records. Never allow the whole Serve configuration or label the raw comparison PASS.

Publish the full sanitized `make check` output, deployed code-hash readback, smoke output and exit code, marker inspection, reviewed Chrome screenshot, exact Serve verdict, host comparison, and cleanup. A missing client, certificate, host, token path, screenshot inspection, or isolation check is BLOCKED. Partial proof is INCONCLUSIVE.

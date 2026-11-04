# Usage ledger and manual sync

Read [Track agent usage](../../../../docs/usage.md), [slice 6](../../../../docs/archive/v1-plan.md), and the [host session](../references/host-session.md). Runtime changes also affect MCP scope isolation and the desktop node's Cloudflare and firewall routes. Use their recipes for those boundaries.

## Supplemental local proof

Run from the checkout on `[mac]`. Each output directory must be new.

```sh
uv run --locked romper usage --help
uv run --locked romper sync --help
uv run --locked --group smoke python tests/usage_smoke.py --out "$proof/usage-local" --browser
uv run --locked --group smoke python tests/usage_ui_smoke.py --out "$proof/usage-ui"
```

The script creates synthetic agent records, then drives real CLI refresh and reports. It runs the private ASGI app over local HTTPS, drives manual sync through a fresh CLI process and hidden PTY prompt, repeats sync, and checks scopes and revocation. It independently reads the synced machine through the read-only web API. The browser pass checks each period's returned `period` and requires nonempty buckets for the machine and agent filters; it does not require nonempty buckets for every period. The script compares Mac job labels, LaunchAgent file hashes, and crontab contents before and after.

The proof maps `proof.ts.net` to loopback only inside its child process and trusts a temporary certificate. This establishes local HTTPS behavior, not Tailscale routing. All records and credentials are synthetic. Review its desktop and mobile screenshots before publication.

`usage_ui_smoke.py` seeds a synthetic two-machine ledger with an untrusted model name, then drives the page in every theme at 1440, 1024, and 390 pixels wide. It requires the total region to show the priced subtotal and never `$0.00` for an unknown cost. It also requires no horizontal page scroll, text contrast of at least 4.5:1, no console or CSP errors, no markup execution from a model name (`window.__xss` stays unset after reload), and a theme that survives reload. It then switches periods, requires one bar per distinct `period_start`, applies each filter against the API response, reloads the filtered URL, and forces an API failure to show the alert. Review its first-screen and full-page screenshots before publication. Script-created processes and temporary state must be gone after the run.

## Real host proof

Start the host-session wrapper before deployment or any host mutation. Record the deployed checkout. Run the CLI help first and retain diagnostics privately. The installed host must have nonempty Claude and Codex records on a common UTC day. Missing records mean **BLOCKED**. An empty reference comparison is not proof.

1. `[host]` Run `romper usage refresh`. Read it back with `romper usage show --start DAY --end NEXT_DAY --agent claude --json`, then Codex. Use actual adjacent UTC dates. Both must contain nonzero records for the day. Record the reported coverage status, but do not claim it applies to the comparison day: `show` does not date-filter coverage metadata.
2. Capture reference JSON privately, including per-model breakdowns and UTC grouping. The plan's references are `npx ccusage daily --json` and `npx @ccusage/codex daily --json`. Current unified ccusage also supports the focused `npx ccusage claude daily --json --breakdown --timezone UTC`. Read each installed version's help, record versions and exact commands, and isolate its npm cache in run-created scratch state. Select only the same agent and day. Never upload session transcripts.
3. Copy `tests/usage_parity.py` to run-created host scratch state. Run it using the installed romper Python environment with `--day DAY --home /home/romper --claude-json CLAUDE_JSON --codex-json CODEX_JSON --out NEW_OUTPUT_DIRECTORY`. Every placeholder denotes a private local path or actual UTC date. Its zero exit requires nonempty data, exact token counts by model, and equal costs after both daily model totals use the pinned price table. Its report explicitly does not independently verify per-request context pricing. Unsupported reference schemas or incomplete native coverage are **BLOCKED**. Retain the raw JSON privately.
4. `[host]` Set one synthetic monthly plan amount with `romper usage plan AGENT MONTHLY_USD` only if the run can restore its prior value. Otherwise verify the existing configuration without changing it. Read back monthly value and require unknown pricing or coverage to keep an unknown ratio.
5. Capture a fresh Claude status-line payload privately through `romper usage statusline`, then refresh and read quota observation/reset times. Do not overwrite an existing status-line command. Verify Codex's latest recorded windows and Grok's CLI quota if valid local credentials exist. Missing credentials remain **BLOCKED** for that source, never fabricated zero usage.
6. `[mac]` Run `curl -sI https://HOSTNAME/romper/usage` with raw headers redirected to a private file. Independently assert an HTTPS redirect to the recorded Cloudflare team domain and Access login path. Read back both tunnel origin rules and require the same Access AUD on web and desktop. Exercise the desktop route to detect path-routing regressions.
7. `[host]` Require `romper-web.service` and `romper-usage.timer` active. Read the timer's next run and the refresh journal privately. Access the configured loopback API as `romper`, and require `nobody` to be refused. Do not broaden the firewall UID allowlist.
8. `[mac]` Snapshot `launchctl list`, LaunchAgent names/content hashes, and `crontab -l` privately. Distinguish an absent crontab from another error. Create a dedicated `usage-sync` token through a private host terminal. Run the real `uv run --locked romper sync https://TAILNET_HOST:8443` against the host, without local DNS mapping or a replacement certificate. Keep the bearer in process memory only.
9. `[host]` Read the synced `sync-NAME` rows through `/romper/api/usage?machine=sync-NAME` as the permitted `romper` UID. Compare counts with the Mac scan and the sync result. Repeat sync and require unchanged totals. Revoke only the run's token. Send another HTTPS request to `/usage-sync` with the same bearer in memory and require HTTP 401. The sync CLI reports a generic failure. Require a usage token to fail at `/mcp` and an MCP token to fail at `/usage-sync`.
10. Repeat Mac schedule snapshots and require no added or modified job. The browser port and public hostname must not accept sync writes. Read Tailscale Serve status before and after and require no change from adding the sync route. Finish the host session and independently inspect its ownership diff.

The public web unit must remain unprivileged and read-only. Verify database group permissions after recreation in an owned scratch directory, not by deleting a live ledger. The default ledger directory is root-owned with group `romper` and mode 2750; the database is mode 0640.

## Evidence and cleanup

Report **PASS**, **FAIL**, or **BLOCKED** separately for local behavior, live parser parity, Access, firewall, Tailscale sync, scopes, quotas, timer, and Mac schedules. Include actual head/deployment, commands, exit codes, record counts checked, independent readbacks, and unresolved requirements. A local pass is supplemental and never a full slice pass.

Remove only run-created scratch files, tokens, and processes. Preserve the usage ledger and existing credentials. Restore any changed plan setting. Finish the host-session trap even after failure. Keep reviewed sanitized logs and screenshots in the PR comment, with raw evidence retained privately.

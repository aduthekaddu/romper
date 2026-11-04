# Track agent usage

Open `https://HOSTNAME/romper/usage` after setup. Cloudflare Access protects this page with the same login as the desktop. The page prints a receipt for the selected range. Choose **Hour**, **Day**, or **Month**, then filter by machine, agent, or model. Hour opens on yesterday and today, Day on the current month, and Month on the current year. Dates use UTC and the end date is exclusive. A `≥` amount is a lower bound and `?` is unpriced. Footnote marks show partial or missing sources. The theme switch offers Paper, Night, and Carbon.

## Refresh host records

The host timer refreshes the ledger. To refresh it yourself, run `[host]`:

```sh
romper usage refresh
romper usage show --period day
```

If your account cannot read the default ledger, `show` requests sudo. Reports from a custom `--database` use your current account.

For a particular UTC day, run `[host]`:

```sh
romper usage show --start 2026-10-28 --end 2026-10-29 --agent claude --json
```

The ledger retains observations after their original session files disappear. Repeated refreshes update existing records and their observation times, even when counts stay equal. Delayed older observations cannot replace newer usage. It stores counts and opaque identities, without conversation text or local project paths.

## Sync the Mac

1. In a private host terminal, create a dedicated usage token. Run `[host]`:

   ```sh
   romper token add mac --scope usage-sync
   ```

2. With your Mac connected to the tailnet, run `[mac]`:

   ```sh
   uv run --locked romper sync https://TAILNET_HOST:8443
   ```

3. Paste the bearer at the hidden prompt. The command prints combined totals for the current UTC month. The host records this machine as `sync-mac`, derived from the token name.

The bearer stays in process memory. Sync sends normalized usage records over HTTPS. It creates no credential file, LaunchAgent, or cron job. Run it whenever you want fresh Mac totals. A request larger than 16 MiB is refused before ingestion. Local collection and sync accept the same token-count range, from zero through `2^53 - 1` per category.

A usage token cannot drive the desktop. An MCP token cannot ingest usage. To revoke a usage token on the next request, run `[host]`:

```sh
romper token revoke mac
```

`[host] romper token revoke --all` revokes MCP clients and preserves usage-sync tokens.

## Capture Claude quotas

Claude Code passes plan rate limits to its status-line command. romper reads those values without polling Anthropic's OAuth API. In the machine's Claude settings, use this command when no status line is configured:

```json
{
  "statusLine": {
    "type": "command",
    "command": "romper usage statusline"
  }
}
```

This command runs on `[mac]` or `[host]`, wherever Claude Code runs. If you already have a status line, keep it and arrange for its wrapper to feed the same stdin JSON to `romper usage statusline`. romper does not overwrite your Claude settings. Until a valid payload arrives, Claude quotas show `unknown`.

Codex quotas come from its session records. Grok quotas come from its CLI billing endpoint using its existing local login. romper neither refreshes nor changes those credentials. Expired observations and every other agent's quotas show `unknown`.

## Compare a plan with API cost

Enter the monthly USD amount you pay. For example, run `[host]`:

```sh
romper usage plan claude 20.00
```

The value view compares that configured amount once with the agent's combined usage across machines for the current UTC month. API-equivalent cost is an estimate from the pinned price table. It is not your subscription bill. Unknown prices or incomplete records prevent an exact value ratio.

## Coverage limits

| Agent | Local source | Historical allocation |
| --- | --- | --- |
| Claude | Assistant usage records in project session JSONL files. | Native timestamps, with repeated message observations deduplicated. |
| Codex | Token-count events in active and archived session records. | Native timestamps. Unsupported formats or unresolved lineage reduce coverage. |
| OpenCode | Message records in SQLite or legacy message JSON. | Native message timestamps. |
| Grok | Session turn usage records. | Native turn timestamps. |
| Hermes | Cumulative session and model counters in SQLite. | Lifetime totals remain separate. Historical hours are unknown. |
| Antigravity (`agy`) | Token counts in local planner transcript records. | Native timestamps. Model and API cost remain unknown when the transcript omits the model. |
| Cursor Desktop (`cursor`) | Local transcript stores. | Token counts and quotas remain unknown. |
| Cursor CLI (`cursor-agent`) | Local session files and documented CLI output. | Token counts and quotas remain unknown. |

The pinned Hermes source accumulates usage by session, model, provider, and task. It cannot recover when each API call occurred. See the [pinned usage implementation](https://github.com/NousResearch/hermes-agent/blob/d923a5eb487a17c0a68801bba9ef0f56c81040a8/hermes_state_usage.py).

Cursor's local transcripts and documented CLI output lack verified token counts. romper leaves those counts unknown. [Cursor CLI output format](https://cursor.com/docs/cli/reference/output-format)

Unknown models remain unpriced. A known priced subtotal can appear beside an unknown full cost. Retained observations cannot reconstruct records that disappeared before the first refresh.

Codex compressed logs, separate compaction usage records, and unresolved subagent or replay lineage currently reduce coverage to partial. Ambiguous history is excluded from the recorded subtotal. Complete live parity remains unproved until the deployed parser and reference tools agree on a populated day.

For module ownership and the alternatives considered, see [Usage ledger design](usage-design.md). For executable checks and live requirements, see the [usage verification recipe](../.agents/skills/verify-romper/features/usage.md).

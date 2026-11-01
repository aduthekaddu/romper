# Usage ledger design

## Problem

The owner needs comparable token counts and API-equivalent costs across the host and Mac. Local records repeat, grow, and disappear. Sync must retain observed usage without uploading conversations or granting desktop control.

## Usage

The browser reads `https://HOSTNAME/romper/usage` behind Cloudflare Access. The owner chooses an hour, day, or month and filters by agent, model, or machine.

`[host] romper usage refresh` reads the host's agent records. `[mac] romper sync https://TAILNET_HOST:8443` reads local records and prompts for a dedicated usage token. The bearer stays in process memory. The server derives the machine from its token name.

The store exposes ingestion, refresh, reporting, and monthly plan settings. Callers supply normalized records and selection criteria. The store owns SQL, transactions, retained identities, and pricing.

```python
ledger = Ledger(Path("/var/lib/romper/usage/usage.sqlite3"))
ledger.refresh(Path("/home/romper"))
report = ledger.report(period="day", agent="claude")
```

The private route authenticates the scope before passing a normalized batch to the same store.

```python
name = tokens.authenticate(bearer, scope="usage-sync")
if name is not None:
    ledger.ingest("sync-" + name, batch)
```

## Shape

A record has a machine, agent, opaque native identity, model, source timestamp, and four disjoint token counts. Input excludes cache reads and cache writes. Output already includes reasoning when the native format does. Parsers own each vendor's accounting rules.

`Counts` holds input, output, cache-read, and cache-write integers. `Record` holds an agent, event identity, model, optional timestamp, counts, and observation time. `Batch` groups records, coverage, quotas, and collection time. The machine comes from the local host identity or authenticated token, outside the batch.

One SQLite database keys records by machine, agent, and native identity. Short transactions serialize writes. Re-reading a transcript or retrying sync updates the existing observation. Missing files do not remove history. Reports group actual UTC timestamps into hours, days, or months.

Untimed aggregates remain separate. Hermes' pinned source stores cumulative session and model counters, so those counters cannot establish historical hourly allocations. Cursor has no verified token source in the supported local transcript format. Unknown coverage stays visible.

The installed LiteLLM table supplies offline prices. Each report prices retained events against its current pinned table, including observations whose source disappeared. Unknown models or missing nonzero category prices remain unpriced. Reports distinguish a known subtotal from a complete cost. Owner-entered plan prices apply once per agent across machines. An incomplete month does not produce an exact value ratio.

Report queries select the requested interval and untimed counters before pricing. The value view separately prices the current month across machines.

Quotas are independent observations. Claude supplies status-line rate limits, Codex supplies session rate-limit records, and Grok supplies its CLI billing endpoint. Each observation retains its time and expiry. Unsupported or expired values show `unknown`.

The private `/usage-sync` route shares the existing MCP Unix socket and Tailscale proxy. Its token scope grants usage ingestion only. Legacy token hashes remain MCP-only. The public web process exposes reads and opens the ledger read-only. Its loopback port joins the existing firewall rule. Both Cloudflare origin routes require the existing Access application.

## Synthesis decision

Two candidates compared retained event upserts with complete agent snapshots. Independent review favored retained events because one missing old source would otherwise freeze or erase a complete agent snapshot. Snapshot revisions and source inventories did not remove native deduplication work.

The synthesis uses one transactional database rather than separate machine files. SQLite already coordinates writes to the combined ledger. One database avoids file discovery, repeated migrations, and inconsistent combined reads. Machine authorization remains a server decision.

## Tradeoffs accepted

- Retained observations use more storage and require stable native identities. They preserve history after source deletion.
- Full rescans favor simple recovery over incremental file offsets.
- Individual JSONL records have an 8,388,608-character limit. Oversized records are skipped without losing later records.
- A bounded sync request can reject an oversized history. It avoids publishing complete coverage for a partially uploaded scan.
- Aggregate-only or unsupported formats have unknown period totals. The ledger does not invent timestamps.
- Every manual sync requires a bearer prompt. No credential file or scheduled job is installed on the Mac.

## Alternatives considered

Complete snapshots make replacement small, but callers must prove every source is present before publication. Retaining event identities keeps that policy inside the store.

Per-machine databases remove cross-machine write contention, but add permission, migration, and aggregation work. No observed contention justifies that split.

A separate sync service adds another listener and Tailscale ownership record. The existing private transport already provides the required boundary.

## Risks and verification

Native identifiers and cumulative counters determine exactness. Fixtures must cover streamed duplicates, repeated counters, copied sessions, forks, malformed records, and model changes. Unsupported lineage must reduce coverage rather than silently inflate totals.

Local checks cover parsers, pricing, persistence, scope isolation, CLI behavior, and browser controls. Live proof additionally requires populated Claude and Codex records, exact ccusage parity under the same price table, Access and firewall checks, Tailscale sync readback, and unchanged Mac schedules. Local fixtures cannot establish those live properties.

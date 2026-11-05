---
title: "Usage Database Schema & Sync"
wiki_page_id: "page-data-usage"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/usage/store.py](romper/usage/store.py)
- [romper/sync.py](romper/sync.py)
- [romper/usage/model.py](romper/usage/model.py)
- [romper/commands/sync.py](romper/commands/sync.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [tests/usage_smoke.py](tests/usage_smoke.py)
</details>

# Usage Database Schema & Sync

The Usage Database Schema & Sync system tracks, stores, and synchronizes resource consumption data across Romper machines. It records token usage from AI agents, monitors quota limits, and calculates estimated API costs to provide a comprehensive view of how agents utilize large language models.

This system consists of a SQLite-based ledger on the host and a synchronization protocol that allows local machines (e.g., a Mac) to push usage batches to the host over a secure Tailscale connection. Sources: [ARCHITECTURE.md:47-50](ARCHITECTURE.md#L47-L50), [romper/usage/store.py:1-10](romper/usage/store.py#L1-L10)

## Usage Ledger Architecture

The usage ledger acts as a centralized repository for all usage events. It uses SQLite to store records of token consumption, agent coverage status, and quota windows. The `Ledger` class in `romper/usage/store.py` manages the database connection, table initialization, and data ingestion.

### Database Schema
The database uses three primary tables to organize usage data:

| Table | Purpose |
| :--- | :--- |
| `records` | Stores individual usage events (tokens, model, agent, machine). |
| `coverage` | Tracks the health and completeness of usage data for specific agents. |
| `quotas` | Monitors remaining limits and reset windows for agent accounts. |

Sources: [romper/usage/store.py:27-66](romper/usage/store.py#L27-L66)

```mermaid
erDiagram
    RECORDS {
        TEXT machine
        TEXT agent
        TEXT identity PK
        TEXT model
        TEXT timestamp
        INTEGER input
        INTEGER output
        INTEGER cache_read
        INTEGER cache_write
        TEXT observed_at
    }
    COVERAGE {
        TEXT machine
        TEXT agent PK
        TEXT status
        TEXT reason
        TEXT observed_at
    }
    QUOTAS {
        TEXT machine
        TEXT agent PK
        TEXT status
        TEXT source
        TEXT observed_at
        TEXT windows_json
    }
    RECORDS }o--|| COVERAGE : "monitors agent status"
```

Sources: [romper/usage/store.py:32-60](romper/usage/store.py#L32-L60)

## Data Ingestion & Idempotency

Romper prioritizes data integrity through idempotent ingestion. Every usage record has a unique `identity` (often a hash of machine, agent, and event details). When new data arrives, the `Ledger` uses `INSERT OR IGNORE` to prevent duplicate entries if the same batch is synced multiple times.

### Ingestion Logic
The `ingest` method processes a `Batch` object containing records, coverage reports, and quotas. It performs the following actions:
1. Validates that the provided timestamp is in UTC.
2. Inserts new records into the `records` table, skipping existing identities.
3. Updates coverage status for the specified machine and agents.
4. Updates quota information, replacing older records with the latest observed data.

Sources: [romper/usage/store.py:68-100](romper/usage/store.py#L68-L100), [romper/usage/model.py:69-77](romper/usage/model.py#L69-L77)

```python
# Example of the idempotent insert in romper/usage/store.py
self.db.execute(
    "INSERT OR IGNORE INTO records (machine, agent, identity, model, timestamp, "
    "input, output, cache_read, cache_write, observed_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    (machine, r.agent, r.identity, r.model, timestamp, 
     r.counts.input, r.counts.output, r.counts.cache_read, r.counts.cache_write, observed_at)
)
```

Sources: [romper/usage/store.py:84-88](romper/usage/store.py#L84-L88)

## Usage Synchronization

Synchronization allows usage data generated on a local machine (e.g., Claude Code or Codex usage on a Mac) to be pushed to the Romper host. This ensures the host's wall and reporting tools have a complete view of agent costs regardless of where the agent executed.

### Sync Protocol
Syncing occurs over Tailscale using the `/usage-sync` endpoint on the Romper host.

1. **Local Collection:** The `romper sync` command collects local usage data using `romper/usage/parsers.py`.
2. **Authentication:** The user provides a revocable `usage-sync` token.
3. **Transmission:** The local `synchronize` function sends a JSON-encoded `Batch` to the host.
4. **Processing:** The Romper host receives the batch, validates the token scope, and calls `Ledger.ingest`.

Sources: [romper/commands/sync.py:20-30](romper/commands/sync.py#L20-L30), [romper/sync.py:25-36](romper/sync.py#L25-L36), [ARCHITECTURE.md:43-46](ARCHITECTURE.md#L43-L46)

```mermaid
sequenceDiagram
    participant Mac as "Mac (Client)"
    participant Host as "Romper Host (Server)"
    participant DB as "SQLite Ledger"

    Mac->>Mac: Collect usage data (Record, Counts)
    Mac->>Host: POST /usage-sync (Bearer Token + Batch JSON)
    Host->>Host: Validate 'usage-sync' scope
    Host->>DB: Ledger.ingest(machine, batch)
    DB-->>Host: Success (Idempotent)
    Host-->>Mac: 200 OK (Report Summary)
```

Sources: [romper/sync.py:25-45](romper/sync.py#L25-L45), [ARCHITECTURE.md:40-45](ARCHITECTURE.md#L40-L45), [tests/usage_smoke.py:126-145](tests/usage_smoke.py#L126-L145)

## Reporting and Cost Analysis

The ledger generates reports by grouping records into time buckets (hour, day, or month). These reports calculate total tokens and estimated costs based on a built-in price table.

### Report Structure
Reports include:
*  **Totals:** Aggregated token counts (`input`, `output`, `cache_read`, `cache_write`).
*  **Buckets:** Usage broken down by the requested period.
*  **Coverage:** Information on which agents have complete data for the period.
*  **Priced USD:** An estimated cost based on known model prices. If a model's price is unknown, the total cost is marked as incomplete.

Sources: [romper/usage/store.py:124-180](romper/usage/store.py#L124-L180), [romper/usage/model.py:40-55](romper/usage/model.py#L40-L55)

### Critical Functions
*  `Ledger.report()`: The primary entry point for querying usage data. It supports filtering by agent, machine, and time range.
*  `identity(machine, agent, ...)`: Generates the unique key used to maintain idempotency.
*  `synchronize(url, bearer, batch)`: Handles the HTTPS request to transfer usage data.

Sources: [romper/usage/store.py:124](romper/usage/store.py#L124), [romper/usage/model.py:82](romper/usage/model.py#L82), [romper/sync.py:25](romper/sync.py#L25)

## Security and Revocation

The usage sync route is protected by a Bearer token gate. Tokens specifically scoped for `usage-sync` are required to access the endpoint.
*  **Revocation:** Tokens can be revoked at any time. Revocation takes effect on the next HTTP request.
*  **Isolation:** A `usage-sync` token cannot be used to drive the desktop (the `mcp` scope is required for desktop tools).

Sources: [ARCHITECTURE.md:40-46](ARCHITECTURE.md#L40-L46), [tests/usage_smoke.py:245-265](tests/usage_smoke.py#L245-L265)

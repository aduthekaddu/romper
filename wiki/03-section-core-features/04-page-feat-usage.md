---
title: "Usage Tracking & Ledger"
wiki_page_id: "page-feat-usage"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/commands/usage.py](romper/commands/usage.py)
- [romper/usage/store.py](romper/usage/store.py)
- [romper/usage/model.py](romper/usage/model.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [romper/wall.py](romper/wall.py)
- [tests/usage_smoke.py](tests/usage_smoke.py)
- [romper/web/usage.html](romper/web/usage.html)
</details>

# Usage Tracking & Ledger

The Usage Tracking & Ledger system records and reports token consumption and associated costs for AI agents running within romper. It aggregates data from multiple sources, calculates API-equivalent costs based on pinned price tables, and provides both a command-line interface and a web-based dashboard for monitoring.

The system uses a SQLite database to maintain a permanent record of usage events, categorized by machine, agent, and model. This allows you to track usage across different environments (e.g., the host machine and synced remote devices) and evaluate the efficiency of different AI models.
Sources: [ARCHITECTURE.md:46-50](ARCHITECTURE.md#L46-L50), [romper/commands/usage.py:1-10](romper/commands/usage.py#L1-L10)

## Architecture & Data Flow

Usage data flows from agent logs on the host or remote machines into a central ledger. On the host, a systemd timer periodically triggers a refresh of the ledger. Remote machines sync their local usage via a dedicated HTTPS endpoint.

```mermaid
flowchart TD
    subgraph Host_Machine
        A[Agent Logs] --> B[romper usage refresh]
        B --> C[(Usage Ledger SQLite)]
        D[romper-web] --> C
    end
    subgraph Remote_Machine
        E[Agent Logs] --> F[romper sync]
    end
    F -- HTTPS /usage-sync --> G[romper-mcp]
    G --> C
    D -- HTTP /romper/usage --> H[Web Dashboard]
```

The diagram above shows how usage data originates in agent logs and is consolidated into the SQLite ledger via local refresh or remote sync.
Sources: [ARCHITECTURE.md:46-52](ARCHITECTURE.md#L46-L52), [tests/usage_smoke.py:193-205](tests/usage_smoke.py#L193-L205)

## Data Models

The system defines several key structures for representing usage and quotas.

### Usage Record
A `Record` represents a single usage event or a batch of usage from a specific agent and model.
Sources: [romper/usage/model.py](romper/usage/model.py)

| Field | Type | Description |
| :--- | :--- | :--- |
| `agent` | `str` | The ID of the agent (e.g., claude, codex). |
| `identity` | `str` | A unique identifier for the event to prevent duplicate ingestion. |
| `model` | `str` | The specific AI model used (e.g., claude-sonnet-4-6). |
| `timestamp` | `datetime` | When the usage occurred. |
| `counts` | `Counts` | Token counts (input, output, cache read, cache write). |

### Quotas & Windows
The system tracks usage limits using `Quota` and `QuotaWindow` objects. These define how much usage is allowed within specific timeframes (e.g., "5h" or "7d").
Sources: [romper/usage/model.py](romper/usage/model.py), [tests/usage_ui_smoke.py:77-94](tests/usage_ui_smoke.py#L77-L94)

## The Usage Ledger

The `Ledger` class manages the SQLite database located at `/var/lib/romper/usage/usage.sqlite3`. It provides methods for ingesting data, setting plan prices, and generating reports.
Sources: [romper/usage/store.py:10-15](romper/usage/store.py#L10-L15), [romper/commands/usage.py:53-56](romper/commands/usage.py#L53-L56)

### Key Operations
1.  **Ingest:** Adds a `Batch` of records, coverage information, and quotas to the database. It uses the `identity` field to ensure idempotency, meaning the same data can be processed multiple times without creating duplicates.
2.  **Report:** Aggregates usage data over a specified `period` (hour, day, or month). It calculates both "priced" USD (based on known rates) and "cost" USD (which includes plan prices).
3.  **Set Plan:** Records a fixed monthly cost for a specific agent.
Sources: [romper/usage/store.py:40-60](romper/usage/store.py#L40-L60), [romper/commands/usage.py:65-75](romper/commands/usage.py#L65-L75)

```python
# Example of setting a plan price
# Sources: [romper/commands/usage.py:72-74]
_writer(args.database).set_plan(args.agent, args.monthly_usd)
```

## Command Line Interface

The `romper usage` command provides tools for managing the ledger on the host.

| Subcommand | Description |
| :--- | :--- |
| `refresh` | Scans local agent log directories (e.g., `/home/romper/.claude`) and updates the ledger. |
| `show` | Prints a summary of usage to the terminal or outputs full data in JSON format. |
| `plan` | Sets the monthly price for an agent (e.g., `$20.00` for Claude Pro). |
| `serve` | Starts the web server for the usage dashboard on port 8783. |
Sources: [romper/commands/usage.py:23-45](romper/commands/usage.py#L23-L45)

## Remote Synchronization

The `romper sync` command allows a remote machine (like a Mac) to send its local usage data to the romper host. This requires a token with the `usage-sync` scope.
Sources: [tests/usage_smoke.py:126-140](tests/usage_smoke.py#L126-L140), [tests/test_usage_sync.py:58-65](tests/test_usage_sync.py#L58-L65)

### Sync Logic
1.  The client collects usage from local log files.
2.  The client sends an authenticated POST request to `https://TAILNET_HOST:8443/usage-sync`.
3.  The host validates the token and the machine identifier.
4.  The host ingests the data into the central ledger.
Sources: [ARCHITECTURE.md:38-44](ARCHITECTURE.md#L38-L44), [tests/test_usage_sync.py:82-90](tests/test_usage_sync.py#L82-L90)

## Web Dashboard

The web dashboard provides a visual breakdown of usage, including cost trends over time, line items per model, and current quota status.

### Features
*  **Time Selection:** Toggle between hourly, daily, and monthly views.
*  **Filtering:** Filter data by machine, agent, or specific model.
*  **Cost Visualization:** Displays a bar chart (the "strip") showing cost distribution per agent.
*  **Quota Meters:** Visualizes remaining limits for agents that report quota information.
Sources: [romper/web/usage.html:250-300](romper/web/usage.html#L250-L300), [romper/web/usage.html:450-500](romper/web/usage.html#L450-L500)

```mermaid
sequenceDiagram
    participant UI as Browser UI
    participant API as usage.py (Server)
    participant DB as SQLite Ledger
    UI->>API: GET /romper/api/usage?period=day
    API->>DB: Query aggregated totals
    DB-->>API: Results
    API-->>UI: JSON Report
    Note over UI: Render chart & tables
```

The sequence above illustrates the interaction between the web frontend and the backend API during data retrieval.
Sources: [romper/web/usage.html:660-680](romper/web/usage.html#L660-L680), [romper/commands/usage.py:90-105](romper/commands/usage.py#L90-L105)

## Summary
The Usage Tracking & Ledger system ensures that all AI agent activity is accounted for. By consolidating data into a single SQLite ledger and applying consistent pricing models, it provides a transparent view of the costs associated with running an automated browser desktop.
Sources: [ARCHITECTURE.md:46-52](ARCHITECTURE.md#L46-L52)

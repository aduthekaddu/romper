---
title: "Usage Dashboard UI"
wiki_page_id: "page-ui-usage"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/web/usage.html](romper/web/usage.html)
- [romper/web/server.py](romper/web/server.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [tests/usage_ui_smoke.py](tests/usage_ui_smoke.py)
- [romper/wall.py](romper/wall.py)
- [tests/test_usage_web.py](tests/test_usage_web.py)
</details>

# Usage Dashboard UI

The Usage Dashboard UI provides a visual representation of token consumption and API-equivalent costs for AI agents running on the romper platform. It serves as a centralized receipt and monitoring tool, allowing users to track usage across different machines, agents, and time periods.

The dashboard consists of a single-page web application served by `romper-web` that communicates with a backend API to retrieve data from a SQLite usage ledger. It includes features for filtering data, viewing cost distributions via charts, and monitoring quota limits.

Sources: [ARCHITECTURE.md:42-45](ARCHITECTURE.md#L42-L45), [romper/web/usage.html:1-10](romper/web/usage.html#L1-L10)

## Architecture and Data Flow

The UI uses a client-side rendering approach where a static HTML shell fetches data as JSON from the `/romper/api/usage` endpoint. The backend reads from `usage.sqlite3` located at `/var/lib/romper/usage/usage.sqlite3`.

```mermaid
flowchart TD
    User([User Browser]) --> UI[usage.html]
    UI --> API[API Endpoint: /romper/api/usage]
    API --> Store[romper.usage.store.Ledger]
    Store --> DB[(usage.sqlite3)]
    Store -- returns Report --> API
    API -- returns JSON --> UI
    UI -- render --> User
```

The diagram shows the request flow from the browser to the underlying SQLite database.
Sources: [ARCHITECTURE.md:42-47](ARCHITECTURE.md#L42-L47), [romper/web/usage.html:770-785](romper/web/usage.html#L770-L785), [romper/wall.py:175-180](romper/wall.py#L175-L180)

### Key API Endpoints
The dashboard relies on these primary communication paths:

| Endpoint | Method | Description |
| --- | --- | --- |
| `/romper/usage` | GET | Serves the main HTML dashboard. |
| `/romper/api/usage` | GET | Returns a JSON report containing usage buckets, totals, and quotas. |

Sources: [romper/web/server.py:12-25](romper/web/server.py#L12-L25), [tests/test_usage_web.py:32-45](tests/test_usage_web.py#L32-L45)

## Component Layout

The dashboard is designed as a "receipt" style interface with several distinct sections for data visualization and filtering.

### Filter Controls
Users refine the displayed data using a filter form. The UI automatically updates the URL query parameters when filters change, ensuring the view survives page reloads.

*  **Period Selection:** Hourly, Daily, or Monthly views.
*  **Date Range:** "From" and "To" date pickers.
*  **Granular Filters:** Dropdowns for Machine, Agent, and Model.

Sources: [romper/web/usage.html:184-210](romper/web/usage.html#L184-L210), [tests/usage_ui_smoke.py:270-285](tests/usage_ui_smoke.py#L270-L285)

### Cost Strip Chart
The UI generates a SVG-based "strip" chart showing cost per period. It uses pattern fills (solid, dots, hatch, etc.) to distinguish between different agents.

```mermaid
sequenceDiagram
    participant UI as Browser UI
    participant JS as Dashboard JS
    participant API as Server API
    UI->>JS: Change Filter (e.g., Daily)
    JS->>API: GET /romper/api/usage?period=day
    API-->>JS: JSON (Report Object)
    JS->>JS: buildStrip(report)
    JS->>UI: Update SVG Chart & Table
```

The sequence shows how user interactions trigger data fetching and chart redrawing.
Sources: [romper/web/usage.html:565-585](romper/web/usage.html#L565-L585), [tests/usage_ui_smoke.py:255-265](tests/usage_ui_smoke.py#L255-L265)

## Data Presentation and Styling

The UI supports three distinct visual themes: **Paper** (default light), **Night** (dark), and **Carbon** (high contrast). Themes are applied via the `data-theme` attribute on the `<html>` element and persist in `localStorage`.

### Usage Totals and Tokens
The dashboard aggregates four specific token counts to calculate "API equivalent" costs:
1.  **Input:** Incoming prompt tokens.
2.  **Output:** Generated completion tokens.
3.  **Cache Read:** Tokens retrieved from cache.
4.  **Cache Write:** Tokens written to cache for future use.

Sources: [romper/web/usage.html:665-675](romper/web/usage.html#L665-L675), [romper/wall.py:38](romper/wall.py#L38), [tests/usage_ui_smoke.py:50-60](tests/usage_ui_smoke.py#L50-L60)

### Status Indicators
The UI uses specific symbols to denote data completeness and pricing status:

| Symbol | Status | Meaning |
| --- | --- | --- |
| `✓` | Complete | All data for the agent/machine is present. |
| `*` | Partial | Source data is incomplete (e.g., unreadable source). |
| `†` | Unavailable| No data found for the requested period. |
| `?` | Unpriced | Usage exists but no price is defined for the model. |
| `≥` | Lower Bound| Pricing is incomplete, showing minimum known cost. |

Sources: [romper/web/usage.html:715-740](romper/web/usage.html#L715-L740), [tests/usage_ui_smoke.py:195-205](tests/usage_ui_smoke.py#L195-L205)

## Implementation Details

### Rendering Logic
The dashboard uses a custom `h(tag, cls, text)` helper for DOM construction and an `s(tag, attrs)` helper for SVG elements. This minimizes external dependencies and ensures fast rendering of complex tables.

```javascript
// romper/web/usage.html:235-237
function h(tag,cls,text){
  const e=document.createElement(tag);
  if(cls)e.className=cls;
  if(text!==undefined&&text!==null)e.textContent=String(text);
  return e
}
```

Sources: [romper/web/usage.html:235-237](romper/web/usage.html#L235-L237)

### Security
The dashboard implements basic security measures:
*  **Content Security Policy (CSP):** The server generates a nonce for inline styles and scripts to prevent unauthorized injection.
*  **XSS Protection:** Model names and machine IDs are treated as text nodes, preventing them from executing as HTML if they contain malicious scripts.

Sources: [romper/web/usage.html:7](romper/web/usage.html#L7), [tests/usage_ui_smoke.py:37](tests/usage_ui_smoke.py#L37), [tests/test_usage_web.py:38](tests/test_usage_web.py#L38)

## Conclusion
The Usage Dashboard UI is a specialized tool within romper for financial and operational visibility. By utilizing a receipt-inspired layout and SVG visualizations, it provides developers and agents with a clear understanding of costs associated with their AI workflows. The use of local storage for themes and URL-based filtering makes it a persistent and shareable monitoring interface.

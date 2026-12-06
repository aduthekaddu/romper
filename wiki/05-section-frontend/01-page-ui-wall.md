---
title: "Machine Wall Dashboard"
wiki_page_id: "page-ui-wall"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/web/wall.html](romper/web/wall.html)
- [romper/web/routes_wall.py](romper/web/routes_wall.py)
- [romper/wall.py](romper/wall.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [tests/wall_smoke.py](tests/wall_smoke.py)
</details>

# Machine Wall Dashboard

The Machine Wall Dashboard provides a high-level status overview of the romper host machine. It displays real-time health metrics, active agent processes, recent token usage, and backup status in a single visual interface accessible via a browser. The dashboard serves as a monitoring hub for both human users and automated agents to verify system state before initiating desktop actions.

Sources: [README.md:9](README.md#L9), [romper/web/wall.html:135-150](romper/web/wall.html#L135-L150), [ARCHITECTURE.md:65-68](ARCHITECTURE.md#L65-L68)

## System Architecture

The dashboard architecture consists of a backend data aggregator, a REST API, and a frontend Single Page Application (SPA). The backend `Wall` class aggregates data from various system sources like `/proc`, systemd, and a SQLite usage ledger. The frontend uses vanilla JavaScript to poll these endpoints and update the UI without full page reloads.

```mermaid
flowchart TD
    subgraph Frontend [Browser UI]
        HTML[wall.html] --> JS[Wall Script]
        JS --> UI[Dashboard Cards]
    end

    subgraph Backend [Web Service]
        Route[routes_wall.py] --> Snap[snapshot function]
        Snap --> WallClass[Wall Class]
    end

    subgraph OS [Host System]
        WallClass --> Health[/proc/stat & /proc/meminfo]
        WallClass --> Agents[/proc/PID/status]
        WallClass --> Usage[usage.sqlite3]
        WallClass --> Backup[systemctl show]
    end

    JS -- "GET /romper/api/wall" --> Route
```

*The diagram illustrates the flow of data from host system files through the Python backend to the user interface.*
Sources: [romper/wall.py:218-245](romper/wall.py#L218-L245), [romper/web/routes_wall.py:53-62](romper/web/routes_wall.py#L53-L62), [romper/web/wall.html:200-215](romper/web/wall.html#L200-L215)

## Backend Data Aggregation

The `Wall` class defines the logic for reading machine state. It uses specialized "readers" to collect metrics from the Ubuntu host.

### Health Metrics
The system calculates CPU utilization by sampling `/proc/stat` twice with a 0.25-second delay. It determines memory usage by reading `/proc/meminfo` and subtracting `MemAvailable` from `MemTotal`.
Sources: [romper/wall.py:51-78](romper/wall.py#L51-L78)

### Agent Tracking
The dashboard identifies running agents by scanning `/proc` for processes owned by the `romper` user. It matches process binaries or command-line arguments against the romper application catalog.
Sources: [romper/wall.py:108-142](romper/wall.py#L108-L142)

### Backup Monitoring
The dashboard tracks the state of `romper-backup.service` and `romper-backup.timer` using `systemctl show`. It reports states such as `ok`, `failed`, `running`, or `paused`.
Sources: [romper/wall.py:171-196](romper/wall.py#L171-L196)

| Metric Category | Data Source | Method |
| :--- | :--- | :--- |
| **CPU** | `/proc/stat` | Delta calculation between two samples |
| **Memory** | `/proc/meminfo` | (Total - Available) calculation |
| **Agents** | `/proc/[PID]/` | UID check and binary path matching |
| **Usage** | `usage.sqlite3` | SQLite query via `Ledger` class |
| **Backup** | systemd units | `systemctl show --property=...` |

Sources: [romper/wall.py:45-215](romper/wall.py#L45-L215)

## Frontend Components

The dashboard UI is defined in `wall.html`. It uses a grid of "machine cards" to display data.

### Machine Cards
Each card represents a machine (currently restricted to the `host` machine). It includes:
*  **Thumbnail:** A live PNG capture of the Xfce desktop, refreshed every 5 seconds.
*  **Health Tiles:** Individual tiles for CPU and Memory usage.
*  **Status Tiles:** Tiles showing active agents, today's token cost, and backup status.

### Real-time Updates
The frontend maintains two separate polling timers to balance responsiveness with server load:
1.  **State Timer:** Refreshes machine metadata (health, agents, usage) every 10 seconds.
2.  **Thumbnail Timer:** Refreshes the desktop screenshot every 5 seconds.

Sources: [romper/web/wall.html:152-243](romper/web/wall.html#L152-L243), [romper/web/routes_wall.py:64-75](romper/web/routes_wall.py#L64-L75)

```mermaid
sequenceDiagram
    participant UI as Browser UI
    participant API as Web API
    participant Thumb as Thumbnail Module

    loop Every 5 Seconds
        UI->>API: GET /api/wall/machines/host/thumbnail
        API->>Thumb: subprocess run romper.web.thumbnail
        Thumb-->>API: PNG Bytes
        API-->>UI: 200 OK (image/png)
    end

    loop Every 10 Seconds
        UI->>API: GET /api/wall
        API->>API: Aggregate System Stats
        API-->>UI: 200 OK (JSON)
        Note right of UI: Update tiles & labels
    end
```

*Sequence of visual updates showing the different polling frequencies for thumbnails versus system state.*
Sources: [romper/web/wall.html:238-243](romper/web/wall.html#L238-L243), [romper/web/routes_wall.py:27-51](romper/web/routes_wall.py#L27-L51)

## API Endpoints

The dashboard is powered by three primary REST endpoints defined in `romper/web/routes_wall.py`.

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/romper/` | GET | Serves the main HTML dashboard page. |
| `/romper/api/wall` | GET | Returns a JSON snapshot of all machines and their current state. |
| `/romper/api/wall/machines/{machine}/thumbnail` | GET | Returns a live PNG image of the specified machine's desktop. |

Sources: [romper/web/routes_wall.py:77-81](romper/web/routes_wall.py#L77-L81)

### Desktop Capture Mechanism
The thumbnail endpoint executes a subprocess that runs `romper.web.thumbnail`. This module captures the current Xvfb display at a maximum width of 640 pixels to minimize bandwidth. To prevent excessive CPU usage, the backend caches the capture for 2 seconds.
Sources: [romper/wall.py:212-216](romper/wall.py#L212-L216), [romper/web/routes_wall.py:32-47](romper/web/routes_wall.py#L32-L47)

## Implementation Details

### Theming
The dashboard supports three themes: `paper` (default light), `night` (dark), and `carbon` (high contrast). The theme is applied via the `data-theme` attribute on the `<html>` element and is persisted in `localStorage`.
Sources: [romper/web/wall.html:10-25](romper/web/wall.html#L10-L25), [romper/web/wall.html:247-260](romper/web/wall.html#L247-L260)

### Security and CSP
The dashboard implements a strict Content Security Policy (CSP). It uses nonces for all inline styles and scripts to prevent XSS attacks. The policy restricts connections to `'self'` and blocks all third-party frames or scripts.
Sources: [romper/web/routes_wall.py:10-25](romper/web/routes_wall.py#L10-L25)

### Visibility Handling
To save resources, the dashboard stops polling when the browser tab is hidden. It resumes updates immediately when the user returns to the tab.

```javascript
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') start();
  else stop();
});
```

Sources: [romper/web/wall.html:245](romper/web/wall.html#L245), [tests/wall_smoke.py:168-185](tests/wall_smoke.py#L168-L185)

## Conclusion
The Machine Wall Dashboard provides essential visibility into the romper environment. By aggregating metrics directly from the host OS and providing a low-latency visual stream, it ensures that users and agents can monitor system health and process activity without needing direct terminal access.

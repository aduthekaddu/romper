---
title: "Architecture Overview"
wiki_page_id: "page-arch-overview"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [ARCHITECTURE.md](ARCHITECTURE.md)
- [README.md](README.md)
- [AGENTS.md](AGENTS.md)
- [romper/apps.py](romper/apps.py)
- [romper/wall.py](romper/wall.py)
- [romper/provision/cloudflare.py](romper/provision/cloudflare.py)
</details>

# Architecture Overview

Romper converts a single Ubuntu 24.04 machine into a remote desktop accessible via a web browser for both human users and AI agents. The system integrates a Linux desktop environment (Xfce) with secure tunneling (Cloudflare), identity management (Tailscale), and a Model Context Protocol (MCP) server for agentic interaction. 

Sources: [ARCHITECTURE.md:3-8](ARCHITECTURE.md#L3-L8), [README.md:3-8](README.md#L3-L8)

## System Structure and Installation

The project consists of a Python package and a Bash installer. You initiate setup from a Mac using `./setup HOST`, which performs the following actions:
1. Reads local configuration from `romper.toml`.
2. Builds a Python wheel.
3. Copies the wheel to the host via SSH.
4. Executes `remote/install.sh` as root to install the package under `/opt/romper`.

Sources: [ARCHITECTURE.md:3-5](ARCHITECTURE.md#L3-L5)

### Components and Users

| Component | User | Description |
| :--- | :--- | :--- |
| **Desktop Session** | `romper` | Runs Xvfb and Xfce. |
| **Cloudflare Tunnel** | `romper-tunnel` | Runs `cloudflared` to expose the desktop safely. |
| **System Services** | `root` | Manages firewall, MCP, backups, and installer. |
| **Web Service** | `romper` | Serves the management "wall" and usage pages. |

Sources: [ARCHITECTURE.md:8-13](ARCHITECTURE.md#L8-L13)

## Network Topology and Access Control

Romper uses two distinct "lanes" to reach the desktop: a Main Lane for standard browser access and a Fast Lane for low-latency WebRTC streams.

### Main Lane (Cloudflare)
External browser requests pass through Cloudflare Access for authentication. The `cloudflared` tunnel forwards traffic to either the web service (`/romper`) or the Selkies stream (all other paths). Selkies provides the desktop interface via a WebSocket connection on port 8780.

### Fast Lane (Tailscale)
The Fast Lane uses Selkies in WebRTC mode. It bypasses the Cloudflare tunnel, reaching the host through Tailscale. A systemd proxy connects a root-private Unix socket to the Selkies process on loopback.

Sources: [ARCHITECTURE.md:15-32](ARCHITECTURE.md#L15-L32)

### Request Flow Diagram
The following diagram illustrates how different actors reach the host components.

```mermaid
flowchart TD
    subgraph External
        B[User Browser]
        A[AI Agent]
    end

    subgraph Security_Gateways
        CF[Cloudflare Access]
        TS[Tailscale]
    end

    subgraph Host_Machine
        direction TB
        TNL[cloudflared]
        MCP[romper-mcp]
        SEL[Selkies WebSocket]
        WEB[romper-web]
        X[Xfce on Xvfb]
    end

    B --> CF
    CF --> TNL
    TNL --> SEL
    TNL --> WEB
    A --> TS
    TS --> MCP
    SEL --> X
    MCP --> X
```

Sources: [ARCHITECTURE.md:73-84](ARCHITECTURE.md#L73-L84)

## AI Agent Integration (MCP)

Agents drive the desktop using the Model Context Protocol (MCP). The `romper-mcp` service runs as root and listens on port 8782 and a Unix socket. It exposes tools like `screenshot`, `click`, `type`, and `launch_app`. 

1. **Authentication**: Requests must include an `Authorization: Bearer` header with an `mcp` scope.
2. **Execution**: The root process executes desktop actions as the `romper` user.
3. **Auditing**: The system writes an audit log before any desktop action. If the audit write fails, the action is cancelled.

Sources: [ARCHITECTURE.md:37-47](ARCHITECTURE.md#L37-L47)

### Desktop Request State Machine
This diagram shows the lifecycle of an agent request to move the desktop.

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Admitted: Valid MCP Token
    Idle --> Refused: No/Invalid Token
    Admitted --> AuditRecorded: Audit Write Success
    Admitted --> Stopped: Audit Write Failed
    AuditRecorded --> ActionFinished: Desktop Tool Success
    AuditRecorded --> ActionFailed: Desktop Tool Error
    ActionFinished --> [*]
    Refused --> [*]
```

Sources: [ARCHITECTURE.md:88-121](ARCHITECTURE.md#L88-L121)

## Application Management

Romper manages a "pinned" catalog of applications. This ensures stability by preventing automatic vendor updates that might break agent scripts.

- **Storage**: Apps are installed under `/opt/romper/apps/ID/VERSION`. 
- **Isolation**: Binaries are wrapped in scripts located in `/opt/romper/apps/bin`.
- **Sandboxing**: Applications use AppArmor profiles and user-namespace sandboxing to limit access to the host.

Sources: [romper/apps.py:10-18](romper/apps.py#L10-L18), [romper/catalog.py:12-18](romper/catalog.py#L12-L18)

## Data and Observability

The system tracks usage and health to provide a "Wall" (dashboard) for the user.

- **Usage Ledger**: An SQLite database at `/var/lib/romper/usage/usage.sqlite3` tracks agent events.
- **Machine Wall**: The web interface displays CPU, memory, and running agents.
- **Monitoring**: `romper/wall.py` calculates CPU percentage by sampling `/proc/stat` and reads memory info from `/proc/meminfo`.

Sources: [ARCHITECTURE.md:52-58](ARCHITECTURE.md#L52-L58), [romper/wall.py:53-73](romper/wall.py#L53-L73)

### Usage Data Model
| Field | Type | Description |
| :--- | :--- | :--- |
| **Input/Output Tokens** | Integer | Count of tokens processed by the AI model. |
| **Cache Read/Write** | Integer | Count of cached tokens to track pricing accurately. |
| **Cost USD** | Decimal | API-equivalent cost based on pinned price tables. |

Sources: [romper/wall.py:270-280](romper/wall.py#L270-L280), [tests/usage_smoke.py:44-50](tests/usage_smoke.py#L44-L50)

## Summary
Romper's architecture prioritizes a secure, immutable environment for AI agents. By combining root-level control for system tasks with an isolated user session for desktop actions, it allows agents to perform complex GUI tasks while maintaining an audit trail and preventing unauthorized host modifications.

---
title: "MCP Tools Implementation"
wiki_page_id: "page-be-mcptools"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/mcp/tools.py](romper/mcp/tools.py)
- [romper/mcp/audit.py](romper/mcp/audit.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [romper/commands/mcp.py](romper/commands/mcp.py)
- [tests/mcp_smoke.py](tests/mcp_smoke.py)
</details>

# MCP Tools Implementation

The Model Context Protocol (MCP) tools implementation in romper allows AI agents to interact with a Linux desktop environment. This system exposes a specific set of tools that permit an agent to see the screen, move the mouse, type text, and launch applications. The implementation prioritizes security through mandatory auditing and token-based authentication.

The `romper-mcp` service runs as root to manage sessions but executes desktop actions as the `romper` user. All tool requests pass through an audit layer that records the action before the desktop environment is modified. Sources: [ARCHITECTURE.md:41-48](ARCHITECTURE.md#L41-L48), [romper/mcp/tools.py:10-20](romper/mcp/tools.py#L10-L20)

## Tool Architecture and Flow

The MCP implementation follows a strict sequence: authentication, auditing, argument validation, and execution. If the audit write fails, the desktop action is cancelled to ensure a complete record of agent activity.

```mermaid
flowchart TD
    A[Agent Request] --> B{Bearer Token?}
    B -- No --> C[401 Unauthorized]
    B -- Yes --> D[Audit Log Write]
    D -- Failure --> E[Stop Execution]
    D -- Success --> F{Validate Args}
    F -- Invalid --> G[Return Error]
    F -- Valid --> H[Desktop Action]
    H --> I[Return Result]
```

The diagram shows the request lifecycle from an agent to the desktop action. Sources: [ARCHITECTURE.md:73-88](ARCHITECTURE.md#L73-L88), [tests/mcp_smoke.py:202-215](tests/mcp_smoke.py#L202-L215)

## Core Desktop Tools

The system implements six primary tools for desktop interaction. These tools rely on `xdotool` and `mss` to interact with the X11 display.

| Tool Name | Action | Key Parameters |
| :--- | :--- | :--- |
| `screenshot` | Captures the current desktop as a PNG | N/A |
| `click` | Simulates a mouse click | `x`, `y` (coordinates) |
| `type` | Sends text strings to the active window | `text` |
| `key` | Simulates specific key presses or combos | `keys` (e.g., "ctrl+l") |
| `scroll` | Simulates mouse wheel movement | `direction`, `amount` |
| `launch_app` | Starts a predefined application | `app_id` (e.g., "chrome") |

Sources: [romper/mcp/tools.py:25-80](romper/mcp/tools.py#L25-L80), [tests/mcp_smoke.py:177-185](tests/mcp_smoke.py#L177-L185)

### Security and Redaction in Auditing
The `Audit` class records every tool call in a JSONL file located at `/var/log/romper/mcp-audit.jsonl`. To protect sensitive information, such as passwords or private keys, the `type` tool redacts the actual text. Instead of the raw string, the audit log stores the string length and a SHA-256 hash.

```python
# From romper/mcp/audit.py
def record(self, token_name, tool, arguments):
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "token": token_name,
        "tool": tool,
        "arguments": self._redact(tool, arguments)
    }
    # ... writes to /var/log/romper/mcp-audit.jsonl
```

Sources: [romper/mcp/audit.py:15-35](romper/mcp/audit.py#L15-L35), [tests/mcp_smoke.py:250-265](tests/mcp_smoke.py#L250-L265)

## Connectivity and Authentication

MCP is not exposed through the standard Cloudflare tunnel. Instead, it uses Tailscale Serve to provide a secure entry point via a root-only Unix socket. This ensures that only members of the specific Tailnet with valid tokens can access the tools.

### Token Management
Tokens are managed via the host CLI. They are stored on the host in `/etc/romper/secrets/` and are never saved to the Mac client.
- **Add Token:** `romper token add <name>` (Must be run in a private TTY).
- **Revoke Token:** `romper token revoke <name>` (Takes effect on the next HTTP request).

```mermaid
sequenceDiagram
    participant Agent
    participant Tailscale
    participant MCP_Service as "romper-mcp"
    participant Audit_Log
    participant X11 as "Xvfb/Xfce"
    
    Agent->>Tailscale: Request via HTTPS:8443
    Tailscale->>MCP_Service: Proxy to Unix Socket
    MCP_Service->>MCP_Service: Validate Bearer Token
    MCP_Service->>Audit_Log: Write tool & redacted args
    Audit_Log-->>MCP_Service: Success
    MCP_Service->>X11: Execute (e.g., xdotool)
    X11-->>MCP_Service: Execution Results
    MCP_Service-->>Agent: JSON-RPC Response
```

Sources: [ARCHITECTURE.md:41-48](ARCHITECTURE.md#L41-L48), [romper/commands/mcp.py:44-70](romper/commands/mcp.py#L44-L70), [tests/mcp_smoke.py:145-165](tests/mcp_smoke.py#L145-L165)

## Implementation Details

The implementation uses specific environment variables to target the correct X display, usually `:77`. The root process switches to the `romper` user before executing tools to maintain privilege separation.

- **Display Environment:** `DISPLAY=:77`
- **Authority:** `XAUTHORITY=/run/romper/Xauthority`
- **User:** Desktop actions are executed as user `romper`.

Sources: [ARCHITECTURE.md:15-20](ARCHITECTURE.md#L15-L20), [tests/mcp_smoke.py:34-42](tests/mcp_smoke.py#L34-L42)

## Summary
The MCP Tools Implementation provides a secure, audited gateway for AI agents to control a Linux desktop. By combining Tailscale for transport, mandatory redaction in audit logs, and restricted user execution, the system allows for "computer use" capabilities while mitigating the risks of unauthorized access or exposure of sensitive typed data. Sources: [ARCHITECTURE.md:41-55](ARCHITECTURE.md#L41-L55), [romper/mcp/audit.py](romper/mcp/audit.py)

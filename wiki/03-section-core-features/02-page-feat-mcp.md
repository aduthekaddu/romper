---
title: "Computer-Use MCP"
wiki_page_id: "page-feat-mcp"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/commands/mcp.py](romper/commands/mcp.py)
- [romper/mcp/tokens.py](romper/mcp/tokens.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [tests/mcp_smoke.py](tests/mcp_smoke.py)
- [config/romper.example.toml](config/romper.example.toml)
</details>

# Computer-Use MCP

The Computer-Use Model Context Protocol (MCP) allows AI agents to drive the host's desktop through a standardized interface. It runs as a root service on the host, listening for authenticated requests over a private Tailscale HTTPS endpoint and a root-only Unix socket. The system prioritizes security by requiring scoped bearer tokens and maintaining an audit log for every desktop action.

Sources: [ARCHITECTURE.md:46-51](ARCHITECTURE.md#L46-L51), [romper/commands/mcp.py:11-13](romper/commands/mcp.py#L11-L13)

## Architecture and Connectivity

The `romper-mcp` service runs as root and communicates with the desktop environment. It listens on `127.0.0.1` port 8782 and a private Unix socket located at `/run/romper-mcp/http.sock`. External agents connect via Tailscale, which publishes the service at `https://TAILNET_HOST:8443` and proxies requests to the root-private socket.

```mermaid
flowchart TD
    Agent[Remote Agent] -->|Tailscale HTTPS 8443| TS[Tailscale Proxy]
    TS -->|Unix Socket| MCP[romper-mcp root service]
    MCP -->|Exec as romper| Desktop[Xfce Desktop]
    MCP -->|Write| Audit[Audit Log /var/log/romper/mcp-audit.jsonl]
```

A loopback firewall protects the service by resetting TCP connections to romper's ports unless the user is specifically `romper` or `romper-tunnel`.

Sources: [ARCHITECTURE.md:46-52](ARCHITECTURE.md#L46-L52), [tests/mcp_smoke.py:64-70](tests/mcp_smoke.py#L64-L70), [remote/lib.sh:16-25](remote/lib.sh#L16-L25)

## Security and Authentication

The MCP service utilizes a `BearerGate` to enforce authentication. Every request must include an `Authorization: Bearer` header with a valid token. Tokens are scoped to prevent unauthorized actions; for example, a `usage-sync` token cannot execute desktop tools.

### Token Management
You manage tokens using the `romper token` CLI command on the host. This command requires a private terminal to prevent credential leakage.

| Action | Command | Effect |
| :--- | :--- | :--- |
| Create | `romper token add NAME --scope mcp` | Generates a new bearer token for a client. |
| Revoke | `romper token revoke NAME` | Invalidates a specific client token. |
| Revoke All | `romper token revoke --all` | Invalidates every active MCP client. |

Sources: [romper/commands/mcp.py:27-41](romper/commands/mcp.py#L27-L41), [ARCHITECTURE.md:49-51](ARCHITECTURE.md#L49-L51)

### Request Lifecycle and Audit
Security is enforced at multiple stages during a request. The system performs an audit write before executing any desktop action. If the audit write fails, the action is blocked.

```mermaid
sequenceDiagram
    participant Agent
    participant MCP as MCP Service
    participant Audit as Audit Logger
    participant Desktop
    
    Agent->>MCP: Request (Tool Call + Token)
    MCP->>MCP: BearerGate Validation
    alt Token Invalid/Missing
        MCP-->>Agent: HTTP 401 Unauthorized
    else Token Valid
        MCP->>Audit: Record intent (Tool + Args)
        alt Audit Write Fails
            Audit-->>MCP: Error
            MCP-->>Agent: Error (Action Blocked)
        else Audit Write Success
            MCP->>Desktop: Execute Tool as 'romper'
            Desktop-->>MCP: Result
            MCP-->>Agent: JSON-RPC Response
        end
    end
```

Sources: [ARCHITECTURE.md:52-54](ARCHITECTURE.md#L52-L54), [ARCHITECTURE.md:79-110](ARCHITECTURE.md#L79-L110)

## Desktop Tools

The MCP server exposes six specific tools that allow agents to interact with the GUI. These tools are executed by the root process but run under the `romper` user account context.

| Tool Name | Purpose |
| :--- | :--- |
| `screenshot` | Captures the current state of the X display. |
| `click` | Simulates a mouse click at specified X/Y coordinates. |
| `type` | Sends text input to the active window. |
| `key` | Sends specific key combinations (e.g., `ctrl+c`). |
| `scroll` | Simulates mouse wheel scrolling. |
| `launch_app` | Starts an application from the romper catalog. |

Sources: [ARCHITECTURE.md:52-53](ARCHITECTURE.md#L52-L53), [tests/mcp_smoke.py:126-134](tests/mcp_smoke.py#L126-L134)

### Data Redaction
To protect sensitive information, the audit logger redacts text sent via the `type` tool. Instead of storing the raw text, the log records the string length and its SHA256 hash.

```python
# Example of audited redaction logic verified in smoke tests
assert types[0]['arguments']['text'] == {
    'length': len(marker),
    'sha256': hashlib.sha256(marker.encode()).hexdigest()
}
```

Sources: [tests/mcp_smoke.py:186-193](tests/mcp_smoke.py#L186-L193)

## Configuration

MCP settings are defined in `romper.toml` under the `[ports]` and `[access]` sections.

| Setting | Default Value | Description |
| :--- | :--- | :--- |
| `mcp` | `8782` | The local loopback port for the MCP service. |
| `mcp_https` | `8443` | The Tailscale HTTPS port for external access. |
| `agent_root` | `false` | If true, the `romper` user gains passwordless sudo. |

Sources: [config/romper.example.toml:16-17](config/romper.example.toml#L16-L17), [config/romper.example.toml:27-30](config/romper.example.toml#L27-L30)

## Summary

The Computer-Use MCP provides a secure, audited gateway for AI agents to control a Linux desktop. By running as root but executing actions as a restricted user, and by leveraging Tailscale for encrypted transport and token-based authentication, it ensures that agents can only perform authorized actions while providing a complete audit trail for the host administrator.

Sources: [ARCHITECTURE.md:46-55](ARCHITECTURE.md#L46-L55), [SECURITY.md:5-7](SECURITY.md#L5-L7)

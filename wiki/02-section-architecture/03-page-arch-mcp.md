---
title: "MCP Server Architecture"
wiki_page_id: "page-arch-mcp"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/mcp/server.py](romper/mcp/server.py)
- [romper/mcp/serve.py](romper/mcp/serve.py)
- [romper/commands/mcp.py](romper/commands/mcp.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [romper/mcp/tokens.py](romper/mcp/tokens.py)
- [remote/install.d/80-mcp.sh](remote/install.d/80-mcp.sh)

</details>

# MCP Server Architecture

The Model Context Protocol (MCP) server in romper allows AI agents to control a Linux desktop through a standardized interface. It provides a set of tools for interacting with the desktop environment, including taking screenshots and simulating user input. The server runs as a root process on the host machine but executes desktop actions as the `romper` user to maintain security boundaries.

Sources: [ARCHITECTURE.md:23-28](ARCHITECTURE.md#L23-L28), [romper/mcp/server.py:113-131](romper/mcp/server.py#L113-L131)

## System Overview

The MCP server architecture consists of an authenticated HTTP/SSE frontend, a tool execution engine, and a secure proxying layer via Tailscale. The server listens on a local TCP port and a root-only Unix socket. Tailscale Serve proxies external HTTPS requests from the tailnet to the local Unix socket, ensuring that the MCP port remains unreachable from the public internet.

Sources: [ARCHITECTURE.md:23-30](ARCHITECTURE.md#L23-L30), [romper/mcp/server.py:141-150](romper/mcp/server.py#L141-L150)

### Connection Flow

```mermaid
flowchart TD
    Agent[Agent on Tailnet] --> TS_Serve[Tailscale Serve HTTPS:8443]
    TS_Serve --> Unix_Socket[Unix Socket: /run/romper-mcp/http.sock]
    Unix_Socket --> Bearer_Gate[BearerGate Middleware]
    Bearer_Gate --> MCP_Server[MCP Server Instance]
    MCP_Server --> Desktop[Desktop User Actions]
    
    Local_Client[Local Root/Romper] --> Loopback[127.0.0.1:8782]
    Loopback --> Bearer_Gate
```

The diagram shows how agents access the MCP server through Tailscale while local processes use loopback.
Sources: [ARCHITECTURE.md:23-27](ARCHITECTURE.md#L23-L27), [romper/mcp/server.py:141-163](romper/mcp/server.py#L141-L163)

## Authentication and Security

Security is enforced through three primary layers: network isolation, bearer token authentication, and audit logging.

### BearerGate Middleware
The `BearerGate` class intercepts every HTTP request to validate the `Authorization: Bearer` header. It uses the `Tokens` class to verify that the token exists and possesses the `mcp` scope. If the token is invalid or missing, the server returns an HTTP 401 response immediately.

Sources: [romper/mcp/server.py:30-53](romper/mcp/server.py#L30-L53), [ARCHITECTURE.md:23-27](ARCHITECTURE.md#L23-L27)

### Token Scopes
Tokens are restricted by specific scopes to prevent unauthorized access to administrative functions.

| Scope | Allowed Path | Purpose |
| :--- | :--- | :--- |
| `mcp` | `/mcp` | Allows execution of desktop tools (screenshot, click, etc.). |
| `usage-sync` | `/usage-sync` | Allows syncing usage data from a Mac client. |

Sources: [romper/mcp/server.py:40-43](romper/mcp/server.py#L40-L43), [romper/mcp/tokens.py](romper/mcp/tokens.py)

### Audit Logging
The server records every desktop action in an audit log located at `/var/log/romper/mcp-audit.jsonl`. The log entry is written **before** the tool executes. If the audit write fails, the action is aborted to ensure a complete record of agent activity.

Sources: [romper/mcp/server.py:79-84](romper/mcp/server.py#L79-L84), [ARCHITECTURE.md:27-28](ARCHITECTURE.md#L27-L28), [remote/install.d/80-mcp.sh:17-26](remote/install.d/80-mcp.sh#L17-L26)

## Tool Execution

The MCP server exposes six core tools defined in the `TOOLS` mapping. These tools are executed by the `DesktopTools` class.

### Available Tools
*  `screenshot`: Captures the current desktop as a PNG image.
*  `click`: Simulates a mouse click at specified X/Y coordinates.
*  `type`: Sends a string of text to the active window.
*  `key`: Simulates specific key presses or combinations (e.g., `ctrl+c`).
*  `scroll`: Simulates mouse wheel scrolling.
*  `launch_app`: Starts a specific application from the catalog.

Sources: [romper/mcp/server.py:74-106](romper/mcp/server.py#L74-L106), [ARCHITECTURE.md:27-28](ARCHITECTURE.md#L27-L28)

### Execution Logic
The server uses an `anyio.Lock` to ensure that only one desktop tool executes at a time. This prevents race conditions where multiple agents might try to move the mouse or type simultaneously.

Sources: [romper/mcp/server.py:64](romper/mcp/server.py#L64), [romper/mcp/server.py:78-88](romper/mcp/server.py#L78-L88)

```python
@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict):
    try:
        async with lock:
            # Audit first
            await anyio.to_thread.run_sync(
                audit.record, PRINCIPAL.get(), name, arguments
            )
            # Execute tool
            spec = TOOLS.get(name)
            values = spec.arguments.model_validate(arguments).model_dump()
            result = await anyio.to_thread.run_sync(
                lambda: getattr(tools, name)(**values)
            )
```

Sources: [romper/mcp/server.py:77-88](romper/mcp/server.py#L77-L88)

## Network Configuration and Lifecycle

The MCP service lifecycle is managed by systemd and controlled via the `romper mcp` command.

### Tailscale Serve Management
The `McpServe` class manages the Tailscale configuration. It ensures that the specific HTTPS port (default `8443`) is dedicated to the MCP server and proxies traffic to the Unix socket.

Sources: [romper/mcp/serve.py:126-170](romper/mcp/serve.py#L126-L170), [romper/commands/mcp.py:78-100](romper/commands/mcp.py#L78-L100)

### Installation and Readiness
During installation, the `80-mcp.sh` script performs several checks to ensure the server is functional:
1.  Creates `/run/romper-mcp` with root-only permissions.
2.  Initializes the `/var/log/romper/mcp-audit.jsonl` file with `0600` permissions.
3.  Restarts the `romper-mcp.service`.
4.  Validates readiness by attempting a local curl to the MCP port and expecting a 401 response.

Sources: [remote/install.d/80-mcp.sh:6-41](remote/install.d/80-mcp.sh#L6-L41)

## Conclusion
The romper MCP Server Architecture provides a secure, audited, and tailnet-exclusive gateway for AI agents. By combining root-level process management with user-level desktop execution, it maintains a strict security posture while enabling complex automation tasks through the Model Context Protocol.

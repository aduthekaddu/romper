---
title: "Tailscale Integration"
wiki_page_id: "page-infra-tailscale"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/provision/tailscale.py](romper/provision/tailscale.py)
- [romper/mcp/serve.py](romper/mcp/serve.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [romper/commands/node.py](romper/commands/node.py)
- [config/romper.example.toml](config/romper.example.toml)
- [README.md](README.md)
</details>

# Tailscale Integration

Tailscale Integration provides a secure "fast lane" and agent access layer for the romper host. While primary browser access occurs via Cloudflare, Tailscale handles high-performance WebRTC streaming and the Model Context Protocol (MCP) interface used by agents.

The integration ensures that sensitive services like the MCP server are not exposed to the public internet. Instead, they are published exclusively to the private tailnet using Tailscale Serve, which provides HTTPS endpoints backed by a root-private Unix socket.

Sources: [ARCHITECTURE.md:27-31](ARCHITECTURE.md#L27-L31), [README.md:5-7](README.md#L5-L7)

## Core Architecture

Tailscale serves as the secure transport for two main features: the Fast Lane (WebRTC) and MCP tools. The system interfaces with the `tailscaled` daemon via its local Unix socket to manage service configurations.

### Request Flow for Agents and Fast Lane
This diagram shows how agent requests and fast lane traffic reach the desktop through Tailscale.

```mermaid
flowchart TD
    Agent[Agent/Mac Client] --> TS_Network[Tailscale Network]
    TS_Network --> TS_Serve[Tailscale Serve]
    subgraph Host[Ubuntu Host]
        TS_Serve --> MCP_Socket[MCP Unix Socket]
        TS_Serve --> Fast_Socket[Fast Lane Socket]
        MCP_Socket --> MCP_Proc[romper-mcp process]
        Fast_Socket --> Selkies_WebRTC[Selkies WebRTC]
        MCP_Proc --> Desktop[Xfce Desktop]
        Selkies_WebRTC --> Desktop
    end
```

Sources: [ARCHITECTURE.md:27-41](ARCHITECTURE.md#L27-L41), [romper/mcp/serve.py:16-18](romper/mcp/serve.py#L16-L18)

## Provisioning and Installation

The `romper node tailscale` command handles the lifecycle of the Tailscale client on the host. It either reuses an existing installation or performs a fresh setup using pinned versions for security.

### Installation Logic
1. **Verification**: Checks if `tailscale` is already installed.
2. **Reuse**: If installed and logged in, romper reuses the existing configuration without modification.
3. **Fresh Install**: If missing, it adds the Tailscale apt repository, installs the pinned version, and enables the systemd service.
4. **Authentication**: Prompts you for a Tailscale auth key if a new login is required.

Sources: [romper/provision/tailscale.py:75-108](romper/provision/tailscale.py#L75-L108), [romper/commands/node.py:79-90](romper/commands/node.py#L79-L90)

### Security Pining
Romper uses a `Pins` dataclass to enforce specific versions and verify the integrity of the Tailscale apt keyring.

```python
@dataclass(frozen=True)
class Pins:
    version: str
    keyring_sha256: str
```

Sources: [romper/provision/tailscale.py:27-30](romper/provision/tailscale.py#L27-L30)

## Tailscale Serve Management

The `TailscaleServe` class manages the lifecycle of HTTPS endpoints on the tailnet. It uses the Tailscale Local API (`/localapi/v0/serve-config`) to map tailnet hostnames and ports to local targets.

### Configuration Methods
*  **`ensure(https_port)`**: Publishes the service to the tailnet. It validates that the port is not already occupied by another service.
*  **`remove()`**: Unpublishes the service and cleans up the ownership record.
*  **`status()`**: Returns the current publication state and the public HTTPS endpoint.

Sources: [romper/mcp/serve.py:116-193](romper/mcp/serve.py#L116-L193)

### Service Parameters
| Parameter | Default Value | Description |
| :--- | :--- | :--- |
| `mcp_https` | 8443 | The tailnet port for the MCP server. |
| `fast_https` | 8444 | The tailnet port for the Fast Lane (if enabled). |
| `target` | `unix:/run/romper-mcp/http.sock` | The local Unix socket where the Python service listens. |
| `path` | `/mcp` | The URL path for the service. |

Sources: [config/romper.example.toml:23-26](config/romper.example.toml#L23-L26), [romper/mcp/serve.py:16-18](romper/mcp/serve.py#L16-L18)

## Computer Use (MCP) over Tailscale

MCP is explicitly excluded from the Cloudflare tunnel for security. It listens on `127.0.0.1` and a root-only Unix socket. Tailscale Serve proxies `https://TAILNET_HOST:8443` to this socket.

### Connection Sequence

```mermaid
sequenceDiagram
    participant Agent as Agent (Mac)
    participant TS as Tailscale
    participant MCP as romper-mcp (Root)
    participant Audit as Audit Log
    
    Agent->>TS: Request with Bearer Token
    TS->>MCP: Proxy to Unix Socket
    MCP->>MCP: Validate Token Scope
    MCP->>Audit: Record Action
    Audit-->>MCP: Audit Success
    MCP->>MCP: Execute Desktop Tool
    MCP-->>Agent: JSON-RPC Response
```

Sources: [ARCHITECTURE.md:42-53](ARCHITECTURE.md#L42-L53)

## Configuration Options

Tailscale settings are defined in the `[ports]` and `[fast_lane]` sections of `romper.toml`.

```toml
[ports]
mcp_https = 8443   # Dedicated Tailscale HTTPS port for MCP
fast_https = 8444  # Tailscale Serve HTTPS for WebRTC

[fast_lane]
enabled = false    # Controls if the WebRTC fast lane is published
```

Sources: [config/romper.example.toml:23-32](config/romper.example.toml#L23-L32)

## Summary

Tailscale Integration provides romper with a secure, high-performance management plane. By leveraging Tailscale Serve and Unix sockets, the project ensures that powerful agent tools and low-latency streams remain private to the user's tailnet while benefitting from standard HTTPS encryption and authentication.

---
title: "Introduction to Romper"
wiki_page_id: "page-intro"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [README.md](README.md)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [AGENTS.md](AGENTS.md)
- [romper/apps.py](romper/apps.py)
- [romper/provision/cloudflare.py](romper/provision/cloudflare.py)
- [remote/lib.sh](remote/lib.sh)
- [config/romper.example.toml](config/romper.example.toml)

</details>

# Introduction to Romper

Romper turns a single Ubuntu 24.04 machine into a browser-accessible desktop environment optimized for both human users and AI agents. It provides a secure, streamed Xfce desktop behind Cloudflare Access, manages pinned agent applications, and enables programmatic control via the Model Context Protocol (MCP).

The system prioritizes security through a "closed door" policy. By default, access is restricted to individuals who pass Cloudflare Access authentication, hold a valid MCP token, or have direct control of the `romper` system account. When configured with `agent_root = true`, these access methods grant root privileges on the host machine.

Sources: [README.md:3-12](README.md#L3-L12), [AGENTS.md:3-16](AGENTS.md#L3-L16), [ARCHITECTURE.md:5-9](ARCHITECTURE.md#L5-L9)

## Core System Architecture

Romper operates as a Python package distributed via a bash-based installer. It uses a client-server model where configuration occurs on a local machine (e.g., a Mac) and deployment targets a remote Ubuntu host.

### Connectivity and Streaming Logic
Users access the desktop through two primary lanes:
1.  **Main Lane**: Traffic routes through Cloudflare Access for identity verification and then through a Cloudflare Tunnel (`cloudflared`) to a Selkies websocket stream.
2.  **Fast Lane**: An optional WebRTC-based stream that uses Tailscale for secure, low-latency connectivity.

```mermaid
graph TD
    User[User Browser] --> CF_Access[Cloudflare Access]
    CF_Access --> CF_Tunnel[Cloudflare Tunnel]
    CF_Tunnel --> Selkies_WS[Selkies WebSocket]
    
    Agent[AI Agent] --> Tailscale[Tailscale]
    Tailscale --> MCP_Server[MCP Server]
    Tailscale --> Selkies_RTC[Selkies WebRTC]
    
    Selkies_WS --> Xfce[Xfce Desktop]
    Selkies_RTC --> Xfce
    MCP_Server --> Xfce
```

*This diagram illustrates the secure entry points for both human users and AI agents into the Xfce desktop environment.*

Sources: [ARCHITECTURE.md:12-30](ARCHITECTURE.md#L12-L30), [README.md:5-12](README.md#L5-L12)

### Component Summary

| Component | Description | Files/Ports |
| :--- | :--- | :--- |
| **Xfce Desktop** | The GUI environment running on Xvfb. | `ROMPER_DISPLAY=:77` |
| **Selkies** | Streams the X display to the browser. | Port 8780 (TCP) |
| **MCP Server** | Handles programmatic desktop actions. | Port 8782 (TCP) / 8443 (HTTPS) |
| **Web Service** | Serves the management "wall" and usage pages. | Port 8783 |
| **cloudflared** | Connects the host to the Cloudflare network. | `romper-tunnel.service` |

Sources: [ARCHITECTURE.md:12-24](ARCHITECTURE.md#L12-L24), [config/romper.example.toml:19-35](config/romper.example.toml#L19-L35)

## Security and Identity

Romper secures the host using a combination of identity providers and local firewall rules.

### Cloudflare Access Integration
Romper automates the creation of Cloudflare Zero Trust resources. It configures a "Self-Hosted" application that requires One-Time PIN (OTP) authentication. Only the email address specified in `romper.toml` can receive these codes.

Sources: [romper/provision/cloudflare.py:100-115](romper/provision/cloudflare.py#L100-L115), [romper/provision/cloudflare.py:175-195](romper/provision/cloudflare.py#L175-L195)

### Local Protections
*  **nftables**: The `inet romper` table restricts loopback port access. It resets TCP connections unless they originate from the `romper` or `romper-tunnel` users.
*  **AppArmor**: Romper installs custom AppArmor profiles to sandbox applications, particularly those using Chromium-based engines.
*  **Secret Storage**: Sensitive data like API tokens and restic passwords reside in `/etc/romper/secrets/`, owned by root with `0600` permissions.

Sources: [ARCHITECTURE.md:22-26](ARCHITECTURE.md#L22-L26), [romper/apps.py:734-738](romper/apps.py#L734-L738), [AGENTS.md:17-18](AGENTS.md#L17-L18), [remote/lib.sh:137-142](remote/lib.sh#L137-L142)

## Application Management

Romper manages applications through a "catalog" system. Each app is pinned to a specific version and verified by SHA256 hashes.

### Installation Workflow
The `Installer` class handles app lifecycle. It supports multiple formats, including `.deb` packages, standalone binaries, and custom build scripts.

1.  **Verification**: Compares the binary hash against the pinned recipe hash.
2.  **Isolation**: Installs software under `/opt/romper/apps/` where only root can modify files.
3.  **Wrappers**: Creates shell wrappers in `/opt/romper/apps/bin/` to set environment variables and launch targets.

```mermaid
sequenceDiagram
    participant Admin as Admin (root)
    participant Installer as Romper Installer
    participant Host as Ubuntu Host
    participant Catalog as App Catalog
    
    Admin->>Installer: romper apps install [ID]
    Installer->>Catalog: Fetch Recipe
    Installer->>Host: Verify SHA256 / Check existing
    Installer->>Host: Download/Extract to /opt/romper/apps
    Installer->>Host: Create wrapper in /opt/romper/apps/bin
    Installer-->>Admin: Installation Complete
```

*This sequence shows how Romper ensures application integrity during installation.*

Sources: [romper/apps.py:27-36](romper/apps.py#L27-L36), [romper/apps.py:535-565](romper/apps.py#L535-L565), [romper/apps.py:615-630](romper/apps.py#L615-L630)

## Programmatic Control (MCP)

The Model Context Protocol (MCP) allows AI agents to interact with the desktop. The `romper-mcp` service runs as root but executes desktop actions (like clicking or typing) as the `romper` user.

### MCP Tools
Agents use the following tools to drive the environment:
*  `screenshot`: Captures the current display state.
*  `click`: Simulates mouse clicks.
*  `type`: Sends string input to the active window.
*  `key`: Sends specific key combinations.
*  `launch_app`: Starts a GUI application from the catalog.

All MCP requests are audited. Romper writes to the audit log before performing any desktop action. If the audit write fails, the action is aborted.

Sources: [ARCHITECTURE.md:40-52](ARCHITECTURE.md#L40-L52), [README.md:10-12](README.md#L10-L12)

## Summary of Configuration Options

Users define the system state in `romper.toml`.

| Section | Key | Default | Description |
| :--- | :--- | :--- | :--- |
| `[access]` | `hostname` | Required | The public URL for the desktop. |
| `[desktop]` | `agent_root` | `false` | If true, grants agents root via sudo/polkit. |
| `[desktop]` | `max_width` | `3840` | Maximum X server resolution. |
| `[apps]` | `install` | `"all"` | List of catalog IDs to install during setup. |
| `[fast_lane]` | `enabled` | `false` | Enables WebRTC streaming over Tailscale. |

Sources: [config/romper.example.toml:5-52](config/romper.example.toml#L5-L52)

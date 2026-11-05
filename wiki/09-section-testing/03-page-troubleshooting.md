---
title: "Troubleshooting & Logs"
wiki_page_id: "page-troubleshooting"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/apps.py](romper/apps.py)
- [romper/wall.py](romper/wall.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [remote/lib.sh](remote/lib.sh)
- [tests/wall_smoke.py](tests/wall_smoke.py)
- [romper/provision/cloudflare.py](romper/provision/cloudflare.py)
- [romper/web/wall.html](romper/web/wall.html)
</details>

# Troubleshooting & Logs

Troubleshooting in romper involves inspecting the health and status of its distributed components, including the browser desktop stream, the Model Context Protocol (MCP) server, and the automated app management system. The system tracks state across several key areas: host health, backup status, agent activity, and usage costs.

Logs and status indicators are primarily surfaced through two channels: a "Wall" web interface for high-level monitoring and an audit log for MCP actions. System components use standard Ubuntu facilities like systemd journal for service logs and specific files in `/var/lib/romper/` and `/etc/romper/` for state persistence. Sources: [ARCHITECTURE.md:46-56](ARCHITECTURE.md#L46-L56), [romper/wall.py:186-198](romper/wall.py#L186-L198)

## System Health & The Wall

The Wall is a web interface located at `/romper/` that provides a real-time overview of the host's condition. It serves as the primary starting point for troubleshooting host-level issues.

### Monitoring Components
The system collects diagnostics via a `Wall` class that uses specific readers for different subsystems:

| Component | Metric/Status Source | Description |
| :--- | :--- | :--- |
| **Health** | `/proc/stat`, `/proc/meminfo` | CPU percentage and memory utilization. |
| **Agents** | `/proc/[pid]/exe` | List of installed and currently running agent apps. |
| **Usage** | `usage.sqlite3` | Token counts and estimated costs for the current day. |
| **Backup** | `systemctl show` | Status of `romper-backup.service` and timers. |

Sources: [romper/wall.py:186-198](romper/wall.py#L186-L198), [romper/web/wall.html:150-165](romper/web/wall.html#L150-L165)

### Host Diagnostics Flow
This diagram shows how diagnostics flow from host files to the Wall UI.

```mermaid
flowchart TD
    Proc[Host /proc filesystem] --> Health[read_health Function]
    Health --> WallAPI[Wall API Snapshot]
    DB[(usage.sqlite3)] --> Usage[usage_today Function]
    Usage --> WallAPI
    Systemd[systemctl show] --> Backup[backup_state Function]
    Backup --> WallAPI
    WallAPI --> UI[Wall Web Interface]
    UI -- "Interval: 10s" --> WallAPI
```

Sources: [romper/wall.py:186-215](romper/wall.py#L186-L215), [romper/web/wall.html:180-188](romper/web/wall.html#L180-L188)

## MCP & Desktop Action Troubleshooting

The Model Context Protocol (MCP) server acts as the gateway for agents to control the desktop. Actions are audited before execution to prevent unlogged changes.

### Audit Redaction & Failure
MCP actions follow a strict sequence to ensure accountability:
1. **Audit Write**: The system records the intended action (e.g., `click`, `type`) to an audit log.
2. **Action Execution**: If the audit write succeeds, the desktop tool runs as the `romper` user.
3. **Failure Handling**: If the audit write fails, the desktop action is blocked entirely.

Sources: [ARCHITECTURE.md:40-44](ARCHITECTURE.md#L40-L44), [ARCHITECTURE.md:65-90](ARCHITECTURE.md#L65-L90)

### Connection State
If an agent cannot reach the MCP server, check the following:
- **Tailscale Serve**: MCP is exposed via `https://TAILNET_HOST:8443`. Tailscale proxies this to a root-only Unix socket.
- **Authorization**: Requests must include an `Authorization: Bearer` header with the `mcp` scope.
- **Firewall**: The `inet romper` nftables table resets TCP connections to loopback ports unless the user is `romper` or `romper-tunnel`.

Sources: [ARCHITECTURE.md:20-22](ARCHITECTURE.md#L20-L22), [ARCHITECTURE.md:35-39](ARCHITECTURE.md#L35-L39)

## App Management & Installation Logs

Romper manages applications through a catalog system. Troubleshooting app failures requires checking the local state and package ledger.

### Package Ledger
The system maintains a record of every file and package it creates to ensure a clean uninstall.
- **/var/lib/romper/owned**: Lists paths and nftables tables created by romper.
- **/var/lib/romper/packages**: Lists apt packages installed by romper.
- **/var/lib/romper/apps.json**: Tracks installed app versions, formats, and binary locations.

Sources: [remote/lib.sh:22-24](remote/lib.sh#L22-L24), [romper/apps.py:23-28](romper/apps.py#L23-L28)

### AppArmor Troubleshooting
Apps often run within AppArmor profiles to sandbox their execution. If an app fails to launch or lacks permissions:
1. Check loaded profiles: `cat /sys/kernel/security/apparmor/profiles`.
2. Verify profile status on the Wall: The interface reports if a profile is "missing" or "loaded".
3. Check the setuid helper: For Chromium-based apps, the sandbox requires specific `chrome-sandbox` permissions.

Sources: [romper/apps.py:730-755](romper/apps.py#L730-L755), [romper/wall.py:22-25](romper/wall.py#L22-L25)

## Backup Status

Backup troubleshooting involves checking the `romper-backup.service` state. The Wall interface maps systemd states to user-friendly labels.

| Wall State | Systemd Condition |
| :--- | :--- |
| **Running** | `ActiveState` is `activating` or `active`. |
| **Paused** | `ActiveState` is `inactive` but timer is loaded. |
| **Failed** | `Result` is not `success`. |
| **OK** | `Result` is `success` and `ExecMainExitTimestamp` is recent. |

Sources: [romper/wall.py:155-171](romper/wall.py#L155-L171)

```mermaid
stateDiagram-v2
    [*] --> NotConfigured: No romper.env config
    NotConfigured --> Paused: Setup runs
    Paused --> Running: Timer elapses
    Running --> OK: Success
    Running --> Failed: Exit code != 0
    Failed --> Running: Retry/Timer
    OK --> Running: Next timer
```

Sources: [romper/wall.py:155-171](romper/wall.py#L155-L171)

## Connectivity Issues

### Cloudflare Tunnel
If the desktop is unreachable via the public hostname:
- Check `cloudflared` logs on the host. It runs as `romper-tunnel`.
- Validate the tunnel token in `/etc/romper/secrets/tunnel-token`.
- Use `romper node cloudflare --check` to verify if DNS records and Access policies match the expected configuration.

Sources: [romper/provision/cloudflare.py:16-20](romper/provision/cloudflare.py#L16-L20), [romper/commands/node.py:80-90](romper/commands/node.py#L80-L90)

### Loopback & Firewall
The host uses a restricted loopback environment. You can check port availability using the internal `port_free` helper, which verifies that ports (like 8780-8783) are not occupied by processes outside of romper's control. Sources: [remote/lib.sh:255-275](remote/lib.sh#L255-L275)

## Summary
Troubleshooting a romper instance requires checking the **Wall UI** for host health, the **apps.json** file for software integrity, and **systemd** for service lifecycle issues. Most failures result in an explicit alert on the Wall interface, such as "Could not refresh the desktop picture" or "Could not refresh the wall," indicating communication issues between the web service and host diagnostics. Sources: [romper/web/wall.html:200-210](romper/web/wall.html#L200-L210)

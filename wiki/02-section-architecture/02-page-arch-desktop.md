---
title: "Desktop Node & Streaming"
wiki_page_id: "page-arch-desktop"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [ARCHITECTURE.md](ARCHITECTURE.md)
- [README.md](README.md)
- [remote/stream/web.py](remote/stream/web.py)
- [romper/wall.py](romper/wall.py)
- [romper/web/wall.html](romper/web/wall.html)
- [romper/bench/stream_probe.py](romper/bench/stream_probe.py)
</details>

# Desktop Node & Streaming

Romper provides a remote browser desktop environment by streaming an Xfce desktop from an Ubuntu host to a web browser. The system uses Selkies for streaming and Cloudflare Access for secure authentication. It includes a "Machine Wall" for health monitoring and a "Fast Lane" using WebRTC for lower latency during interactive sessions.

Sources: [README.md:1-5](README.md#L1-L5), [ARCHITECTURE.md:12-20](ARCHITECTURE.md#L12-L20)

## Architecture and Connection Flow

The system runs on Ubuntu 24.04 x86_64. The desktop environment consists of Xvfb and Xfce running on a specific display defined by `ROMPER_DISPLAY`. Selkies serves this display via websockets on a loopback port (default 8780).

### Request Routing
Requests follow a specific path from the browser to the desktop:
1. The browser connects to a Cloudflare Access protected hostname.
2. `cloudflared` (the tunnel) receives the request as the `romper-tunnel` user.
3. Traffic to `/romper` routes to the web service for monitoring and usage pages.
4. Other traffic routes to Selkies for the desktop stream.
5. `nftables` rules restrict loopback port access to the `romper` and `romper-tunnel` users.

Sources: [ARCHITECTURE.md:7-19](ARCHITECTURE.md#L7-L19)

```mermaid
flowchart TD
    User[Browser] --> Access[Cloudflare Access]
    Access --> Tunnel[cloudflared]
    Tunnel -- "/romper" --> Web[Web Pages / Wall]
    Tunnel -- Other --> Selkies[Selkies Streamer]
    Selkies --> Desktop[Xfce on Xvfb]
    Desktop --> Agents[Agent Apps]
```

The diagram shows how external browser requests are authenticated by Cloudflare before being tunneled to internal services.
Sources: [ARCHITECTURE.md:52-62](ARCHITECTURE.md#L52-L62)

## Streaming Lanes

Romper implements two distinct streaming paths: the **Main Lane** (Websockets) and the **Fast Lane** (WebRTC).

### Main Lane (Websockets)
This is the default connection method. It uses Websockets to stream pixels through the Cloudflare tunnel.
*  **Port**: 8780 (default loopback).
*  **Security**: Requires Cloudflare Access token.

### Fast Lane (WebRTC)
The Fast Lane provides a lower-latency experience using WebRTC. It is disabled by default and requires Tailscale for connectivity.
*  **Mechanism**: A second Selkies process runs in WebRTC mode on the same X display.
*  **Access**: Tailscale Serve proxies HTTPS to a root-private Unix socket, which then connects to Selkies.
*  **Media**: WebRTC media traffic uses a dedicated UDP port accessible only through the `tailscale0` interface.

Sources: [ARCHITECTURE.md:12-30](ARCHITECTURE.md#L12-L30)

### Stream Performance Comparison
| Feature | Main Lane | Fast Lane |
| :--- | :--- | :--- |
| **Protocol** | Websockets (TCP) | WebRTC (UDP/TCP) |
| **Authentication** | Cloudflare Access | Tailscale |
| **Discovery** | Public Hostname | Tailnet Hostname |
| **Latency** | Higher | Lower |

Sources: [ARCHITECTURE.md:12-30](ARCHITECTURE.md#L12-L30), [romper/bench/stream_probe.py:456-470](romper/bench/stream_probe.py#L456-L470)

## Machine Wall and Health Monitoring

The "Wall" is a web dashboard that displays the status of the desktop node. It provides real-time information about system health, running agents, and desktop activity.

### Monitoring Components
*  **Health**: Reads `/proc/stat` and `/proc/meminfo` to calculate CPU percentage and memory usage.
*  **Agents**: Identifies running agent applications by scanning `/proc` for processes owned by the `romper` user that match binary or checkout paths in the app catalog.
*  **Thumbnails**: Captures periodic screenshots of the desktop using a helper module that runs as the desktop user.
*  **Backup Status**: Reports the state of `romper-backup.service` and `romper-backup.timer` using `systemctl show`.

Sources: [romper/wall.py:53-100](romper/wall.py#L53-L100), [romper/wall.py:165-180](romper/wall.py#L165-L180), [romper/web/wall.html:120-150](romper/web/wall.html#L120-L150)

```mermaid
sequenceDiagram
    participant Browser
    participant WebServer as romper-web
    participant ProcFS as /proc
    participant Capture as Thumbnail Capture

    Browser->>WebServer: GET /romper/api/wall
    WebServer->>ProcFS: Read stat & meminfo
    WebServer->>ProcFS: Scan for romper processes
    WebServer-->>Browser: Return health & agent list
    Browser->>WebServer: GET /thumbnail
    WebServer->>Capture: Run romper.web.thumbnail
    Capture-->>WebServer: Return PNG bytes
    WebServer-->>Browser: Return Image with X-Romper-Captured-At
```

The sequence shows the polling mechanism where the browser retrieves system metrics and desktop screenshots.
Sources: [romper/wall.py:182-198](romper/wall.py#L182-L198), [romper/web/wall.html:152-180](romper/web/wall.html#L152-L180)

## Client Customization

Romper patches the Selkies web client to optimize the experience for remote desktop use and agent interaction.

### Input Mapping
Romper modifies the Selkies core JavaScript to change how the Mac Command key is handled. Specifically, it maps a lone `Super_L` (Command) key press to `Control_L` instead of `Alt_L`. This prevents the application menu from opening when the user intends to use control chords.
Sources: [remote/stream/web.py:27-28](remote/stream/web.py#L27-L28)

### Resolution Management
A custom script (`romper-screen.js`) is injected into the client's `<head>`. This script intercepts the `window.devicePixelRatio` property. If the browser window exceeds the configured `max_width` or `max_height`, the script lowers the ratio to ensure the requested device pixels fit within the host's hardware limits while maintaining the correct aspect ratio.
Sources: [remote/stream/web.py:31-50](remote/stream/web.py#L31-L50)

## Summary

The Desktop Node & Streaming system integrates Xfce with Selkies to provide a high-performance remote workspace. By utilizing both Websocket and WebRTC lanes, it balances accessibility with performance. The integrated Machine Wall ensures that users and automated monitors can verify host health and agent activity through a unified web interface.

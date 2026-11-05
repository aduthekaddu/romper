---
title: "WebRTC Fast Lane Trial"
wiki_page_id: "page-feat-fastlane"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/bench/stream_probe.py](romper/bench/stream_probe.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [README.md](README.md)
- [config/romper.example.toml](config/romper.example.toml)
- [tests/apps_smoke.py](tests/apps_smoke.py)
</details>

# WebRTC Fast Lane Trial

The WebRTC Fast Lane Trial is a performance-focused streaming mode in Romper that provides a lower-latency alternative to the standard WebSocket-based stream. It runs a second Selkies process in WebRTC mode on the existing X display. This "fast lane" targets direct connectivity over Tailscale to reduce input delay and increase frames per second (FPS) compared to the main lane, which routes through Cloudflare Tunnels.

Sources: [ARCHITECTURE.md:27-31](ARCHITECTURE.md#L27-L31), [README.md:14-14](README.md#L14)

## Architecture and Connectivity

The fast lane operates alongside the main stream. While the main lane uses WebSockets over a Cloudflare Tunnel, the fast lane uses WebRTC for media transport. It specifically leverages Tailscale to publish the stream on the tailnet, bypassing the Cloudflare infrastructure for decreased latency.

### Networking Components

*  **Tailscale Serve:** Sends HTTPS traffic to a root-private Unix socket.
*  **Systemd Proxy:** Connects the Unix socket to the Selkies process running on the loopback interface as the `romper` user.
*  **Nftables:** The `inet romper` table protects loopback ports. It only admits WebRTC media port traffic (UDP) through the `tailscale0` interface.
*  **Media Port:** Uses a dedicated UDP port for WebRTC media, configured via `ROMPER_FAST_MEDIA_PORT`.

Sources: [ARCHITECTURE.md:33-38](ARCHITECTURE.md#L33-L38), [romper/bench/stream_probe.py:273-276](romper/bench/stream_probe.py#L273-L276)

### Request Flow Diagram

This diagram shows how the WebRTC fast lane bypasses Cloudflare Access to reach the desktop via Tailscale.

```mermaid
flowchart TD
    subgraph Mac_Client [Mac Client]
        Agent[Mac Agent]
    end

    subgraph Host_Machine [Ubuntu Host]
        TS[Tailscale]
        FL_Selkies[Selkies WebRTC]
        Desktop[Xfce on Xvfb]
        Socket[Unix Socket]
        Proxy[Systemd Proxy]
    end

    Agent -->|HTTPS/UDP| TS
    TS -->|Proxy| Socket
    Socket --> Proxy
    Proxy -->|Loopback| FL_Selkies
    FL_Selkies --> Desktop
```

Sources: [ARCHITECTURE.md:57-68](ARCHITECTURE.md#L57-L68), [ARCHITECTURE.md:33-37](ARCHITECTURE.md#L33-L37)

## Benchmarking and Verification

The project includes a benchmarking tool, `stream_probe.py`, to compare the WebRTC fast lane against the WebSocket main lane. This probe measures frames per second (FPS), input delay in milliseconds, and host CPU utilization.

### Measurement Methodology

The probe runs a synthetic X11 scene on the host that includes:
*  An 8-bit visual counter to track frame updates.
*  A "click response" area that changes color when a mouse button is pressed.
*  CPU counter readbacks from `/proc/stat`.

The client (Chrome) captures these frames via the Chrome DevTools Protocol (CDP) and analyzes PNG pixels to detect markers.

Sources: [romper/bench/stream_probe.py:1-12](romper/bench/stream_probe.py#L1-L12), [romper/bench/stream_probe.py:100-112](romper/bench/stream_probe.py#L100-L112)

### Performance Metrics Table

| Metric | Goal | Method |
| :--- | :--- | :--- |
| **FPS** | Higher than Main Lane | Counts counter changes in captured PNG frames over 60 seconds. |
| **Input Delay** | Lower than Main Lane | Measures time from `mousedown` in browser to pixel change in stream. |
| **CPU Budget** | Within configured limit | Calculated as a percentage of all host cores during the run. |

Sources: [romper/bench/stream_probe.py:465-475](romper/bench/stream_probe.py#L465-L475), [romper/bench/stream_probe.py:535-545](romper/bench/stream_probe.py#L535-L545)

## Configuration

Fast lane settings are managed in the `romper.toml` file. The trial is disabled by default.

### Configuration Options

| Setting | Type | Description |
| :--- | :--- | :--- |
| `fast_lane.enabled` | Boolean | Enables or disables the second Selkies WebRTC process. |
| `fast_lane.clipboard` | Boolean | Enables clipboard synchronization for the fast lane. |
| `ports.fast_stream` | Integer | Loopback TCP port for Selkies (default 8784). |
| `ports.fast_https` | Integer | Tailscale Serve HTTPS port (default 8444). |
| `ports.fast_media` | Integer | WebRTC media UDP port on tailnet (default 8785). |

Sources: [config/romper.example.toml:31-36](config/romper.example.toml#L31-L36), [config/romper.example.toml:38-42](config/romper.example.toml#L38-L42)

### Enabling the Trial

To start the trial, you must update the configuration and run the start command on the host:

1.  Set `enabled = true` in the `[fast_lane]` section of `romper.toml`.
2.  Run `[host] sudo romper fast-lane start`.

The fast lane follows the display size set by the main lane. Stopping the trial with `sudo romper fast-lane stop` removes the Tailscale Serve ownership record and terminates the WebRTC Selkies process.

Sources: [ARCHITECTURE.md:33-40](ARCHITECTURE.md#L33-L40), [config/romper.example.toml:39-40](config/romper.example.toml#L39-L40)

## Decision Logic (Verdict)

The `stream_probe.py` tool generates a verdict based on the gathered data to decide if the fast lane should be kept:

*  **KEEP**: WebRTC shows higher FPS, lower input delay, and stays within the CPU budget. The difference must be greater than the variation between runs.
*  **REJECT**: WebRTC fails to improve performance or exceeds the host CPU budget.
*  **INCONCLUSIVE**: Results are within the margin of error or fewer than 5 test pairs were run.

Sources: [romper/bench/stream_probe.py:544-565](romper/bench/stream_probe.py#L544-L565)

The WebRTC Fast Lane Trial allows developers to validate latency improvements on their specific hardware and network conditions before committing to the increased CPU overhead of a dual-stream setup.

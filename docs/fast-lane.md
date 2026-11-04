# Try the WebRTC fast lane

The fast lane streams the existing romper desktop over Tailscale. Setup installs the trial. You start it when you want to test it.

1. Add this section to your gitignored `romper.toml`.

   ```toml
   [fast_lane]
   enabled = true
   ```

2. Run `[mac] ./setup HOST` to install this checkout.
3. Run `[host] sudo romper fast-lane start`. Open the returned address in a browser on your tailnet.
4. Run `[host] sudo romper fast-lane status` to check whether the lane is active and published.
5. Run `[host] sudo romper fast-lane stop` to end the trial. This removes the fast lane's Serve entry. MCP keeps its entry.

The main browser lane sets the size of the shared display. The fast lane uses that size. Both browsers send input to the same pointer and keyboard. Give one person or agent control at a time when focus matters. If clipboard sync conflicts with the main lane, set `clipboard = false` under `[fast_lane]` and run setup again. The fast lane still shows the desktop and accepts input.

`[host] sudo romper stop` stops both lanes. Start the fast lane separately after `[host] sudo romper start`.

The default HTTPS port on `TAILNET_HOST` is 8444. The browser also needs UDP port 8785 for WebRTC media. Set `fast_https` and `fast_media` under `[ports]` to change them. The loopback port is `fast_stream`, which defaults to 8784. Set tailnet rules so only people you trust with the desktop can reach those ports. Tailnet access to the fast lane grants control of the desktop without a bearer token or another login. With `agent_root = true`, that means root on the host. See the [threat model](threat-model.md).

## Decide whether to keep the lane

Follow the [host proof recipe](../.agents/skills/verify-romper/references/planned-slices.md#v1-slice-8-webrtc-fast-lane). Set a CPU budget before the run. The test scene changes at 60 Hz. The probe counts frame changes visible in Chrome up to that rate. Compare the same scene on both lanes, and keep the fast lane only if it shows more frames and less input delay within that budget.

## Ubuntu trial result

The fast lane failed the keep rule. The trial stopped and removed its Serve entry.

Chrome ran five alternating 60-second trials per lane at 1280×800. Each run delivered ten clicks to the test window. The WebSocket browser used the SSH relay. WebRTC used Tailscale HTTPS and direct Tailscale UDP. This compares those routes on this host.

| Lane | Median observed frames per second | Median click-to-display delay | Highest run-average host CPU |
| --- | ---: | ---: | ---: |
| WebSocket | 30.48 | 96.68 ms | 2.45% |
| WebRTC | 30.65 | 106.30 ms | 2.64% |

WebSocket runs ranged from 29.43 to 30.77 frames per second and 90.51 to 110.80 ms median delay. WebRTC runs ranged from 30.30 to 30.83 frames per second and 94.90 to 119.06 ms median delay. The host CPU budget was 25% per run.

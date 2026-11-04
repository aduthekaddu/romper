# Human desktop MCP, per-agent displays, and session recording

v1 gave MCP clients six basic tools (`screenshot`, single `click`, `type`, `key`, `scroll`, and `launch_app`) on one shared `:77` display. Concurrent agents fought over one pointer and focused window, and you could not record a session or click named controls. This slice gives any connected MCP client full human control of the desktop, adds isolated `Xvfb` displays per agent, and records sessions to video.

## Expand MCP tools, displays, and recording

- Expand `romper/mcp/tools.py` so any MCP client on the tailnet can drive the desktop like a human. Add `move`, `double_click`, `triple_click`, `drag`, modifier keys on clicks, `windows` (list, focus, move, resize, and close windows via `xdotool`), and `clipboard` (read and write selection text via `xclip`).
- Integrate named accessibility tree inspection and actions on X11 using AT-SPI2 and a pinned build of `agent-desktop` inside the Xfce session. See the [agent-desktop Linux guide](https://agent-browser.dev/desktop/platforms/linux) for its X11 and AT-SPI2 requirements. Expose `a11y_tree` and `a11y_action` through `romper-mcp` so clients can read and trigger buttons, inputs, and menus by control ID without guessing pixel coordinates. Reject stale control references when the active window or tree changes.
- Add a scoped `exec` tool on `romper-mcp` for running non-interactive commands on the host without SSH. Require a dedicated `mcp:exec` token scope created via `[host] sudo romper token add NAME --scope mcp,mcp:exec`. Record the command length, UTF-8 SHA256, working directory, and token name in `/var/log/romper/mcp-audit.jsonl` before execution.
- Add a display manager (`romper/display.py`, `[host] sudo romper display start|stop|list|status`, and MCP tools `display_create`, `display_list`, `display_stop`). Keep `:77` as the primary browser desktop. Allow each agent session or run to start an isolated `Xvfb :N` display with its own Xfce session, `XAUTHORITY` cookie under `/run/romper/`, and optional Selkies stream port. Add an optional `display` argument (defaulting to `:77`) to every desktop and accessibility MCP tool.
- Add a screen recorder (`romper/record.py`, `[host] sudo romper record start|stop|list`, and MCP tools `record_start`, `record_stop`, `record_list`) that captures any active display `:N` with `ffmpeg -f x11grab` into `/var/lib/romper/recordings/<id>.mp4` (`root:romper` mode `0640`). Enforce configurable max duration and disk retention limits, and serve recordings in `romper-web`.
- Update `ARCHITECTURE.md`, `docs/mcp.md`, `docs/host.md`, and `docs/threat-model.md` to document the new tools, `mcp:exec` scope, per-agent displays, and recordings.

## Prove desktop control, isolation, and recording

1. Test argument validation, audit pre-writes, `mcp:exec` scope refusal for standard `mcp` tokens, stale accessibility reference rejection, display lifecycle, and recorder retention in local pytest suites.
2. On the Ubuntu host, connect two independent MCP clients over Tailscale. Have client A drive `:77` and client B create and drive `:78`. Verify that pointer movement, window focus, typing, clipboard writes, and `a11y_action` calls on `:78` do not move the pointer, change focus, or alter clipboard state on `:77`.
3. Verify that a token with only the `mcp` scope receives HTTP 403 or a tool refusal on `exec`, and that a token with `mcp:exec` executes the command as `romper` and writes the hashed audit entry before execution.
4. Start a recording on `:78` while driving a GUI app, stop the recording, verify the `.mp4` file under `/var/lib/romper/recordings/` with `ffprobe`, and confirm playback through `romper-web`.

Follow [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and post the sanitized readbacks, screenshots, and host diff in the pull request comment.

#!/usr/bin/env bash
set -euo pipefail

# The romper desktop session: an Xvfb screen at the configured maximum size,
# then Xfce. romper-desktop.service runs it as the romper user.

: "${ROMPER_DISPLAY:?}" "${ROMPER_MAX_WIDTH:?}" "${ROMPER_MAX_HEIGHT:?}"
export DISPLAY=$ROMPER_DISPLAY
export XDG_RUNTIME_DIR=/run/romper
export XAUTHORITY=$XDG_RUNTIME_DIR/Xauthority
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=XFCE DESKTOP_SESSION=xfce
# romper's desktop defaults come first; the owner's own changes in
# ~/.config still win over them.
export XDG_CONFIG_DIRS=/opt/romper/share/desktop/xdg:/etc/xdg
export LIBGL_ALWAYS_SOFTWARE=1

umask 077
: >"$XAUTHORITY"
xauth -q -f "$XAUTHORITY" add "$DISPLAY" . "$(mcookie)"

# Xvfb cannot grow past the size it starts with, so it starts at the largest
# size the browser may ask for. Selkies then shrinks it to fit the window.
Xvfb "$DISPLAY" -screen 0 "${ROMPER_MAX_WIDTH}x${ROMPER_MAX_HEIGHT}x24" \
  -auth "$XAUTHORITY" -nolisten tcp -noreset -dpi 96 \
  +extension RANDR +extension RENDER +extension COMPOSITE +extension XFIXES &
xvfb=$!

for ((attempt = 0; attempt < 50; attempt++)); do
  xdpyinfo >/dev/null 2>&1 && break
  kill -0 "$xvfb" 2>/dev/null || {
    echo 'Xvfb exited before the display was ready.' >&2
    exit 1
  }
  sleep 0.2
done
xdpyinfo >/dev/null
xset s off s noblank -dpms

exec dbus-run-session -- startxfce4

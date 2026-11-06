#!/usr/bin/env bash
set -euo pipefail

# The romper desktop session: an Xvfb screen at the configured maximum size,
# then Xfce. romper-desktop.service runs it as the romper user.

: "${ROMPER_DISPLAY:?}" "${ROMPER_MAX_WIDTH:?}" "${ROMPER_MAX_HEIGHT:?}"
export DISPLAY=$ROMPER_DISPLAY
export XDG_RUNTIME_DIR=${ROMPER_RUNTIME:-/run/romper}
export XAUTHORITY=$XDG_RUNTIME_DIR/Xauthority
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=XFCE DESKTOP_SESSION=xfce
# romper's desktop defaults come first; the owner's own changes in
# ~/.config still win over them.
export XDG_CONFIG_DIRS=/opt/romper/share/desktop/xdg:/etc/xdg
# The app catalog's CLIs and their menu entries.
export PATH=/opt/romper/bin:/opt/romper/apps/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export XDG_DATA_DIRS=/opt/romper/share:/usr/local/share:/usr/share
export LIBGL_ALWAYS_SOFTWARE=1
export ROMPER_DISPLAY_GENERATION
ROMPER_DISPLAY_GENERATION=$(mcookie)
export GTK_MODULES=atk-bridge QT_ACCESSIBILITY=1 ACCESSIBILITY_ENABLED=1
export AGENT_DESKTOP_HOME=$XDG_RUNTIME_DIR/agent-desktop
mkdir -p "$AGENT_DESKTOP_HOME"
chmod 700 "$AGENT_DESKTOP_HOME"
if [[ ${ROMPER_ISOLATED:-false} == true ]]; then
  export XDG_CONFIG_HOME=$XDG_RUNTIME_DIR/config
  export XDG_CACHE_HOME=$XDG_RUNTIME_DIR/cache
  export XDG_DATA_HOME=$XDG_RUNTIME_DIR/data
  mkdir -p "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME"
fi

umask 077
: >"$XAUTHORITY"
xauth -q -f "$XAUTHORITY" add "$DISPLAY" . "$(mcookie)"

# Xvfb cannot grow past the size it starts with, so it starts at the largest
# size the browser may ask for. Selkies then shrinks it to fit the window.
Xvfb "$DISPLAY" -screen 0 "${ROMPER_MAX_WIDTH}x${ROMPER_MAX_HEIGHT}x24" \
  -auth "$XAUTHORITY" -nolisten tcp -noreset -dpi 96 \
  +extension RANDR +extension RENDER +extension COMPOSITE +extension XFIXES &
xvfb=$!

# ours_only PID succeeds when the display has listening sockets and every one
# of them belongs to PID. ss shows process details only for this account's
# own sockets, so a socket another account holds fails the check.
ours_only() {
  local sockets
  sockets=$(ss -Hxlp | awk -v path="/tmp/.X11-unix/X${DISPLAY#:}" \
    '$5 == path || $5 == "@" path')
  [[ -n $sockets ]] && ! grep -v "pid=$1," <<<"$sockets" | grep -q .
}

# Another X server on this display, run by any account, would see and drive
# the whole session. Start only on a display that this Xvfb alone serves.
for ((attempt = 0; attempt < 50; attempt++)); do
  if ! kill -0 "$xvfb" 2>/dev/null; then
    echo "Xvfb exited before $DISPLAY was ready. Is another X server using it?" >&2
    exit 1
  fi
  ours_only "$xvfb" && xdpyinfo >/dev/null 2>&1 && break
  sleep 0.2
done
if ! ours_only "$xvfb"; then
  echo "Another process also listens on $DISPLAY; refusing to start the desktop on it." >&2
  exit 1
fi
xdpyinfo >/dev/null
xset s off s noblank -dpms

# Apps keep their sign-ins in the Secret Service. The romper account has no
# password to unlock a keyring with, so keyring.py gives it a default keyring
# with an empty password and opens it with the session (see that file).
exec dbus-run-session -- sh -c '
  if command -v gnome-keyring-daemon >/dev/null; then
    gnome-keyring-daemon --start --components=secrets >/dev/null 2>&1 || true
    /usr/bin/python3 -I /opt/romper/libexec/keyring.py || true
  fi
  exec startxfce4'

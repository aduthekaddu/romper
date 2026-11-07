#!/usr/bin/env bash
set -euo pipefail

# The desktop: Xvfb, Xfce with romper's GNOME-style defaults, and the unit
# that keeps the session running.

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"

apt_install xvfb xauth x11-xserver-utils x11-utils dbus-x11 xdg-utils \
  xfce4-session xfwm4 xfce4-panel xfdesktop4 xfce4-settings xfconf \
  xfce4-terminal thunar xfce4-appfinder xfce4-whiskermenu-plugin \
  materia-gtk-theme papirus-icon-theme adwaita-icon-theme librsvg2-common \
  fonts-cantarell fonts-dejavu-core gnome-keyring python3-gi gir1.2-gtk-3.0 at-spi2-core libatk-adaptor xclip ffmpeg

# shellcheck source=/dev/null
source "$ROMPER_REMOTE/versions.env"
agent_desktop=/opt/romper/libexec/agent-desktop
pin="$AGENT_DESKTOP_VERSION $AGENT_DESKTOP_SHA256"
if [[ ! -x $agent_desktop/agent-desktop || ! -x $agent_desktop/agent-desktop-linux-clipboard-owner ||
  $(cat "$agent_desktop/version" 2>/dev/null || true) != "$pin" ]]; then
  rm -f "$agent_desktop/version"
  archive=$ROMPER_RUN/agent-desktop.tar.gz
  fetch "https://github.com/vercel-labs/agent-desktop/releases/download/v$AGENT_DESKTOP_VERSION/agent-desktop-v$AGENT_DESKTOP_VERSION-x86_64-unknown-linux-gnu.tar.gz" \
    "$AGENT_DESKTOP_SHA256" "$archive"
  install -d -m 0755 "$agent_desktop"
  extract=$ROMPER_RUN/agent-desktop
  mkdir -p "$extract"
  tar -xzf "$archive" -C "$extract"
  for binary in agent-desktop agent-desktop-linux-clipboard-owner; do
    source_binary=$(find "$extract" -type f -name "$binary" -print -quit)
    [[ -n $source_binary ]] || die "agent-desktop release has no $binary"
    put "$source_binary" "$agent_desktop/$binary" 0755 || true
  done
  put_text "$agent_desktop/version" 0644 <<<"$pin"
fi
ln -sfn /opt/romper/libexec/agent-desktop/agent-desktop /opt/romper/bin/agent-desktop
for directory in /run/romper-displays /var/lib/romper/recordings; do
  if [[ -e $directory || -L $directory ]] && ! owned "$directory"; then
    die "romper did not create $directory"
  fi
  install -d -o root -g romper -m 0750 "$directory"
  own "$directory"
done
/opt/romper/tools/romper/bin/python -I -m romper.display firewall
unit romper-display@.service romper-display-stream@.service >/dev/null

restart=0
put "$ROMPER_REMOTE/desktop/session.sh" /opt/romper/libexec/desktop-session 0755 && restart=1
put "$ROMPER_REMOTE/desktop/keyring.py" /opt/romper/libexec/keyring.py 0644 && restart=1

defaults=/opt/romper/share/desktop/xdg
rm -rf "$defaults.new"
install -d -m 0755 "${defaults%/*}"
cp -R "$ROMPER_REMOTE/desktop/xdg" "$defaults.new"
chown -R root:root "$defaults.new"
chmod -R u=rwX,go=rX "$defaults.new"
if ! diff -r "$defaults.new" "$defaults" >/dev/null 2>&1; then
  rm -rf "$defaults"
  mv "$defaults.new" "$defaults"
  log 'Desktop defaults changed; they apply when the session next starts.'
else
  rm -rf "$defaults.new"
fi

[[ -n $(unit romper-desktop.service) ]] && restart=1
[[ -e $ROMPER_RUN/restart-desktop ]] && restart=1
systemctl enable --quiet romper-desktop.service
if ((restart)) && systemctl is-active --quiet romper-desktop.service; then
  log 'Restarting the desktop session to apply its new settings'
  systemctl restart romper-desktop.service
fi

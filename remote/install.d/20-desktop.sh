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
  fonts-cantarell fonts-dejavu-core gnome-keyring python3-gi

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

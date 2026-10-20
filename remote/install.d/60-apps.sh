#!/usr/bin/env bash
set -euo pipefail

# The app catalog. The recipes, romper's AppArmor profiles and the dock's
# icons go to /opt/romper/share, the romper account gets the apps' wrappers
# on its PATH, and romper apps install adds each app in romper.toml's
# [apps] list that is not installed yet. Installed apps change version only
# through romper apps update.

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"

# xdotool finds app windows. git and libatomic1 are what the Hermes install
# script needs.
apt_install xdotool git libatomic1

share=/opt/romper/share
copy_tree() {
  local source=$1 dest=$2
  rm -rf "$dest.new"
  cp -R "$source" "$dest.new"
  chown -R root:root "$dest.new"
  chmod -R u=rwX,go=rX "$dest.new"
  rm -rf "$dest"
  mv "$dest.new" "$dest"
}
copy_tree "${ROMPER_REMOTE%/remote}/catalog" "$share/catalog"
copy_tree "$ROMPER_REMOTE/apparmor" "$share/apparmor"
copy_tree "$ROMPER_REMOTE/desktop/dock/icons" "$share/icons"

put_text "$PROFILE_D" 0644 <<'PROFILE' || true
# romper: the romper account runs the app catalog's CLIs from here.
if [ "$(id -un)" = romper ]; then
  PATH=/opt/romper/apps/bin:$PATH
fi
PROFILE
own "$PROFILE_D"

read -ra apps <<<"$ROMPER_APPS"
if [[ ${apps[*]} == all ]]; then
  /opt/romper/bin/romper apps install --all
elif ((${#apps[@]})); then
  /opt/romper/bin/romper apps install "${apps[@]}"
fi

#!/usr/bin/env bash
set -euo pipefail

# Selkies, pinned by version and sha256, behind a launcher that clamps every
# screen size to the configured maximum. It serves romper's copy of its web
# client (see stream/web.py). romper start starts it.

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"
# shellcheck source=/dev/null
source "$ROMPER_REMOTE/versions.env"

restart=0
installed=$(dpkg-query -W -f '${db:Status-Status} ${Version}' selkies 2>/dev/null || true)
if [[ $installed == installed* ]] && ! grep -qxF selkies "$PACKAGES" 2>/dev/null; then
  die 'Selkies is already installed and romper did not install it. romper will not change it.'
fi
if [[ $installed != "installed $SELKIES_VERSION"-* ]]; then
  log "Installing Selkies $SELKIES_VERSION"
  deb=$ROMPER_RUN/selkies-$SELKIES_VERSION-ubuntu24.04-amd64.deb
  fetch "https://github.com/selkies-project/selkies/releases/download/$SELKIES_VERSION/${deb##*/}" \
    "$SELKIES_DEB_SHA256" "$deb"
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 \
    apt-get install -y -qq --no-install-recommends "$deb" >/dev/null
  record_package selkies
  restart=1
fi

web=/opt/romper/share/selkies-web
sources=(/opt/selkies/lib/python3*/site-packages/selkies/selkies_web)
python3 "$ROMPER_REMOTE/stream/web.py" "${sources[0]}" "$ROMPER_RUN/web" \
  "$ROMPER_MAX_WIDTH" "$ROMPER_MAX_HEIGHT"
if ! diff -r "$ROMPER_RUN/web" "$web" >/dev/null 2>&1; then
  rm -rf "$web"
  cp -R "$ROMPER_RUN/web" "$web"
  chmod -R u=rwX,go=rX "$web"
  restart=1
fi
put "$ROMPER_REMOTE/stream/selkies_launch.py" /opt/romper/libexec/selkies_launch.py 0644 && restart=1
[[ -n $(unit romper-stream.service) ]] && restart=1
if ((restart)) && systemctl is-active --quiet romper-stream.service; then
  systemctl restart romper-stream.service
fi

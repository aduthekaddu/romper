#!/usr/bin/env bash
set -euo pipefail

# cloudflared, pinned by version and sha256, and the Cloudflare side: Access
# app, tunnel and DNS record. The first run asks for the Cloudflare API token.

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"
# shellcheck source=/dev/null
source "$ROMPER_REMOTE/versions.env"

restart=0
binary=/opt/romper/bin/cloudflared
if [[ $("$binary" --version 2>/dev/null) != *" $CLOUDFLARED_VERSION "* ]]; then
  log "Installing cloudflared $CLOUDFLARED_VERSION"
  fetch "https://github.com/cloudflare/cloudflared/releases/download/$CLOUDFLARED_VERSION/cloudflared-linux-amd64" \
    "$CLOUDFLARED_SHA256" "$ROMPER_RUN/cloudflared"
  install -m 0755 "$ROMPER_RUN/cloudflared" "$binary"
  restart=1
fi

token_before=$(sha256sum /etc/romper/secrets/tunnel-token 2>/dev/null || true)
/opt/romper/bin/romper node cloudflare
[[ $(sha256sum /etc/romper/secrets/tunnel-token) != "$token_before" ]] && restart=1

[[ -n $(unit romper-tunnel.service) ]] && restart=1
if ((restart)) && systemctl is-active --quiet romper-tunnel.service; then
  systemctl restart romper-tunnel.service
fi

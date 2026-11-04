#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"

put_text /opt/romper/share/fast-lane-rtc.json 0644 <<'RTC' || true
{"iceServers":[]}
RTC

fast_origin=
if [[ $ROMPER_FAST_ENABLED == true ]]; then
  tailnet_dns='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$'
  if ! fast_host=$(jq -er '.tailnet_host | select(type == "string")' "$ETC/tailscale.json") ||
    ! [[ $fast_host =~ $tailnet_dns ]]; then
    die 'the fast lane needs a Tailscale DNS name'
  fi
  fast_origin="https://$fast_host:$ROMPER_FAST_HTTPS_PORT"
fi
fast_origin_changed=0
if put_text /opt/romper/share/fast-lane-origin.env 0600 <<ORIGIN
ROMPER_FAST_ALLOWED_ORIGIN=$fast_origin
ORIGIN
then
  fast_origin_changed=1
fi

cat >"$ROMPER_REMOTE/units/romper-fast-proxy.socket" <<'SOCKET'
[Unit]
Description=romper private WebRTC stream socket
PartOf=romper-stream-fast.service

[Socket]
ListenStream=/run/romper-fast-proxy/http.sock
SocketMode=0600
DirectoryMode=0700
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
SOCKET

cat >"$ROMPER_REMOTE/units/romper-fast-proxy.service" <<'PROXY'
[Unit]
Description=romper WebRTC socket proxy
Requires=romper-fast-proxy.socket romper-stream-fast.service
After=romper-fast-proxy.socket romper-stream-fast.service
PartOf=romper-fast-proxy.socket

[Service]
User=romper
Group=romper
EnvironmentFile=/etc/romper/romper.env
ExecStart=/usr/lib/systemd/systemd-socket-proxyd 127.0.0.1:${ROMPER_FAST_STREAM_PORT}
NoNewPrivileges=yes
PROXY

fast_units_changed=$(unit romper-stream-fast.service romper-fast-proxy.socket romper-fast-proxy.service)
if [[ -n $fast_units_changed ]] || ((fast_origin_changed)); then
  systemctl try-restart romper-stream-fast.service
fi

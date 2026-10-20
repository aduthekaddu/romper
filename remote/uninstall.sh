#!/usr/bin/env bash
set -euo pipefail

# Usage: uninstall.sh STAGE [--cloudflare]
# romper uninstall HOST runs this on the host as root. It removes what romper
# installed and leaves the romper account and its home, the packages romper
# installed (listed in /var/lib/romper/packages) and Tailscale in place.

stage=${1:?usage: uninstall.sh STAGE [--cloudflare]}
cloudflare=0
[[ ${2-} == --cloudflare ]] && cloudflare=1
# shellcheck source=remote/lib.sh
source "$stage/remote/lib.sh"
[[ $EUID -eq 0 ]] || die 'uninstall.sh must run as root.'

units=(romper-tunnel.service romper-stream.service romper-desktop.service romper-firewall.service)

if ((cloudflare)); then
  systemctl stop romper-tunnel.service 2>/dev/null || true
  if [[ -x /opt/romper/bin/romper ]]; then
    /opt/romper/bin/romper node cloudflare --delete
  else
    # A plain uninstall already removed /opt/romper: run the wheel that
    # romper uninstall sent with this script.
    wheels=("$stage"/romper-*.whl)
    [[ -f ${wheels[0]} ]] || die 'romper uninstall sent no romper wheel to delete with.'
    lib=$(mktemp -d)
    trap 'rm -rf "$lib"' EXIT
    python3 -m zipfile -e "${wheels[0]}" "$lib"
    PYTHONPATH=$lib python3 -c 'import sys; from romper.cli import main; sys.exit(main())' \
      node cloudflare --delete
  fi
fi

for unit in "${units[@]}"; do
  if [[ -e /etc/systemd/system/$unit ]]; then
    log "Removing $unit"
    systemctl disable --now --quiet "$unit" || true
    rm -f "/etc/systemd/system/$unit"
  fi
done
systemctl daemon-reload
nft list table inet romper >/dev/null 2>&1 && nft delete table inet romper

rm -f /etc/sudoers.d/romper /etc/polkit-1/rules.d/49-romper.rules
rm -rf /opt/romper
[[ -L /usr/local/bin/romper ]] && rm -f /usr/local/bin/romper

if ((cloudflare)); then
  rm -rf /etc/romper
else
  rm -f /etc/romper/romper.env /etc/romper/nftables.nft
  log 'Kept /etc/romper: settings, secrets and the Cloudflare record, for a later setup or uninstall --cloudflare.'
fi
log 'Kept the romper account and its home, the packages romper installed, and Tailscale.'

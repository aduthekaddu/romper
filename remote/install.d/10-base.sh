#!/usr/bin/env bash
set -euo pipefail

# Base packages, the romper and romper-tunnel accounts, romper's root access
# when agent_root is on, and Tailscale.

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"
# shellcheck source=/dev/null
source "$ROMPER_REMOTE/versions.env"

apt_install ca-certificates curl jq nftables sudo

if ! id romper >/dev/null 2>&1; then
  log 'Creating the romper account'
  useradd --create-home --user-group --shell /bin/bash --comment 'romper desktop' romper
  passwd --quiet --lock romper
fi
if ! id romper-tunnel >/dev/null 2>&1; then
  log 'Creating the romper-tunnel account for cloudflared'
  useradd --system --user-group --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin --comment 'romper Cloudflare Tunnel' romper-tunnel
fi

sudoers=/etc/sudoers.d/romper
polkit=/etc/polkit-1/rules.d/49-romper.rules
if [[ $ROMPER_AGENT_ROOT == true ]]; then
  printf 'romper ALL=(ALL:ALL) NOPASSWD: ALL\n' >"$ROMPER_RUN/sudoers"
  visudo -cqf "$ROMPER_RUN/sudoers" || die 'the sudoers entry did not validate'
  put "$ROMPER_RUN/sudoers" "$sudoers" 0440 && log 'romper may use sudo without a password'
  put_text "$polkit" 0644 <<'EOF' && log 'polkit approves every romper request'
// romper: agent_root = true. The romper user is approved without a password.
polkit.addRule(function (action, subject) {
  if (subject.user === "romper") {
    return polkit.Result.YES;
  }
});
EOF
else
  rm -f "$sudoers" "$polkit"
fi

/opt/romper/bin/romper node tailscale \
  --version "$TAILSCALE_VERSION" --keyring-sha256 "$TAILSCALE_KEYRING_SHA256"

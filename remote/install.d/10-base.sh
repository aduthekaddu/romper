#!/usr/bin/env bash
set -euo pipefail

# Base packages, the romper, romper-tunnel and romper-run accounts, romper's
# root access when agent_root is on, and Tailscale.

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"
# shellcheck source=/dev/null
source "$ROMPER_REMOTE/versions.env"

apt_install ca-certificates curl jq nftables sudo

# The romper account has a locked password: nobody logs in to it, and with
# agent_root its sudo needs none.
account romper /home/romper --create-home --user-group --shell /bin/bash \
  --comment 'romper desktop'
private_home romper /home/romper
passwd --quiet --lock romper
account romper-tunnel /nonexistent --system --user-group --no-create-home \
  --shell /usr/sbin/nologin --comment 'romper Cloudflare Tunnel'
# Coding runs never join romper or sudo; preflight refuses any other group.
account romper-run /nonexistent --system --user-group --no-create-home \
  --shell /usr/sbin/nologin --comment 'romper coding runs'

if [[ $ROMPER_AGENT_ROOT == true ]]; then
  printf 'romper ALL=(ALL:ALL) NOPASSWD: ALL\n' >"$ROMPER_RUN/sudoers"
  visudo -cqf "$ROMPER_RUN/sudoers" || die 'the sudoers entry did not validate'
  put "$ROMPER_RUN/sudoers" "$SUDOERS" 0440 && log 'romper may use sudo without a password'
  own "$SUDOERS"
  put_text "$POLKIT" 0644 <<'EOF' && log 'polkit approves every romper request'
// romper: agent_root = true. The romper user is approved without a password.
polkit.addRule(function (action, subject) {
  if (subject.user === "romper") {
    return polkit.Result.YES;
  }
});
EOF
  own "$POLKIT"
else
  for path in "$SUDOERS" "$POLKIT"; do
    if owned "$path"; then
      rm -f "$path"
      forget "$path"
    fi
  done
fi

/opt/romper/bin/romper node tailscale \
  --version "$TAILSCALE_VERSION" --keyring-sha256 "$TAILSCALE_KEYRING_SHA256"

#!/usr/bin/env bash
set -euo pipefail

# The run daemon and the state it owns. Coding runs live under
# /var/lib/romper/runs. That directory and each run directory under it give the
# romper-run account the group search bit and nothing else, so a worker can
# reach the two directories the sandbox mounts for its own run and cannot list
# any other. The runs database, the snapshot repositories, the locks and the
# audit log stay readable by root alone. The daemon runs as root and refuses
# every run until the host launcher lands.

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"

state=/var/lib/romper/runs
audit=/var/log/romper/runs-audit.jsonl
romper=/opt/romper/bin/romper
bwrap=/usr/bin/bwrap
sandbox=/opt/romper/libexec/romper-run-bwrap

id -u romper-run >/dev/null 2>&1 ||
  die 'the romper-run account is missing, so coding runs have no account to run as. Run setup again to create it.'

if [[ -e $state || -L $state ]]; then
  owned "$state" || die "$state exists but romper did not create it."
  [[ -d $state && ! -L $state ]] || die "$state must be a regular directory."
fi
install -d -o root -g romper-run -m 0710 "$state"
own "$state"

# The MCP step created /var/log/romper, root-owned and 0700, before this one.
if [[ -e $audit || -L $audit ]]; then
  owned "$audit" || die "$audit exists but romper did not create it."
  [[ -f $audit && ! -L $audit ]] || die "$audit must be a regular file."
else
  install -o root -g root -m 0600 /dev/null "$audit"
  own "$audit"
fi
chmod 0600 "$audit"

apt_install bubblewrap
# The daemon hands a worker its two directories as open file descriptors, and
# bubblewrap checks each mount against the descriptor's device and inode.
# Ubuntu backported --bind-fd into 0.9.0; without it there is no safe mount.
help=$("$bwrap" --help 2>&1) || true
[[ $help == *--bind-fd* ]] ||
  die "$bwrap does not support --bind-fd, so a run's directories cannot be mounted safely. Update bubblewrap, then run setup again."
# This copy alone carries the AppArmor profile that lets it create user
# namespaces, and only root and romper-run may run it.
install -D -o root -g romper-run -m 0750 "$bwrap" "$sandbox"

profile=$APPARMOR_DIR/romper-run-bwrap
if [[ -e $profile || -L $profile ]]; then
  owned "$profile" || die "$profile exists but romper did not create it."
fi
put "$ROMPER_REMOTE/apparmor/romper-run-bwrap" "$profile" 0644 || true
own "$profile"
apparmor_parser -r -W "$profile"

# A worker's sandbox has its own network namespace, so a helper outside it
# carries what the worker sends to the internet. The helper runs as
# romper-run, so the firewall judges each of its sockets like any other
# romper-run socket. libslirp0 is the library it uses.
apt_install slirp4netns libslirp0

unit romper-runs.service
systemctl enable --quiet romper-runs.service
systemctl restart romper-runs.service
ready=0
for ((attempt = 0; attempt < 30; attempt++)); do
  if systemctl is-active --quiet romper-runs.service; then
    ready=1
    break
  fi
  sleep 1
done
((ready)) || die 'the run daemon did not start.'
# The service is active once the daemon sends READY=1. Ask the daemon itself
# for the run list too, so setup ends with a store it opened and answered from.
ready=0
for ((attempt = 0; attempt < 30; attempt++)); do
  if "$romper" run list --json >/dev/null; then
    ready=1
    break
  fi
  systemctl is-active --quiet romper-runs.service ||
    die 'the run daemon stopped before it listed its runs.'
  sleep 1
done
((ready)) || die 'the run daemon did not list its runs.'

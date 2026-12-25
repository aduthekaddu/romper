#!/usr/bin/env bash
set -euo pipefail

# Usage: install.sh STAGE
# ./setup runs this on the host as root. STAGE holds the romper wheel, this
# remote/ folder and romper.toml. Safe to run again: each step checks what is
# already in place.

stage=${1:?usage: install.sh STAGE}
export ROMPER_REMOTE=$stage/remote
# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"
# shellcheck source=/dev/null
source "$ROMPER_REMOTE/versions.env"

[[ $EUID -eq 0 ]] || die 'install.sh must run as root.'
# shellcheck source=/dev/null
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]] ||
  die "romper supports Ubuntu 24.04 on x86_64, not $PRETTY_NAME on $(uname -m)."
lock_host
preflight
install_dirs=("$OPT/bin" "$OPT/libexec" "$OPT/share")
for dir in "${install_dirs[@]}" "$OPT/tools"; do
  if unsafe=$(unsafe_ancestor "$dir"); then die "$unsafe"; fi
done

ROMPER_RUN=$(mktemp -d)
export ROMPER_RUN
trap 'rm -rf "$ROMPER_RUN"' EXIT
umask 022

install -d -m 0755 "$OPT" "${install_dirs[@]}"
rm -f "$OPT_MARKER"
printf 'romper\n' >"$OPT_MARKER"
install -d -m 0700 "$ETC" "$ETC/secrets"
own "$ETC"

if [[ $(/opt/romper/bin/uv --version 2>/dev/null) != "uv $UV_VERSION"* ]]; then
  log "Installing uv $UV_VERSION"
  fetch "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" \
    "$UV_SHA256" "$ROMPER_RUN/uv.tar.gz"
  tar -xzf "$ROMPER_RUN/uv.tar.gz" -C "$ROMPER_RUN" --strip-components=1 \
    uv-x86_64-unknown-linux-gnu/uv
  install -m 0755 "$ROMPER_RUN/uv" /opt/romper/bin/uv
fi

# A run daemon from an earlier setup runs the code this step is about to
# replace and owns the runs going right now. Stop it first: it settles those
# runs as interrupted, and 96-runs.sh starts the new code at the end of setup.
if ours_unit romper-runs.service; then
  runs_load=$(systemctl show -P LoadState romper-runs.service) ||
    die 'cannot check the run daemon before replacing romper.'
  # A unit file removed under a running daemon reads not-found while the
  # daemon still owns the runs, so the active state decides as well.
  if [[ $runs_load != not-found ]] || ! unit_dead romper-runs.service; then
    log 'Stopping the run daemon; the runs going now end as interrupted'
    systemctl stop romper-runs.service || true
    # Stopping an unloaded unit can report an error once its process has
    # ended, so what counts is systemd saying the daemon has gone. No answer
    # is not that answer: the daemon may still own the runs.
    unit_dead romper-runs.service ||
      die 'cannot stop the run daemon, so romper was not replaced.'
  fi
fi

log 'Installing the romper package'
wheels=("$stage"/romper-*.whl)
UV_TOOL_DIR=/opt/romper/tools UV_TOOL_BIN_DIR=/opt/romper/bin UV_PYTHON_DOWNLOADS=never \
  UV_NO_CACHE=1 /opt/romper/bin/uv tool install --quiet --force --reinstall \
  --python /usr/bin/python3 "${wheels[0]}"
ln -sfn /opt/romper/bin/romper /usr/local/bin/romper

env_file=$ROMPER_RUN/romper.env
/opt/romper/bin/romper node env --config "$stage/romper.toml" >"$env_file"
echo 'ROMPER_DISPLAY=:77' >>"$env_file"
if [[ -f $ETC/romper.env ]] && ! cmp -s "$env_file" "$ETC/romper.env"; then
  # Stop what listens on romper's ports before the ports or the firewall
  # change; romper start brings them back with the new settings.
  log 'Settings changed; the stream restarts at the end of setup'
  systemctl stop romper-tunnel.service romper-stream.service 2>/dev/null || true
  if ours_unit romper-stream-fast.service; then /opt/romper/bin/romper fast-lane stop; fi
  if ours_unit romper-mcp.service; then systemctl stop romper-mcp.service; fi
  if ours_unit romper-web.service; then systemctl stop romper-web.service; fi
  screen='^ROMPER_(DISPLAY|MAX_WIDTH|MAX_HEIGHT)='
  if ! diff <(grep -E "$screen" "$env_file") <(grep -E "$screen" "$ETC/romper.env") >/dev/null; then
    : >"$ROMPER_RUN/restart-desktop"
  fi
fi
put "$stage/romper.toml" "$ETC/romper.toml" 0600 || true
put "$env_file" "$ETC/romper.env" 0600 || true
set -a
# shellcheck source=/dev/null
source "$ETC/romper.env"
set +a

for script in "$ROMPER_REMOTE"/install.d/*.sh; do
  log "Running ${script##*/}"
  bash "$script"
done

log 'Starting the desktop stream'
/opt/romper/bin/romper start

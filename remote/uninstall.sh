#!/usr/bin/env bash
set -euo pipefail

# Usage: uninstall.sh STAGE [--cloudflare]
# romper uninstall HOST runs this on the host as root. It removes what romper
# installed and leaves the romper, romper-tunnel and romper-run accounts, the
# romper home, the packages romper installed (listed in
# /var/lib/romper/packages) and Tailscale in place.

stage=${1:?usage: uninstall.sh STAGE [--cloudflare]}
cloudflare=0
[[ ${2-} == --cloudflare ]] && cloudflare=1
# shellcheck source=remote/lib.sh
source "$stage/remote/lib.sh"
[[ $EUID -eq 0 ]] || die 'uninstall.sh must run as root.'
lock_host
if unsafe=$(unsafe_ancestor "$OPT"); then die "$unsafe"; fi

# Remove nothing unless romper recorded creating every romper-named unit,
# root-access file, config folder and table here; a partial uninstall could leave
# passwordless root behind while looking complete.
found=$(unowned)
if [[ -n $found ]]; then
  die "romper did not record creating these, so uninstall changed nothing. Check and remove them by hand: ${found//$'\n'/, }"
fi

# The run daemon owns the runs going right now, and each worker sits in a
# scope bound to its service. Stop it before anything else goes, so it settles
# those runs and its workers die with their scopes.
if ours_unit romper-runs.service; then
  runs_load=$(systemctl show -P LoadState romper-runs.service) || die 'cannot check the run daemon before uninstall.'
  # A unit file removed under a running daemon reads not-found while the
  # daemon still owns the runs, so the active state decides as well.
  if [[ $runs_load != not-found ]] || ! unit_dead romper-runs.service; then
    systemctl stop romper-runs.service || true
    # Stopping an unloaded unit can report an error once its process has
    # ended, so what counts is systemd saying the daemon has gone. No answer
    # is not that answer: the daemon may still own the runs and the workers.
    unit_dead romper-runs.service ||
      die 'cannot stop the run daemon before uninstall.'
  fi
fi

if ours_unit romper-mcp.service; then
  mcp_load=$(systemctl show -P LoadState romper-mcp.service) || die 'cannot check the MCP service before uninstall.'
  if [[ $mcp_load != not-found ]]; then
    systemctl stop romper-mcp.service || die 'cannot stop the MCP service before uninstall.'
  fi
fi

if ours_unit romper-display@.service && [[ -x /opt/romper/tools/romper/bin/python ]]; then
  /opt/romper/tools/romper/bin/python -I - <<'PYTHON'
from romper.display import DisplayManager
from romper.record import Recorder
for recording in Recorder.configured().list():
    if recording.state == "running":
        Recorder.configured().stop(recording.id)
for session in DisplayManager().list():
    if session.display != ":77":
        DisplayManager().stop(session.display)
PYTHON
fi

if [[ -f $ETC/fast-lane-serve.json ]] || ours_unit romper-stream-fast.service; then
  [[ -x /opt/romper/bin/romper ]] || die 'cannot remove the fast lane without the installed CLI.'
  /opt/romper/bin/romper fast-lane stop
fi

if [[ -f $ETC/mcp-serve.json ]]; then
  [[ -x /opt/romper/bin/romper ]] || die 'cannot remove the recorded MCP entry without the installed CLI.'
  /opt/romper/bin/romper mcp unpublish
fi

if [[ -f $ETC/runs-serve.json ]]; then
  [[ -x /opt/romper/bin/romper ]] || die 'cannot remove the recorded run service entry without the installed CLI.'
  /opt/romper/bin/romper run serve disable
fi

if ((cloudflare)); then
  if owned "$UNIT_DIR/romper-tunnel.service"; then
    systemctl stop romper-tunnel.service 2>/dev/null || true
  fi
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

# Only what romper recorded creating is removed; anything else of the same
# name is left alone and named.
for ((i = ${#UNITS[@]} - 1; i >= 0; i--)); do
  path=$UNIT_DIR/${UNITS[i]}
  if ours_unit "${UNITS[i]}"; then
    log "Removing ${UNITS[i]}"
    systemctl disable --now --quiet "${UNITS[i]}" 2>/dev/null || true
    rm -f "$path"
    forget "$path"
  elif [[ -e $path ]]; then
    log "Left $path: romper did not create it"
  fi
done
systemctl daemon-reload
for path in "$UNIT_DIR/romper-backup.timer.d/schedule.conf" \
  "$UNIT_DIR/romper-backup.service.d/repository.conf" \
  "$UNIT_DIR/romper-restore-check.service.d/repository.conf"; do
  if owned "$path"; then
    rm -f "$path"
    if owned "${path%/*}" && rmdir "${path%/*}" 2>/dev/null; then forget "${path%/*}"; fi
    forget "$path"
  fi
done
systemctl daemon-reload
log 'Kept backup repositories, encryption keys, backend credentials and backup state.'
log 'Kept MCP token hashes and the private audit log. Revoke clients with romper token revoke --all before uninstall.'
if owned "$TABLE"; then
  if table_exists; then nft delete table inet romper; fi
  forget "$TABLE"
fi
for path in "$SUDOERS" "$POLKIT" "$PROFILE_D"; do
  if owned "$path"; then
    rm -f "$path"
    forget "$path"
  fi
done
for path in "$APPARMOR_DIR"/romper-*; do
  if [[ -e $path ]] && owned "$path"; then
    log "Removing the AppArmor profile ${path##*/}"
    apparmor_parser -R "$path" 2>/dev/null || true
    rm -f "$path"
    forget "$path"
  fi
done
# The Hermes runtime a coding run drives, one tree per version that setup
# built and recorded. Removing $OPT below takes them with it, and the record
# has to go with the tree: the ledger outlives an uninstall, and a path still
# in it is a path the next setup would take over. The install the desktop
# uses, in the romper home, is not named here at all and stays where it is.
#
# $OPT is romper's own folder: install.sh made it and wrote the marker inside
# it, setup refuses a folder of that name it did not make, and uninstall
# removes it whole. So a tree under it that romper did not record goes with
# the folder, and uninstall says so, because the line that removes the folder
# is a few lines below. With no marker the folder is not romper's to remove,
# and a tree romper did not record stays where it is.
#
# Only the last component of a recorded path is the path's own: the glob below
# walks through whatever stands above it and `rm -rf` follows what it finds, so
# a link at $OPT or at either directory under it points every recorded path
# into a tree romper never made, and a directory another account may write is
# one it can swap for its own between the glob and the removal. Then nothing
# under it is romper's to remove, whatever the ledger says, and the record
# stays for a next setup to judge against the chain it finds.
opt_goes=0
if [[ -e $OPT ]] && owned_marker; then opt_goes=1; fi
hermes_runtimes=$OPT/apps/hermes-run
if unsafe=$(unsafe_ancestor "$hermes_runtimes"); then
  log "Left the Hermes runtimes coding runs drive: $unsafe"
else
  for path in "$hermes_runtimes"/*; do
    if [[ -d $path && ! -L $path ]] && owned "$path"; then
      log "Removing the Hermes runtime ${path##*/} that coding runs drive"
      rm -rf "$path"
      forget "$path"
    elif [[ -e $path || -L $path ]]; then
      if ((opt_goes)); then
        log "Removing $path with $OPT: romper did not record creating it, and $OPT is romper's own folder"
      else
        log "Left $path: romper did not create it"
      fi
    fi
  done
  rmdir "$hermes_runtimes" 2>/dev/null || true
fi
if ((opt_goes)); then rm -rf "$OPT"; fi
if [[ -L $LINK && $(readlink "$LINK") == "$OPT/bin/romper" ]]; then rm -f "$LINK"; fi

if ((cloudflare)); then
  cleanup_etc
else
  rm -f "$ETC/romper.env" "$ETC/nftables.nft"
  log "Kept $ETC: settings, secrets and the Cloudflare record, for a later setup or uninstall --cloudflare."
fi
log 'Kept the coding runs in /var/lib/romper/runs and the run log /var/log/romper/runs-audit.jsonl.'
log 'Kept the romper, romper-tunnel and romper-run accounts, the romper home, the packages romper installed, and Tailscale.'
log 'Kept the apps installed as packages and their /etc/default files, which keep their vendors from adding apt sources. Remove an app first with romper apps remove ID on the host.'

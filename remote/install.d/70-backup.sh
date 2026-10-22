#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"
# shellcheck source=/dev/null
source "$ROMPER_REMOTE/versions.env"

timers=(romper-backup.timer romper-restore-check.timer)
if [[ $ROMPER_BACKUP_CONFIGURED != true ]]; then
  for timer in "${timers[@]}"; do
    if ours_unit "$timer"; then systemctl disable --now "$timer"; fi
  done
  log 'Backup is not configured; kept any repository, credentials and pause state.'
  exit 0
fi

schedule=$(/opt/romper/bin/romper backup calendar)
systemd-analyze calendar "$schedule" >/dev/null || die 'backup.schedule is not a valid systemd calendar.'

binary=/opt/romper/bin/restic
if [[ $("$binary" version 2>/dev/null) != "restic $RESTIC_VERSION "* ]]; then
  apt_install bzip2
  fetch "https://github.com/restic/restic/releases/download/v$RESTIC_VERSION/restic_${RESTIC_VERSION}_linux_amd64.bz2" \
    "$RESTIC_BZ2_SHA256" "$ROMPER_RUN/restic.bz2"
  bzip2 -dc "$ROMPER_RUN/restic.bz2" >"$ROMPER_RUN/restic"
  install -m 0755 "$ROMPER_RUN/restic" "$binary"
fi

/opt/romper/bin/romper backup configure
unit romper-backup.service romper-backup.timer romper-restore-check.service romper-restore-check.timer
override=$UNIT_DIR/romper-backup.timer.d/schedule.conf
install -d -m 0755 "${override%/*}"
own "${override%/*}"
if [[ -e $override || -L $override ]] && ! owned "$override"; then
  die 'the backup schedule override exists but romper did not create it.'
fi
printf '[Timer]\nOnCalendar=\nOnCalendar=%s\n' "$schedule" >"$ROMPER_RUN/backup-schedule.conf"
if put "$ROMPER_RUN/backup-schedule.conf" "$override" 0644; then systemctl daemon-reload; fi
own "$override"
for service in romper-backup.service romper-restore-check.service; do
  override=$UNIT_DIR/$service.d/repository.conf
  install -d -m 0755 "${override%/*}"
  own "${override%/*}"
  if [[ -e $override || -L $override ]] && ! owned "$override"; then
    die 'a backup repository override exists but romper did not create it.'
  fi
  /opt/romper/bin/romper backup unit-paths >"$ROMPER_RUN/repository.conf"
  if put "$ROMPER_RUN/repository.conf" "$override" 0644; then systemctl daemon-reload; fi
  own "$override"
done
for timer in "${timers[@]}"; do
  systemctl stop "$timer"
done
/opt/romper/bin/romper backup schedule
log 'Run [host] sudo romper backup save-key in a private terminal to save the encryption key once.'

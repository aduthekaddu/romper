#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"

romper=/opt/romper/bin/romper
socket=/run/romper-notify/notify.sock

if [[ $ROMPER_NOTIFY_CONFIGURED != true ]]; then
  if ours_unit romper-notify.service; then systemctl disable --now romper-notify.service; fi
  log 'Notifications are not configured; kept any stored ntfy secrets.'
else
  "$romper" notify configure
  unit romper-notify.service
  systemctl enable --quiet romper-notify.service
  systemctl restart romper-notify.service
  ready=0
  for ((attempt=0; attempt<10; attempt++)); do
    if [[ $(stat -c '%F %U %G %a' "$socket" 2>/dev/null) == 'socket root romper 660' ]]; then
      ready=1
      break
    fi
    sleep 1
  done
  ((ready)) || die 'the notification relay socket did not appear as root:romper 0660.'
fi

ready=0
for ((attempt=0; attempt<30; attempt++)); do
  if runuser -u romper -- curl -fsS -o /dev/null --max-time 5 "http://127.0.0.1:$ROMPER_WEB_PORT/romper/api/wall"; then
    ready=1
    break
  fi
  systemctl is-active --quiet romper-web.service || die 'the web service stopped before the wall was ready.'
  sleep 1
done
((ready)) || die 'the wall did not answer on the web port.'

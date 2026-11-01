#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"

directory=/var/lib/romper/usage
database=$directory/usage.sqlite3
if [[ -e $directory || -L $directory ]]; then
  owned "$directory" || die 'the usage directory exists but romper did not create it.'
  [[ -d $directory && ! -L $directory ]] || die 'the usage directory must be a regular directory.'
  [[ $(stat -c '%U %G %a' "$directory") == 'root romper 2750' ]] ||
    die 'the usage directory must belong to root:romper with mode 2750.'
fi
if [[ -e $database || -L $database ]]; then
  owned "$database" || die 'the usage database exists but romper did not create it.'
  [[ -f $database && ! -L $database ]] || die 'the usage database must be a regular file.'
  [[ $(stat -c '%U %G %a' "$database") == 'root romper 640' ]] ||
    die 'the usage database must belong to root:romper with mode 0640.'
fi
install -d -o root -g romper -m 2750 "$directory"
own "$directory"
if [[ ! -e $database ]]; then
  install -o root -g romper -m 0640 /dev/null "$database"
  own "$database"
fi

unit romper-web.service romper-usage.service romper-usage.timer
systemctl start romper-usage.service
systemctl enable --quiet romper-web.service romper-usage.timer
systemctl restart romper-web.service romper-usage.timer
ready=0
for ((attempt=0; attempt<30; attempt++)); do
  if runuser -u romper -- curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:$ROMPER_WEB_PORT/romper/api/usage"; then
    ready=1
    break
  fi
  systemctl is-active --quiet romper-web.service || die 'the usage web service stopped before readiness.'
  sleep 1
done
((ready)) || die 'the usage web service did not become ready.'

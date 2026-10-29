#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=remote/lib.sh
source "$ROMPER_REMOTE/lib.sh"

for path in /var/log/romper /etc/romper/secrets/mcp-tokens /run/romper-mcp; do
  if [[ -e $path || -L $path ]]; then
    owned "$path" || die "$path exists but romper did not create it."
    [[ -d $path && ! -L $path ]] || die "$path must be a regular directory."
    [[ $(stat -c '%U' "$path") == root ]] || die "$path must belong to root."
  fi
  install -d -o root -g root -m 0700 "$path"
  own "$path"
done

audit=/var/log/romper/mcp-audit.jsonl
if [[ -e $audit || -L $audit ]]; then
  owned "$audit" || die 'the MCP audit file exists but romper did not create it.'
  [[ -f $audit && ! -L $audit ]] || die 'the MCP audit file must be a regular file.'
else
  install -o root -g root -m 0600 /dev/null "$audit"
  own "$audit"
fi
[[ $(stat -c '%U %a' "$audit") == 'root 600' ]] || die 'the MCP audit file must be private and owned by root.'

unit romper-mcp.service
systemctl enable --quiet romper-mcp.service
systemctl restart romper-mcp.service
ready=0
for ((attempt=0; attempt<30; attempt++)); do
  if [[ -S /run/romper-mcp/http.sock ]] &&
    [[ $(runuser -u romper -- curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://127.0.0.1:$ROMPER_MCP_PORT/mcp") == 401 ]]; then
    ready=1
    break
  fi
  systemctl is-active --quiet romper-mcp.service || die 'MCP service stopped before readiness.'
  sleep 1
done
((ready)) || die 'MCP service did not become ready.'
/opt/romper/bin/romper mcp publish

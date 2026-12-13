#!/usr/bin/env bash
set -euo pipefail

# Helpers for install.sh and the install.d scripts. Source it; do not run it.

PACKAGES=/var/lib/romper/packages
ACCOUNTS=/var/lib/romper/accounts
OPT=/opt/romper
ETC=/etc/romper
LINK=/usr/local/bin/romper
HOMES=/home
UNIT_DIR=/etc/systemd/system
SUDOERS=/etc/sudoers.d/romper
POLKIT=/etc/polkit-1/rules.d/49-romper.rules
# Puts the app catalog's wrappers on the romper account's PATH.
PROFILE_D=/etc/profile.d/romper-apps.sh
# romper's own AppArmor profiles are named romper-*.
APPARMOR_DIR=/etc/apparmor.d
UNITS=(romper-firewall.service romper-desktop.service romper-stream.service romper-tunnel.service
  romper-backup.service romper-backup.timer romper-restore-check.service romper-restore-check.timer
  romper-mcp.service romper-web.service romper-usage.service romper-usage.timer
  romper-notify.service romper-stream-fast.service romper-fast-proxy.socket romper-fast-proxy.service
  romper-display@.service romper-display-stream@.service romper-runs.service
  romper-run-display@.service)
TABLE='nft inet romper'
# One line per path or nftables table romper created.
OWNED=/var/lib/romper/owned
# install.sh writes this file into /opt/romper; uninstall removes the folder.
OPT_MARKER=$OPT/.installed-by-romper

log() { printf '==> %s\n' "$*"; }

die() {
  printf 'romper: %s\n' "$*" >&2
  exit 1
}

# apt_install PACKAGE... installs the packages that are missing, without
# recommends, and records each one it installed in $PACKAGES.
apt_install() {
  local package missing=()
  for package; do
    if ! dpkg-query -W -f '${db:Status-Status}' "$package" 2>/dev/null | grep -qx installed; then
      missing+=("$package")
    fi
  done
  ((${#missing[@]})) || return 0
  log "Installing ${missing[*]}"
  if [[ ! -e $ROMPER_RUN/apt-updated ]]; then
    apt-get update -qq
    : >"$ROMPER_RUN/apt-updated"
  fi
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 \
    apt-get install -y -qq --no-install-recommends "${missing[@]}" >/dev/null
  record_package "${missing[@]}"
}

# record_package NAME... adds packages romper installed to $PACKAGES.
record_package() {
  local package
  install -d -m 0755 "${PACKAGES%/*}"
  for package; do
    grep -qxF "$package" "$PACKAGES" 2>/dev/null || printf '%s\n' "$package" >>"$PACKAGES"
  done
}

# How long one download may take, retries and all. Setup is one program run
# over ssh with nothing above it to end a step that waits, so a server that
# accepts the connection and then answers nothing would stop the whole run
# here, with no log line and no failure. Every download is one release
# artifact over a link that either works now or does not.
FETCH_DEADLINE=600

# fetch URL SHA256 DEST downloads URL and moves it to DEST only if its
# sha256 matches. A download that passes $FETCH_DEADLINE is ended and fails.
fetch() {
  local url=$1 sha=$2 dest=$3 temp status=0
  temp=$(mktemp "${dest}.XXXXXX")
  # One deadline, held around curl rather than inside it, so a transfer that
  # stalls and a curl that answers no term end the same way and at the same
  # time. curl's own connect timeout is what makes a host that cannot be
  # reached fail now instead of at the deadline, and its retry window keeps
  # the retries inside it.
  timeout --kill-after=30 "$FETCH_DEADLINE" \
    curl -fsSL --connect-timeout 30 --retry 3 \
    --retry-max-time "$FETCH_DEADLINE" -o "$temp" "$url" || status=$?
  if ((status)); then
    rm -f "$temp"
    ((status != 124)) ||
      die "downloading $url took longer than ${FETCH_DEADLINE}s, so setup stopped waiting for it"
    die "could not download $url"
  fi
  if ! printf '%s  %s\n' "$sha" "$temp" | sha256sum --check --status; then
    rm -f "$temp"
    die "$url does not match its pinned sha256"
  fi
  mv "$temp" "$dest"
}

# put SOURCE DEST MODE installs a file owned by root and succeeds only when
# DEST changed, so callers can restart what reads it.
put() {
  local source=$1 dest=$2 mode=$3
  if [[ -f $dest ]] && cmp -s "$source" "$dest" &&
    [[ $(stat -c '%a %U' "$dest") == "${mode#0} root" ]]; then
    return 1
  fi
  install -D -o root -g root -m "$mode" "$source" "$dest" || die "could not install $dest"
}

# put_text DEST MODE writes stdin to DEST, with the same result as put.
put_text() {
  local temp status=0
  temp=$(mktemp)
  cat >"$temp"
  put "$temp" "$1" "$2" || status=$?
  rm -f "$temp"
  return "$status"
}

# owned THING succeeds when romper recorded creating THING: a path, or $TABLE.
owned() { grep -qxF "$1" "$OWNED" 2>/dev/null; }

# own THING records that romper created THING.
own() {
  owned "$1" && return 0
  install -d -m 0755 "${OWNED%/*}"
  printf '%s\n' "$1" >>"$OWNED"
}

# forget THING drops the record once romper has removed THING.
forget() {
  local temp
  [[ -f $OWNED ]] || return 0
  temp=$(mktemp)
  grep -vxF "$1" "$OWNED" >"$temp" || true
  cat "$temp" >"$OWNED"
  rm -f "$temp"
}

cleanup_etc() {
  local path
  owned "$ETC" || return 0
  rm -f "$ETC/romper.toml" "$ETC/romper.env" "$ETC/nftables.nft" \
    "$ETC/cloudflare.json" "$ETC/tailscale.json" \
    "$ETC/runs-serve.json" "$ETC/runs-serve.lock" \
    "$ETC/secrets/cloudflare-api-token" "$ETC/secrets/tunnel-token" \
    "$ETC/secrets/tailscale-auth-key" "$ETC/secrets/runs-webhook.key" \
    "$ETC/secrets/runs/codex.json"
  rmdir "$ETC/secrets/runs" "$ETC/secrets" "$ETC" 2>/dev/null || true
  if [[ -e $ETC || -L $ETC ]]; then
    log "Kept $ETC"
    while IFS= read -r path; do log "Kept $path"; done < <(find "$ETC" -mindepth 1 -print)
  else
    forget "$ETC"
  fi
}

table_exists() { nft list table inet romper >/dev/null 2>&1; }

# ours_unit NAME succeeds when romper recorded creating the unit file. Matching
# content proves nothing; a unit left by an interrupted setup stops the next
# run, which names it, until the owner removes it.
ours_unit() { owned "$UNIT_DIR/$1"; }

# unit_dead NAME succeeds only when systemd says NAME runs nothing: it answers
# `inactive`, for a stopped unit and for one it cannot find, or `failed`, for
# one whose process has already gone. Every other answer, and a query systemd
# does not answer at all, counts as still running, so a doubt never lets setup
# or uninstall act around a daemon that may still own its work.
unit_dead() {
  local state
  state=$(systemctl is-active "$1" 2>/dev/null) || true
  [[ $state == inactive || $state == failed ]]
}

foreign_template_dropins() {
  local manager compiled root directories directory snippets snippet prefix=${1%@*}
  local patterns=(-name "${1/@./@*.}.d")
  while [[ $prefix == *-* ]]; do
    prefix=${prefix%-*}
    patterns+=(-o -name "$prefix-.service.d")
  done
  manager=$(systemctl show -P UnitPath) || return 0
  compiled=$(systemd-analyze --system unit-paths) || return 0
  [[ -n $manager && -n $compiled ]] || return 0
  while IFS= read -r root; do
    [[ $root == /* && $root != *[[:space:]]* ]] || return 0
    [[ -e $root || -L $root ]] || continue
    [[ -d $root ]] || return 0
    directories=$(find -H "$root" -mindepth 1 -maxdepth 1 \( "${patterns[@]}" \) -print) || return 0
    [[ -n $directories ]] || continue
    while IFS= read -r directory; do
      [[ ! -L $directory && -d $directory ]] && owned "$directory" || return 0
      snippets=$(find "$directory" -mindepth 1 -maxdepth 1 -name '*.conf' -print) || return 0
      [[ -n $snippets ]] || continue
      while IFS= read -r snippet; do
        [[ ! -L $snippet && -f $snippet ]] && owned "$snippet" || return 0
      done <<<"$snippets"
    done <<<"$directories"
  done <<<"${manager// /$'\n'}"$'\n'"$compiled"$'\n'"$UNIT_DIR"
  return 1
}

# foreign_unit NAME succeeds unless systemd answers that no unit of that name
# exists, or loads it from romper's own file. A question systemd does not
# answer counts as foreign, so setup never shadows a unit it cannot see.
foreign_unit() {
  local name=$1 query load fragment
  if [[ $name == romper-display@.service || $name == romper-display-stream@.service ||
    $name == romper-run-display@.service ]]; then
    foreign_template_dropins "$name" && return 0
  fi
  query=${name/@./@romper-ownership-check.}
  load=$(systemctl show -P LoadState "$query") || return 0
  if [[ $load == not-found ]]; then
    [[ -e $UNIT_DIR/$name ]] && ! ours_unit "$name"
    return
  fi
  [[ -n $load ]] || return 0
  fragment=$(systemctl show -P FragmentPath "$query") || return 0
  ! { [[ $fragment == "$UNIT_DIR/$name" ]] && ours_unit "$name"; }
}

# unowned prints every romper-named unit, root-access file, config folder,
# shell profile, AppArmor profile or table that exists without romper's record
# of creating it.
unowned() {
  local name path
  for name in "${UNITS[@]}"; do
    if foreign_unit "$name"; then printf '%s\n' "unit $name"; fi
  done
  for path in "$SUDOERS" "$POLKIT" "$ETC" "$PROFILE_D" \
    "$UNIT_DIR/romper-backup.timer.d" "$UNIT_DIR/romper-backup.service.d" \
    "$UNIT_DIR/romper-restore-check.service.d" \
    "$UNIT_DIR/romper-backup.timer.d/schedule.conf" \
    "$UNIT_DIR/romper-backup.service.d/repository.conf" \
    "$UNIT_DIR/romper-restore-check.service.d/repository.conf" "$APPARMOR_DIR"/romper-*; do
    if [[ -e $path || -L $path ]] && ! owned "$path"; then printf '%s\n' "$path"; fi
  done
  if table_exists && ! owned "$TABLE"; then printf '%s\n' "nftables table inet romper"; fi
}

# lock_host stops setup or uninstall when another one is already running.
# romper apps commands it runs share the lock through ROMPER_LOCK_FD.
lock_host() {
  exec 9>"${LOCK:-/run/romper.lock}"
  flock -n 9 || die 'another romper setup, uninstall or apps change is running on this host.'
  export ROMPER_LOCK_FD=9
}

# unit NAME... installs units from remote/units, records them as romper's,
# and reloads systemd when one changed. It prints the names that changed.
unit() {
  local name updated=()
  for name; do
    if foreign_unit "$name"; then
      die "a unit named $name exists, but romper did not create it."
    fi
    if put "$ROMPER_REMOTE/units/$name" "$UNIT_DIR/$name" 0644; then
      updated+=("$name")
    fi
    own "$UNIT_DIR/$name"
  done
  if ((${#updated[@]})); then
    systemctl daemon-reload
    printf '%s\n' "${updated[@]}"
  fi
}

# owned_account NAME succeeds when NAME is an account romper created and fails
# when there is no such account. An account of that name that romper did not
# create stops setup, so romper never grants anything to someone else.
owned_account() {
  local name=$1
  id "$name" >/dev/null 2>&1 || return 1
  grep -qxF "$name $(id -u "$name")" "$ACCOUNTS" 2>/dev/null ||
    die "an account named $name already exists and romper did not create it. Rename or remove it, then run setup again."
}

# account NAME HOME USERADD_ARGUMENT... creates the account with HOME as its
# home folder and records its name and uid in $ACCOUNTS. It never adopts a
# home folder that already exists.
account() {
  local name=$1 home=$2
  shift 2
  owned_account "$name" && return 0
  [[ $home == /nonexistent || ! -e $home ]] ||
    die "$home already exists, but the $name account does not. romper will not reuse a home folder it did not create."
  log "Creating the $name account"
  useradd --home-dir "$home" "$@" "$name"
  install -d -m 0755 "${ACCOUNTS%/*}"
  printf '%s %s\n' "$name" "$(id -u "$name")" >>"$ACCOUNTS"
}

# private_home NAME HOME stops setup unless HOME belongs to NAME and no other
# account can write to it.
private_home() {
  local name=$1 home=$2 owner mode
  read -r owner mode < <(stat -c '%U %a' "$home")
  if [[ $owner != "$name" ]] || ((8#$mode & 8#022)); then
    die "$home must belong to $name, and only $name may write to it."
  fi
}

# unsafe_ancestor BASE LAST says why one of the directories from BASE down to
# LAST is not romper's own to read a recorded path through, and prints nothing
# when every one of them is: a real directory, owned by the account running
# setup (root) and writable by no other account.
#
# Only the last component of a path is the path's own. `rm -rf`, `install -d`
# and a glob all follow whatever stands above it, and what they reach that way
# is a tree romper never made, whatever romper recorded about the path itself.
# A link above the path points it at another tree outright. A directory another
# account may write is the same thing a moment later: that account can move the
# checked directory aside and put its own in its place between the check and
# the line that acts on it. So the chain is what says whether a recorded path
# is still romper's own, and a chain this account cannot read is refused with
# the rest.
unsafe_ancestor() {
  local current=$1 rest=${2#"$1"} owner mode
  rest=${rest#/}
  while :; do
    if [[ -L $current ]]; then
      printf '%s is a link, not a directory romper made\n' "$current"
      return 0
    fi
    if [[ -d $current ]]; then
      # read clears both names even when stat prints nothing at all.
      read -r owner mode < <(stat -c '%u %a' "$current" 2>/dev/null) || true
      if [[ -z $mode || $owner != "$EUID" ]] || ((8#$mode & 8#022)); then
        printf '%s is not a directory uid %s owns alone\n' "$current" "$EUID"
        return 0
      fi
    fi
    [[ -n $rest ]] || return 1
    if [[ $rest == */* ]]; then
      current=$current/${rest%%/*}
      rest=${rest#*/}
    else
      current=$current/$rest
      rest=
    fi
  done
}

# owned_marker succeeds when $OPT_MARKER is a regular file, not a link, owned
# by the account running setup (root): install.sh wrote it.
owned_marker() {
  [[ -f $OPT_MARKER && ! -L $OPT_MARKER ]] &&
    [[ $(stat -c '%u' "$OPT_MARKER") == "$EUID" ]]
}

# preflight stops setup before it changes anything when the host already has
# an account, home folder or command with romper's names that romper did not
# create, or a romper-run account in any group but its own.
preflight() {
  local name groups
  for name in romper romper-tunnel romper-run; do
    owned_account "$name" || true
  done
  if id romper-run >/dev/null 2>&1; then
    groups=$(id -nG romper-run)
    [[ $groups == romper-run ]] ||
      die "romper-run must be in its own group only, but its groups are $groups. Remove it from the others, then run setup again."
  fi
  if id romper >/dev/null 2>&1; then
    private_home romper "$HOMES/romper"
  elif [[ -e $HOMES/romper ]]; then
    die "$HOMES/romper already exists, but the romper account does not. romper will not reuse it."
  fi
  if [[ -e $LINK || -L $LINK ]] && [[ $(readlink "$LINK") != "$OPT/bin/romper" ]]; then
    die "$LINK exists and is not romper's link. romper will not replace it."
  fi
  if [[ -e $OPT ]] && ! owned_marker; then
    die "$OPT exists, but romper did not install it. romper will not replace it."
  fi
  local found
  found=$(unowned)
  if [[ -n $found ]]; then
    die "these exist, but romper did not create them, so setup will not replace them: ${found//$'\n'/, }"
  fi
}

# port_free PORT stops setup when a program outside romper's units listens on
# PORT on an address that loopback clients reach (127.0.0.0/8, ::1 or a
# wildcard). Romper's services and firewall use only those addresses, so a
# program on the same port of another address does not conflict.
port_free() {
  local port=$1 protocol=${2:-tcp} expected=${3:-} addr process pid
  local loopback='^(127\.[0-9.]+|0\.0\.0\.0|\*|\[::\]|\[::1\]|\[::ffff:127\.[0-9.]+\])(%.*)?$'
  local flags=-Hltnp
  [[ $protocol != udp ]] || flags=-Haunp
  local listeners
  listeners=$(ss "$flags" "sport = :$port") || die "cannot check $protocol port $port"
  [[ -n $listeners ]] || return 0
  while read -r _ _ _ addr _ process; do
    [[ $protocol != tcp || ${addr%:*} =~ $loopback ]] || continue
    if [[ -n $expected && $process != *pid=* ]]; then
      die "$protocol port $port is already in use. Pick another port in romper.toml."
    fi
    while read -r pid; do
      if [[ -n $expected ]]; then
        if ! ours_unit "$expected" ||
          ! awk -F/ -v unit="$expected" '$NF == unit { found=1 } END { exit !found }' "/proc/$pid/cgroup" 2>/dev/null; then
          die "$protocol port $port is already in use. Pick another port in romper.toml."
        fi
      else
        grep -q 'romper-[a-z]*\.service' "/proc/$pid/cgroup" 2>/dev/null ||
          die "port $port is already in use on $addr by another program (pid $pid). Pick another port in romper.toml."
      fi
    done < <(grep -o 'pid=[0-9]*' <<<"$process" | cut -d= -f2)
  done <<<"$listeners"
}

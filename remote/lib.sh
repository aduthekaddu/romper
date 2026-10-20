#!/usr/bin/env bash
# Helpers for install.sh and the install.d scripts. Source it; do not run it.

PACKAGES=/var/lib/romper/packages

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

# fetch URL SHA256 DEST downloads URL and moves it to DEST only if its
# sha256 matches.
fetch() {
  local url=$1 sha=$2 dest=$3 temp
  temp=$(mktemp "${dest}.XXXXXX")
  if ! curl -fsSL --retry 3 -o "$temp" "$url"; then
    rm -f "$temp"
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
  install -D -o root -g root -m "$mode" "$source" "$dest"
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

# unit NAME... installs units from remote/units and reloads systemd when one
# changed. It prints the names that changed.
unit() {
  local name updated=()
  for name; do
    if put "$ROMPER_REMOTE/units/$name" "/etc/systemd/system/$name" 0644; then
      updated+=("$name")
    fi
  done
  if ((${#updated[@]})); then
    systemctl daemon-reload
    printf '%s\n' "${updated[@]}"
  fi
}

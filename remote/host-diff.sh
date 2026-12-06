#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

usage() {
  cat <<'EOF'
Usage: host-diff.sh [snapshot]
       host-diff.sh deps PACKAGES
       host-diff.sh compare BEFORE AFTER [ALLOW...]

snapshot (run as root on the host) prints one line per listening socket,
unit file, running service, installed package, account, nftables table,
loaded AppArmor profile, AppArmor profile file, apt source, apt setting and
apt keyring, and the Tailscale serve config. It folds UDP sockets on ephemeral
ports into one line and leaves out transient units such as login sessions,
because both change on their own. Pipe it to a file before and after setup.

deps (run on the host) prints the packages in PACKAGES, the list romper
installed by name (/var/lib/romper/packages), and every installed package
they depend on.

compare (runs anywhere) prints each line that changed between two snapshots,
marked "ok" when romper owns it and "UNEXPECTED" otherwise, and exits 1 if
any line is unexpected. Each ALLOW file lists what romper may add: a bare
name is a package (the output of deps), and a line such as
"apparmor-profile NAME" or "keyring PATH" (the output of romper apps
expected) allows that entry. A new package passes only when it is listed.
EOF
}

unit_of_pid() {
  local line part unit=-
  [[ -r /proc/$1/cgroup ]] || {
    echo -
    return
  }
  while IFS= read -r line; do
    IFS=/ read -ra parts <<<"${line#*::}"
    for part in "${parts[@]}"; do
      [[ $part == *.service || $part == *.scope ]] && unit=$part
    done
  done </proc/"$1"/cgroup
  echo "$unit"
}

sockets() {
  local low high netid local_addr process port name pid
  read -r low high </proc/sys/net/ipv4/ip_local_port_range
  while read -r netid _ _ _ local_addr _ process; do
    port=${local_addr##*:}
    # A UDP socket on an ephemeral port is usually a client socket that moves
    # each time its program reconnects. TCP listening ports stay exact.
    if [[ $netid == udp && $port =~ ^[0-9]+$ ]] && ((port >= low && port <= high)); then
      local_addr="${local_addr%:*}:ephemeral"
    fi
    name=- pid=
    if [[ $process =~ \(\"([^\"]+)\",pid=([0-9]+) ]]; then
      name=${BASH_REMATCH[1]}
      pid=${BASH_REMATCH[2]}
    fi
    echo "socket $netid $local_addr $(unit_of_pid "${pid:-0}") $name"
  done < <(ss -Htulnp)
}

units() {
  systemctl list-unit-files --no-legend --no-pager |
    awk '$2 != "transient" {print "unit-file", $1, $2}'
  systemctl list-units --type=service --state=running --no-legend --no-pager --plain |
    awk '{print "unit-running", $1}'
}

packages() {
  local arch
  arch=$(dpkg --print-architecture)
  join -a 1 -e manual -o 1.1,1.2,2.2 \
    <(dpkg-query -W -f '${db:Status-Abbrev} ${binary:Package} ${Version}\n' |
      awk -v arch=":$arch" 'substr($1, 2) == "i" { sub(arch "$", "", $2); print $2, $3 }' | sort) \
    <(apt-mark showauto | sed "s/:$arch\$//" | awk '{print $1, "auto"}' | sort) |
    awk '{print "package", $1, $2, $3}'
}

accounts() {
  getent passwd | awk -F: '{print "account", $1, $3}'
}

nft_tables() {
  local family name
  while read -r _ family name; do
    echo "nft-table $family $name $(nft -s list table "$family" "$name" | sha256sum | cut -c1-16)"
  done < <(nft list tables)
}

# A profile name may hold spaces ("MongoDB Compass"); \040 keeps it one word.
apparmor_profiles() {
  local profiles=/sys/kernel/security/apparmor/profiles name mode
  if [[ ! -r $profiles ]]; then
    echo 'apparmor-profile absent'
    return
  fi
  while IFS= read -r name; do
    mode=${name##* (}
    name=${name% (*}
    echo "apparmor-profile ${name// /\\040} ${mode%)}"
  done <"$profiles"
}

# Profile files, loaded or not, apart from the folders of abstractions.
apparmor_files() {
  local path
  for path in /etc/apparmor.d/*; do
    if [[ -f $path ]]; then
      echo "apparmor-file $path $(sha256sum <"$path" | cut -c1-16)"
    fi
  done
}

apt_files() {
  local section path
  for section in apt-source apt-conf keyring; do
    case $section in
      apt-source) set -- /etc/apt/sources.list /etc/apt/sources.list.d/* ;;
      apt-conf) set -- /etc/apt/apt.conf.d/* ;;
      keyring) set -- /etc/apt/trusted.gpg /etc/apt/trusted.gpg.d/* /etc/apt/keyrings/* /usr/share/keyrings/* ;;
    esac
    for path; do
      if [[ -f $path ]]; then
        echo "$section $path $(sha256sum <"$path" | cut -c1-16)"
      fi
    done
  done
}

deps() {
  python3 - "$1" <<'PY'
import re
import subprocess
import sys
from pathlib import Path

roots = Path(sys.argv[1]).read_text().split()
if not roots:
    raise SystemExit(0)
arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
relation = re.compile(
    r"(?:^|[,|])\s*([a-z0-9][a-z0-9+.-]*(?::[a-z0-9-]+)?)"
    r"(?:\s*\(\s*(<<|<=|=|>=|>>)\s*([^()\s]+)\s*\))?"
)

def canonical(name):
    return name.removesuffix(":" + arch).removesuffix(":native")

metadata = subprocess.check_output([
    "dpkg-query", "-W", "-f",
    "${binary:Package}\t${db:Status-Abbrev}\t${Pre-Depends}\t${Depends}\t${Provides}\t${Multi-Arch}\n",
], text=True)
dependencies = {}
providers = {}
for row in metadata.splitlines():
    name, status, predepends, depends, provides, multi_arch = row.split("\t")
    if status[1:] != "i ":
        continue
    name = canonical(name)
    dependencies[name] = relation.findall(predepends + "," + depends)
    for alias, _, provided_version in relation.findall(provides):
        alias = canonical(alias)
        provider = (name, provided_version)
        if multi_arch == "allowed" and ":" not in alias:
            providers.setdefault(alias + ":any", set()).add(provider)
        if ":" in name and ":" not in alias:
            alias += ":" + name.rsplit(":", 1)[1]
        providers.setdefault(alias, set()).add(provider)

def version_matches(provided, operator, required):
    if not operator:
        return True
    if not provided:
        return False
    result = subprocess.run(
        ["dpkg", "--compare-versions", provided, operator, required],
        capture_output=True,
    )
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0

def installed_closure(names):
    output = subprocess.check_output([
        "apt-cache", "depends", "--recurse", "--installed", "--no-recommends",
        "--no-suggests", "--no-conflicts", "--no-breaks", "--no-replaces",
        "--no-enhances", *sorted(names),
    ], text=True)
    return {
        canonical(line) for line in output.splitlines()
        if line and not line[0].isspace() and not line.startswith("<")
        and canonical(line) in dependencies
    }

found = installed_closure(roots)
while True:
    required = {
        provider for name in found
        for dependency, operator, required_version in dependencies[name]
        for provider, provided_version in providers.get(canonical(dependency), ())
        if version_matches(provided_version, operator, required_version)
    }
    missing = required - found
    if not missing:
        break
    added = installed_closure(missing)
    if not missing <= added:
        raise SystemExit("cannot read an installed dependency provider")
    found.update(added)
for name in sorted(found):
    print(name)
PY
}

tailscale_serve() {
  if command -v tailscale >/dev/null; then
    echo "tailscale-serve $(tailscale serve status --json | jq -cS .)"
  else
    echo "tailscale-serve absent"
  fi
}

snapshot() {
  [[ $EUID -eq 0 ]] || {
    echo 'host-diff.sh snapshot needs root.' >&2
    exit 1
  }
  {
    sockets
    units
    packages
    accounts
    nft_tables
    apparmor_profiles
    apparmor_files
    apt_files
    tailscale_serve
  } | sort -u
}

# new SECTION NAME BEFORE succeeds when BEFORE has no entry of that name: an
# allow file covers what an app adds, never a change to what was there.
new() { ! grep -qF "$1 $2 " "$3"; }

# listed LINE succeeds when an ALLOW file holds LINE.
listed() {
  local file
  for file in ${allow[@]+"${allow[@]}"}; do
    grep -qxF "$1" "$file" && return 0
  done
  return 1
}

allowed() {
  local sign=$1 section=$2 name=$3 rest=$4 before=$5
  case $section in
    unit-file | unit-running) [[ $name == romper-* ]] ;;
    socket) [[ $(awk '{print $2}' <<<"$rest") == romper-* ]] ;;
    account) [[ $name == romper || $name == romper-* ]] ;;
    nft-table) [[ $(awk '{print $1}' <<<"$rest") == romper ]] ;;
    apparmor-profile) [[ $name == romper-* ]] || { new "$section" "$name" "$before" && listed "$section $name"; } ;;
    apparmor-file) [[ ${name##*/} == romper-* ]] || { new "$section" "$name" "$before" && listed "$section $name"; } ;;
    apt-source | apt-conf | keyring) new "$section" "$name" "$before" && listed "$section $name" ;;
    package)
      [[ $sign == + ]] || return 1
      grep -q "^package $name " "$before" && return 1
      listed "$name"
      ;;
    *) return 1 ;;
  esac
}

compare() {
  local before=$1 after=$2 line sign section name rest bad=0
  allow=("${@:3}")
  while IFS= read -r line; do
    sign=${line:0:1}
    read -r section name rest <<<"${line:2}"
    if allowed "$sign" "$section" "$name" "$rest" "$before"; then
      echo "ok          $sign $section $name $rest"
    else
      echo "UNEXPECTED  $sign $section $name $rest"
      bad=1
    fi
  done < <(diff <(sort "$before") <(sort "$after") | sed -n 's/^</-/p; s/^>/+/p')
  if ((bad)); then
    echo 'Changes outside romper found.' >&2
    return 1
  fi
  echo 'Every change belongs to romper.'
}

case ${1-snapshot} in
  snapshot) snapshot ;;
  deps)
    (($# == 2)) || {
      usage >&2
      exit 2
    }
    deps "$2"
    ;;
  compare)
    (($# >= 3)) || {
      usage >&2
      exit 2
    }
    compare "${@:2}"
    ;;
  -h | --help) usage ;;
  *)
    usage >&2
    exit 2
    ;;
esac

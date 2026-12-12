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
tokens=/etc/romper/secrets/runs-tokens
audit=/var/log/romper/runs-audit.jsonl
runtime=/run/romper-runs
romper=/opt/romper/bin/romper
bwrap=/usr/bin/bwrap
sandbox=/opt/romper/libexec/romper-run-bwrap
xauth_helper=/opt/romper/libexec/romper-run-xauth
hermes_catalog=/opt/romper/share/catalog/hermes.toml
hermes_runtimes=/opt/romper/apps/hermes-run
# The folder install.sh made, two levels above the runtime directory. Every
# directory from it down to a runtime tree has to be one romper made, so the
# chain is read from here (see linked_parent below).
hermes_root=${hermes_runtimes%/*/*}
romper_python=/opt/romper/tools/romper/bin/python

# A record of the path is not proof that the thing at it is still the one
# romper made: a link sends the next write or the next policy load somewhere
# else. Every check below refuses rather than touch what romper did not
# create.

# plain_file PATH succeeds when nothing is at PATH or a regular file is, and
# fails for a link, a directory or anything else setup must not replace.
plain_file() { [[ ! -L $1 && (! -e $1 || -f $1) ]]; }

# plain_dir PATH succeeds when nothing is at PATH or a directory is.
plain_dir() { [[ ! -L $1 && (! -e $1 || -d $1) ]]; }

# linked_parent BASE PATH prints the first directory from BASE down to PATH's
# own parent that is a link, and prints nothing when none of them is.
#
# Only the last component of a path is the path's own. `rm -rf`, `install -d`
# and a glob all follow a link above it, and what they reach through one is a
# tree romper never made, whatever romper recorded about the path itself. So
# the chain is what says whether a recorded path is still romper's own.
linked_parent() {
  local current=$1 rest=${2#"$1"/}
  while :; do
    [[ ! -L $current ]] || {
      printf '%s\n' "$current"
      return 0
    }
    [[ $rest == */* ]] || return 1
    current=$current/${rest%%/*}
    rest=${rest#*/}
  done
}

id -u romper-run >/dev/null 2>&1 ||
  die 'the romper-run account is missing, so coding runs have no account to run as. Run setup again to create it.'

if [[ -e $state || -L $state ]]; then
  owned "$state" || die "$state exists but romper did not create it."
  plain_dir "$state" || die "$state must be a regular directory."
fi
install -d -o root -g romper-run -m 0710 "$state"
own "$state"

# The run service's bearer tokens, empty until the operator adds one.
#
# `romper run token add` creates this directory itself on a host that has
# none, with the same owner and mode, but nothing then records that romper
# made it, and that record is what the uninstaller and the host comparator
# read. So setup makes it, under the same two checks as the state directory
# above: a path romper did not record is somebody else's, and a bearer store
# is the last thing to take over.
if [[ -e $tokens || -L $tokens ]]; then
  owned "$tokens" || die "$tokens exists but romper did not create it."
  plain_dir "$tokens" || die "$tokens must be a regular directory."
fi
install -d -o root -g root -m 0700 "$tokens"
own "$tokens"

# The MCP step created /var/log/romper, root-owned and 0700, before this one.
if [[ -e $audit || -L $audit ]]; then
  owned "$audit" || die "$audit exists but romper did not create it."
  plain_file "$audit" || die "$audit must be a regular file."
  # A second hard link shares the file the chown and chmod below would change.
  [[ $(stat -c '%h' "$audit") == 1 ]] ||
    die "$audit has a second name on this host, so romper will not set its owner or mode. Remove the other name, then run setup again."
else
  install -o root -g root -m 0600 /dev/null "$audit"
  own "$audit"
fi
# Only root reads a run's audit log, whoever owned the file before.
chown root:root "$audit"
chmod 0600 "$audit"

# systemd creates the daemon's runtime directory when the service starts, sets
# its owner and mode, and removes it with everything in it when the service
# stops. install.sh stopped an earlier run daemon, and systemd took that
# directory with it, so nothing of romper's is at this path now and whatever is
# belongs to another program: starting the unit over it would change and then
# delete what romper did not create.
if [[ -e $runtime || -L $runtime ]]; then
  die "$runtime already exists, and romper did not create it: starting the run daemon would take it over and delete it on the next stop. Check it and remove it, then run setup again."
fi

apt_install bubblewrap
# The daemon hands a worker its two directories as open file descriptors, and
# bubblewrap checks each mount against the descriptor's device and inode.
# Ubuntu backported --bind-fd into 0.9.0; without it there is no safe mount.
help=$("$bwrap" --help 2>&1) || true
[[ $help == *--bind-fd* ]] ||
  die "$bwrap does not support --bind-fd, so a run's directories cannot be mounted safely. Update bubblewrap, then run setup again."
# This copy alone carries the AppArmor profile that lets it create user
# namespaces, and only root and romper-run may run it. The profile grants that
# to the path, so the copy must sit inside romper's own tree: through a linked
# directory the grant would land on a path romper does not own.
plain_dir "${sandbox%/*}" ||
  die "${sandbox%/*} must be a regular directory of romper's own, not a link, so romper will not install the sandbox copy under it."
plain_file "$sandbox" ||
  die "$sandbox must be a regular file; romper replaces nothing else at the sandbox path."
install -D -o root -g romper-run -m 0750 "$bwrap" "$sandbox"

profile=$APPARMOR_DIR/romper-run-bwrap
profiles=/sys/kernel/security/apparmor/profiles
policy=/sys/kernel/security/apparmor/policy/profiles
name=${profile##*/}

# loaded_policy succeeds when the kernel holds a policy named $name, whatever
# file loaded it. romper apps reads this list the same way.
loaded_policy() {
  [[ -r $profiles ]] ||
    die "setup cannot read $profiles, so it cannot tell whether a profile named $name is someone else's. Check AppArmor, then run setup again."
  local loaded
  while IFS= read -r loaded; do
    [[ ${loaded% (*} != "$name" ]] || return 0
  done <"$profiles"
  return 1
}

# AppArmor keeps one policy per profile name, whatever file carries it, and the
# boot-time load hands $APPARMOR_DIR to apparmor_parser, which reads every
# regular file directly in it. So another file there that names romper's
# profile may be where the loaded policy came from, and the load below would
# replace that administrator's policy. The kernel's list of loaded profiles
# gives a name and a mode and never says which file loaded one, so this scan is
# where setup asks whose file carries the name, whether or not romper's own
# file is already in place.
for file in "$APPARMOR_DIR"/*; do
  [[ -f $file && ! -L $file && $file != "$profile" ]] || continue
  found=0
  grep -qF -- "$name" "$file" || found=$?
  if ((found > 1)); then
    die "setup cannot read $file, so it cannot tell whether that file also names the AppArmor profile $name. Check that file, then run setup again."
  fi
  if ((found == 0)); then
    die "$file names the AppArmor profile $name, which romper loads from $profile, so the policy loaded under that name may be that file's. romper will not replace it. Rename the profile in $file, then run setup again."
  fi
done
if [[ -e $profile || -L $profile ]]; then
  owned "$profile" || die "$profile exists but romper did not create it."
  plain_file "$profile" ||
    die "$profile must be a regular file, so setup loads the policy romper shipped and no other."
  # romper's own file is in place, and a policy of its name may still be
  # someone else's: a policy loaded by hand from a file outside $APPARMOR_DIR
  # keeps the name the kernel knows it by. The kernel does record the sha256 of
  # the policy bytes it was given, so setup compiles its own file as it stands,
  # before put replaces those bytes, and replaces the loaded policy only when
  # that policy is the one this file compiles to.
  if loaded_policy; then
    compiled=$(apparmor_parser -Q -S "$profile" | sha256sum) ||
      die "setup cannot compile $profile, so it cannot tell whether the policy loaded as $name came from that file. Check that file, then run setup again."
    held=$(cat "$policy/$name".*/raw_sha256 2>/dev/null) || held=
    [[ $held =~ ^[0-9a-f]{64}$ ]] ||
      die "setup cannot read the sha256 of the policy loaded as $name under $policy, so it cannot tell whose policy that is. Check AppArmor, then run setup again."
    [[ ${compiled%% *} == "$held" ]] ||
      die "the policy loaded as $name is not the one romper's file compiles to, so someone loaded it from another file and romper will not replace it. Remove that policy, then run setup again."
  fi
else
  # AppArmor keeps one policy per profile name, so with no file of romper's
  # own a loaded romper-run-bwrap came from someone else's file and the load
  # below would replace it.
  ! loaded_policy ||
    die "a profile named $name is already loaded on this host from another file, so romper will not replace it. Remove it, then run setup again."
fi
# Each check above reads the kernel last, after any compile and before put, so
# a refusal leaves $APPARMOR_DIR as it was, and only put and own run between
# that read and the load. AppArmor has no compare-and-replace, so a root
# administrator who loads a policy under romper's name in that gap is outside
# what setup can see, as with every file setup replaces.
put "$ROMPER_REMOTE/apparmor/romper-run-bwrap" "$profile" 0644 || true
own "$profile"
apparmor_parser -r -W "$profile"

# A worker's sandbox has its own network namespace, so a helper outside it
# carries what the worker sends to the internet. The helper runs as
# romper-run, so the firewall judges each of its sockets like any other
# romper-run socket. libslirp0 is the library it uses.
apt_install slirp4netns libslirp0

# A run that drives Hermes cannot use the install the desktop uses: that one
# is in the romper account's home, which no sandbox mounts, and its sign-ins
# are the desktop's. So setup builds a second copy of the pinned tree here,
# from the same script and the same commit the catalog names, owned by root
# and writable by nobody else, which a run binds read-only. Nothing of the
# desktop's install is read, changed or removed.
#
# Three things about that script are unmeasured: whether it runs with no
# answers as root outside a home it owns, whether it needs the network, and
# whether Hermes writes inside its own checkout at run time. So every failure
# here removes the tree it was building and leaves the rest of setup alone:
# `romper run agents` then reports hermes `not_ready(runtime_absent)` and the
# other agents' runs are unaffected. git reads the checkout's commit, and
# libatomic1 is what the script's own build needs.
apt_install git libatomic1

# The directories the one program setup runs as root outside its own control,
# and the git it reads the checkout with, are looked up in. Setup is reached
# through sudo, which replaces PATH with its own list, but what a vendor
# script runs as root is not left to that: this list is romper's own.
hermes_path=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# How long the commit check may read the built tree. It reads local files, so
# this is not a budget: it is what keeps a git that answers nothing from
# holding the whole run of setup at that line.
hermes_commit_deadline=60

# hermes_pins prints the pinned recipe, NUL separated: the version, the
# commit, the install script's address and digest, the checkout and the
# program relative to the home the script is given, then the script's own
# arguments. The parser `romper apps` uses is the only reader of that file.
hermes_pins() {
  "$romper_python" -I - "$hermes_catalog" <<'PYTHON'
import sys
from pathlib import Path

from romper import catalog

recipe = catalog.load_file(Path(sys.argv[1]))
source = recipe.source
if source.format != "script" or source.download is None:
    sys.exit(f"{recipe.id} is not installed by a pinned script")
inside = []
for value in (source.checkout, source.binary):
    if value is None or not value.startswith("~/"):
        sys.exit(f"{recipe.id} names no path inside the home its script writes")
    inside.append(value[2:])
sys.stdout.write(
    "\0".join(
        [
            recipe.version,
            source.commit,
            source.download.url,
            source.download.sha256,
            *inside,
            *source.args,
        ]
    )
)
PYTHON
}

# Nothing from here to the display unit ends setup. Every way this step can
# fail costs the Hermes runtime and nothing else: $hermes_reason says which
# one, the log says so once, and `romper run agents` reads hermes
# not_ready(runtime_absent) until a later setup gets it right.
hermes_reason=
hermes_home=
pins=()
mapfile -d '' -t pins < <(hermes_pins)
if ((${#pins[@]} >= 6)); then
  hermes_home=$hermes_runtimes/${pins[0]}
  hermes_commit=${pins[1]}
  hermes_url=${pins[2]}
  hermes_sha=${pins[3]}
  hermes_checkout=$hermes_home/${pins[4]}
  hermes_binary=$hermes_home/${pins[5]}
  hermes_args=("${pins[@]:6}")
else
  hermes_reason="setup could not read the pinned Hermes recipe at $hermes_catalog"
fi
# Every removal below names this one path, so it has to be a path under the
# runtime directory and never that directory itself.
if [[ -z $hermes_reason && $hermes_home != "$hermes_runtimes"/?* ]]; then
  hermes_reason="the Hermes recipe at $hermes_catalog names no version, so setup has no path to build a runtime at"
fi
# A link above that path is read before anything below reads the path itself:
# the removal that starts a build, the install that follows it and the commit
# check all go through one.
if [[ -z $hermes_reason ]]; then
  hermes_linked=$(linked_parent "$hermes_root" "$hermes_home") || true
  if [[ -n $hermes_linked ]]; then
    hermes_reason="$hermes_linked is a link, not a directory romper made, so setup read nothing under it and removed nothing there"
  fi
fi

# hermes_built succeeds when the tree holds the checkout the catalog pins and
# the program a run would launch. The commit is read the way romper apps
# reads it, after the tree is root's own, so what the check reads is what
# nobody else could have changed.
#
# git reads one repository here and names it itself: the checkout's own
# `.git`. With an empty environment no GIT_DIR can send it to another
# repository, and with the repository named it cannot walk up to the first one
# above the checkout, so a plain directory where the checkout should be reads
# as what it is rather than as its parent's commit.
#
# A git that answers nothing is ended by the deadline, and the check then
# fails the way an unreadable commit fails: setup keeps none of the tree and
# says Hermes is unavailable.
hermes_built() {
  [[ -d $hermes_checkout && ! -L $hermes_checkout ]] || return 1
  [[ -f $hermes_binary && ! -L $hermes_binary ]] || return 1
  local head
  head=$(env -i PATH="$hermes_path" \
    timeout --kill-after=10 "$hermes_commit_deadline" \
    git -C "$hermes_checkout" --git-dir=.git \
    rev-parse --verify --quiet 'HEAD^{commit}') || return 1
  [[ $head == "$hermes_commit" ]]
}

# hermes_hold makes the whole tree root's own, readable and runnable by
# everyone else and writable by nobody else.
hermes_hold() {
  chown -R root:root "$hermes_home" && chmod -R u=rwX,go=rX "$hermes_home"
}

# hermes_build runs the pinned script as root with the tree as its home. The
# empty environment keeps romper's own out of a vendor script, the empty
# stdin is every answer it can read, and timeout ends one that waits for an
# answer anyway, so setup cannot hang here.
hermes_build() {
  local work script status=0
  work=$(mktemp -d) || return 1
  script=$work/install.sh
  (fetch "$hermes_url" "$hermes_sha" "$script") || status=1
  if ((!status)); then
    chmod 0644 "$script"
    rm -rf "$hermes_home"
    install -d -o root -g root -m 0755 "$hermes_home"
    (
      cd "$hermes_home" &&
        env -i HOME="$hermes_home" USER=root LOGNAME=root PATH="$hermes_path" \
          LANG=C.UTF-8 TERM=dumb \
          timeout --kill-after=60 1h bash "$script" "${hermes_args[@]}" \
          </dev/null
    ) || status=1
  fi
  rm -rf "$work"
  return "$status"
}

# Anything at that path romper did not record is somebody else's: setup
# builds nothing there and removes nothing of theirs.
if [[ -z $hermes_reason ]] && [[ -e $hermes_home || -L $hermes_home ]] &&
  ! owned "$hermes_home"; then
  hermes_reason="$hermes_home exists but romper did not create it, so setup left it as it is"
fi
if [[ -z $hermes_reason ]]; then
  # A path romper did record is romper's own to rebuild. A recorded path that
  # is not a plain directory is rebuilt rather than read, because a link there
  # could stand in for the checkout the commit check reads.
  if { plain_dir "$hermes_home" && hermes_built; } || hermes_build; then
    hermes_hold && hermes_built ||
      hermes_reason="setup could not make the pinned Hermes runtime at $hermes_home root's own"
  else
    hermes_reason="setup could not build the pinned Hermes runtime at $hermes_home"
  fi
  if [[ -z $hermes_reason ]]; then
    own "$hermes_home"
  else
    rm -rf "$hermes_home"
    forget "$hermes_home"
  fi
fi
if [[ -n $hermes_reason ]]; then
  log "Hermes runs are unavailable: $hermes_reason. Runs of every other agent are unaffected."
fi

# A run that asks for a screen gets this unit: one Xvfb as the run account,
# with a cookie of its own and nothing of the desktop. The run daemon starts
# an instance of it per GUI run and stops the instance it reserved; setup only
# installs it, so a host with [runs.gui] off never starts one.
put "$ROMPER_REMOTE/desktop/romper-run-xauth" "$xauth_helper" 0755 || true
unit romper-run-display@.service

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
# The exact socket Tailscale Serve will target, asked for as root: a request
# with no bearer must answer 401, which is the gate outside the app refusing
# it before any route runs. Nothing listens on a port, so this is the only
# readiness a remote client's door has.
ready=0
for ((attempt = 0; attempt < 30; attempt++)); do
  if [[ -S $runtime/http.sock ]] &&
    [[ $(curl -s -o /dev/null -w '%{http_code}' --max-time 2 --unix-socket "$runtime/http.sock" http://localhost/v1/runs) == 401 ]]; then
    ready=1
    break
  fi
  systemctl is-active --quiet romper-runs.service ||
    die 'the run daemon stopped before the run service answered on its socket.'
  sleep 1
done
((ready)) || die 'the run service did not answer 401 on its socket, so romper published no Tailscale entry for it.'
# Only now, with that socket proven, does the entry a tailnet client reaches
# go up. It is romper's own entry and it leaves every other one in place.
"$romper" run serve enable

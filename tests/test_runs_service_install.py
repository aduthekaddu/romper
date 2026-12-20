import configparser
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_install_lib import STAT
from test_install_lib import run as run_lib

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "remote/lib.sh"
INSTALLER = ROOT / "remote/install.d/96-runs.sh"
UNIT = ROOT / "remote/units/romper-runs.service"
INSTALL = ROOT / "remote/install.sh"
UNINSTALL = ROOT / "remote/uninstall.sh"
VERSIONS = ROOT / "remote/versions.env"


def shipped_helper(name: str) -> str:
    """One helper's own text out of the real lib.sh.

    The stand-ins below put a lib.sh of their own in front of the step, so a
    helper the step calls is a stand-in unless a test asks for the shipped one
    by name. A check that decides whether setup touches a path has to be the
    shipped one, or the test proves nothing about the host.
    """
    text = LIB.read_text()
    start = text.index(f"\n{name}() {{\n")
    end = text.index("\n}\n", start)
    return text[start : end + 3]


# Stand-ins for the lib.sh helpers 96-runs.sh calls. The ownership ledger, the
# modes and the paths are real, so each test reads back what the step wrote.
# Only the calls a test user cannot make are recorded instead: install's owner
# and group, the unit, the service and the daemon's own readiness answer.
STUBS = r"""
OWNED=$T/owned
APPARMOR_DIR=$T/apparmor.d
die() { printf 'romper: %s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*" >> "$T/log"; }
owned() { grep -qxF "$1" "$OWNED" 2>/dev/null; }
own() {
  printf 'own %s\n' "$1" >> "$T/calls"
  owned "$1" || printf '%s\n' "$1" >> "$OWNED"
}
unit() { printf 'unit %s\n' "$*" >> "$T/calls"; }
apt_install() { printf 'apt_install %s\n' "$*" >> "$T/calls"; }
forget() {
  printf 'forget %s\n' "$1" >> "$T/calls"
  [[ ! -f $OWNED ]] || { grep -vxF "$1" "$OWNED" > "$T/kept" || true; }
  [[ ! -f $T/kept ]] || mv "$T/kept" "$OWNED"
}
# The pinned install script, delivered only when a test put one at
# $T/hermes-script. With none, the download fails the way it does on a host
# that cannot reach the vendor, and the step is expected to leave no runtime.
fetch() {
  printf 'fetch %s %s\n' "$1" "$2" >> "$T/calls"
  [[ -f $T/hermes-script ]] || die "could not download $1"
  command install -m 0755 "$T/hermes-script" "$3"
}
put() {
  printf 'put %s %s %s\n' "${1##*/}" "$2" "$3" >> "$T/calls"
  command install -D -m "$3" "$1" "$2"
}
# apparmor_parser -Q -S compiles a profile file and writes the policy bytes it
# would load to stdout. The stand-in writes a transform of the file it was
# given, so a test says whether the policy the kernel holds is the one that
# file compiles to by writing that transform's sha256 under the policy
# directory, or another hash for a policy from somewhere else. A hash in
# $T/loads-meanwhile is a policy someone loads while the compile runs.
apparmor_parser() {
  printf 'apparmor_parser %s\n' "$*" >> "$T/calls"
  [[ " $* " != *" -S "* ]] || { printf 'compiled '; cat "${@: -1}"; }
  [[ " $* " != *" -S "* || ! -e $T/loads-meanwhile ]] ||
    cp "$T/loads-meanwhile" "$T/policy/romper-run-bwrap.3/raw_sha256"
}
# install -o and -g need root. The test records what the step asked for and
# lets the real install create the path with the real mode.
install() {
  local owner= group= args=()
  while (($#)); do
    case $1 in
      -o) owner=$2; shift 2 ;;
      -g) group=$2; shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  printf 'install %s:%s %s\n' "$owner" "$group" "${args[*]}" >> "$T/calls"
  command install "${args[@]}"
}
# chown needs root as well, so the test records the owner the step asked for.
chown() { printf 'chown %s\n' "$*" >> "$T/calls"; }
id() {
  [[ $1 == -u && $2 == romper-run && ! -e $T/no-run-account ]] || return 1
  echo 1502
}
systemctl() {
  printf 'systemctl %s\n' "$*" >> "$T/calls"
  # What systemd and the daemon do together on a start: the runtime directory
  # appears, and the daemon binds its socket inside it.
  if [[ $1 == restart && ! -e $T/no-socket ]]; then
    mkdir -p "$T/runtime/romper-runs"
    : > "$T/runtime-by-stub"
    python3 -c 'import socket, sys
sock = socket.socket(socket.AF_UNIX)
sock.bind(sys.argv[1])' "$T/runtime/romper-runs/http.sock"
  fi
  [[ $1 != is-active ]] || [[ -e $T/active ]]
}
# The readiness probe's own answer, as curl prints it.
curl() {
  printf 'curl %s\n' "$*" >> "$T/calls"
  cat "$T/http-code"
}
sleep() { printf 'sleep\n' >> "$T/calls"; }
"""

# The stand-in for systemctl in install.sh's and uninstall.sh's own stop hooks.
# It answers LoadState from $LOAD and is-active from the $T/active marker, in
# systemd's own words and with its own exit codes, and a stop ends the daemon
# unless $STAYS_ACTIVE says it will not go. With $QUERY_FAILS the is-active
# query itself fails the way it does when systemd cannot be reached: nothing on
# stdout and exit 1, whatever the daemon is doing.
SYSTEMCTL_STUB = r"""
systemctl() {
  printf 'systemctl %s\n' "$*" >> "$T/calls"
  if [[ ${3:-} == LoadState ]]; then printf '%s\n' "$LOAD"; return 0; fi
  if [[ $1 == is-active ]]; then
    ((!QUERY_FAILS)) || return 1
    if [[ -e $T/active ]]; then printf 'active\n'; return 0; fi
    printf 'inactive\n'
    return 3
  fi
  if [[ $1 == stop ]]; then
    ((STAYS_ACTIVE)) || rm -f "$T/active"
    ((!STOP_FAILS)) || return 1
  fi
  return 0
}
"""


def compiled_sha(profile: Path) -> str:
    """The sha256 of the bytes the stand-in parser compiles PROFILE into."""
    return hashlib.sha256(b"compiled " + profile.read_bytes()).hexdigest()


def run_installer(
    tmp_path: Path,
    *,
    active: bool = True,
    listing: bool = True,
    bind_fd: bool = True,
    ship_profile: bool = True,
    loaded_profile: bool = False,
    loaded_hash: str | None = None,
    profiles_readable: bool = True,
    http_code: str = "401",
    socket: bool = True,
    commit_deadline: int = 60,
    deadline: float | None = None,
    git_dir: Path | None = None,
) -> subprocess.CompletedProcess:
    """Run the step against stand-ins for the helpers a test user cannot call.

    `commit_deadline` is the step's own bound on the commit check, in seconds,
    so a test can give a git that never answers a bound it can wait for.
    `git_dir` goes in front of the trusted lookup path the step builds, which
    is the only way to stand in for the one program it looks up by name rather
    than naming by path. `deadline` bounds the run itself, for a test whose
    subject is one of the step's bounds: without one a step that lost its
    bound would hang the test instead of failing it.
    """
    remote = tmp_path / "remote"
    remote.mkdir(exist_ok=True)
    (remote / "lib.sh").write_text(STUBS + STAT + shipped_helper("unsafe_ancestor"))
    if ship_profile:
        # The profile romper ships, not a stand-in, so these tests read back
        # the bytes a host would load.
        shipped = ROOT / "remote/apparmor/romper-run-bwrap"
        assert shipped.is_file(), f"{shipped} does not exist"
        (remote / "apparmor").mkdir(exist_ok=True)
        (remote / "apparmor" / "romper-run-bwrap").write_bytes(shipped.read_bytes())
    bwrap = tmp_path / "bwrap"
    option = "--bind-fd FD DEST" if bind_fd else "--bind SRC DEST"
    bwrap.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "bwrap %s\\n" "$*" >> "{tmp_path}/calls"\n'
        f'printf "    %-28s Bind a directory\\n" "{option}"\n'
    )
    bwrap.chmod(0o755)
    romper = tmp_path / "romper"
    romper.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "romper %s\\n" "$*" >> "{tmp_path}/calls"\n'
        f"[[ -e {tmp_path}/listing ]]\n"
    )
    romper.chmod(0o755)
    if active:
        (tmp_path / "active").touch()
    if listing:
        (tmp_path / "listing").touch()
    (tmp_path / "http-code").write_text(http_code)
    if not socket:
        (tmp_path / "no-socket").touch()
    # systemd removes the runtime directory when the service stops, and
    # install.sh stops an earlier daemon before this step runs, so a directory
    # an earlier run of this harness left behind is gone by the next one. A
    # directory a test planted itself carries no marker and stays.
    if (tmp_path / "runtime-by-stub").exists():
        shutil.rmtree(tmp_path / "runtime", ignore_errors=True)
        (tmp_path / "runtime-by-stub").unlink()
    # The MCP step creates /var/log/romper and /etc/romper/secrets before
    # this one runs.
    (tmp_path / "varlog").mkdir(exist_ok=True)
    (tmp_path / "etc" / "secrets").mkdir(parents=True, exist_ok=True)
    # The kernel's list of loaded AppArmor profiles, in its own format: the
    # name, then the mode in brackets.
    profiles = tmp_path / "profiles"
    names = ["/usr/bin/man (enforce)", "romper-codex-bwrap (enforce)"]
    if loaded_profile:
        names.append("romper-run-bwrap (enforce)")
    profiles.write_text("".join(f"{name}\n" for name in names))
    profiles.chmod(0o644 if profiles_readable else 0o000)
    # The kernel's own directory per loaded profile, named after the profile
    # and the load's number, holding the sha256 of the policy bytes it was
    # given. With no hash of its own, the kernel holds what romper's recorded
    # file compiles to; loaded_hash="" leaves that sha256 out altogether.
    policy = tmp_path / "policy"
    if loaded_profile:
        held = policy / "romper-run-bwrap.3"
        held.mkdir(parents=True, exist_ok=True)
        recorded = tmp_path / "apparmor.d" / "romper-run-bwrap"
        if loaded_hash is None and recorded.is_file():
            loaded_hash = compiled_sha(recorded)
        if loaded_hash:
            (held / "raw_sha256").write_text(f"{loaded_hash}\n")
        else:
            (held / "raw_sha256").unlink(missing_ok=True)
    # The pinned Hermes recipe the runtime step reads. A test that builds the
    # runtime writes its own recipe and install script under $T, as
    # tests/test_runs_hermes_runtime_install.py does; every other test reads
    # the recipe romper ships and leaves the download failing, which is the
    # step's own no-runtime path.
    hermes_catalog = tmp_path / "catalog" / "hermes.toml"
    if not hermes_catalog.is_file():
        hermes_catalog = ROOT / "catalog" / "hermes.toml"
    # No flag or environment variable moves a host path, so the test rewrites
    # the paths the step names and leaves the rest of it alone.
    assert INSTALLER.is_file(), f"{INSTALLER} does not exist"
    program = (
        INSTALLER.read_text()
        .replace("state=/var/lib/romper/runs", f"state={tmp_path}/lib/runs")
        .replace(
            "audit=/var/log/romper/runs-audit.jsonl",
            f"audit={tmp_path}/varlog/runs-audit.jsonl",
        )
        .replace(
            "tokens=/etc/romper/secrets/runs-tokens",
            f"tokens={tmp_path}/etc/secrets/runs-tokens",
        )
        .replace("romper=/opt/romper/bin/romper", f"romper={romper}")
        .replace("bwrap=/usr/bin/bwrap", f"bwrap={bwrap}")
        .replace(
            "sandbox=/opt/romper/libexec/romper-run-bwrap",
            f"sandbox={tmp_path}/libexec/romper-run-bwrap",
        )
        .replace(
            "xauth_helper=/opt/romper/libexec/romper-run-xauth",
            f"xauth_helper={tmp_path}/libexec/romper-run-xauth",
        )
        .replace("runtime=/run/romper-runs", f"runtime={tmp_path}/runtime/romper-runs")
        .replace(
            "hermes_catalog=/opt/romper/share/catalog/hermes.toml",
            f"hermes_catalog={hermes_catalog}",
        )
        .replace(
            "hermes_runtimes=/opt/romper/apps/hermes-run",
            f"hermes_runtimes={tmp_path}/apps/hermes-run",
        )
        .replace(
            "romper_python=/opt/romper/tools/romper/bin/python",
            f"romper_python={sys.executable}",
        )
        # The one program the step looks up rather than naming by path is the
        # git its commit check reads the checkout with.
        .replace(
            "hermes_path=/usr",
            f"hermes_path={git_dir}:/usr" if git_dir else "hermes_path=/usr",
        )
        .replace(
            "hermes_commit_deadline=60", f"hermes_commit_deadline={commit_deadline}"
        )
        .replace(
            "profiles=/sys/kernel/security/apparmor/profiles",
            f"profiles={profiles}",
        )
        .replace(
            "policy=/sys/kernel/security/apparmor/policy/profiles",
            f"policy={policy}",
        )
    )
    # A path the rewrite missed would reach for the real host.
    code = "\n".join(
        line for line in program.splitlines() if not line.lstrip().startswith("#")
    )
    for outside in (
        "/etc/romper",
        "/opt/romper",
        "/usr/bin/bwrap",
        "/var/lib/romper",
        "/var/log",
        "/run/romper-runs",
        "/sys/kernel",
    ):
        assert outside not in code, f"the step still names {outside}"
    return subprocess.run(
        ["bash", "-c", program],
        env=os.environ
        | {
            "T": str(tmp_path),
            "ROMPER_REMOTE": str(remote),
            # The step makes a temporary directory of its own for the install
            # script it downloads. Keep it inside the test's root.
            "TMPDIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=deadline,
    )


def calls(tmp_path: Path) -> list[str]:
    path = tmp_path / "calls"
    return path.read_text().splitlines() if path.exists() else []


def test_runs_install_creates_traverse_only_owned_state_and_waits_for_ready(tmp_path):
    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    state = tmp_path / "lib" / "runs"
    audit = tmp_path / "varlog" / "runs-audit.jsonl"
    assert state.is_dir() and not state.is_symlink()
    assert oct(state.stat().st_mode & 0o777) == "0o710"
    assert audit.is_file() and oct(audit.stat().st_mode & 0o777) == "0o600"
    ledger = (tmp_path / "owned").read_text().splitlines()
    assert str(state) in ledger
    assert str(audit) in ledger
    recorded = calls(tmp_path)
    assert f"install root:romper-run -d -m 0710 {state}" in recorded
    assert f"install root:root -m 0600 /dev/null {audit}" in recorded
    # The service starts, then the step waits for it to be active, and only
    # then asks the daemon itself for the run list.
    ordered = [
        line
        for line in recorded
        if line.startswith(("unit ", "systemctl ", "romper ", "curl "))
    ]
    assert ordered == [
        # The display a GUI run uses is installed and never started here: an
        # instance of it belongs to one run, and the daemon starts that.
        "unit romper-run-display@.service",
        "unit romper-runs.service",
        "systemctl enable --quiet romper-runs.service",
        "systemctl restart romper-runs.service",
        "systemctl is-active --quiet romper-runs.service",
        "romper run list --json",
        probe(tmp_path),
        "romper run serve enable",
    ]


def test_runs_install_creates_and_records_the_run_token_store(tmp_path):
    """Setup leaves the run token directory there, empty, and recorded.

    `romper run token add` makes the directory itself on a host that has
    none, with the same owner and mode, but no ownership record then covers
    it, and the uninstaller and the host comparator both read that record to
    tell what romper made.
    """
    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    tokens = tmp_path / "etc" / "secrets" / "runs-tokens"
    assert tokens.is_dir() and not tokens.is_symlink()
    assert oct(tokens.stat().st_mode & 0o777) == "0o700"
    assert sorted(path.name for path in tokens.iterdir()) == []
    assert str(tokens) in (tmp_path / "owned").read_text().splitlines()
    assert f"install root:root -d -m 0700 {tokens}" in calls(tmp_path)


def test_runs_install_refuses_a_token_store_romper_did_not_create(tmp_path):
    """A directory at that path with no record of romper's is somebody
    else's, and setup refuses rather than take a bearer store over."""
    tokens = tmp_path / "etc" / "secrets" / "runs-tokens"
    tokens.mkdir(parents=True)
    tokens.chmod(0o700)

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert "romper did not create it" in result.stderr
    assert str(tokens) not in (tmp_path / "owned").read_text().splitlines()


def probe(tmp_path: Path) -> str:
    """The readiness probe the step makes, as the curl stand-in records it."""
    socket_path = tmp_path / "runtime" / "romper-runs" / "http.sock"
    return (
        "curl -s -o /dev/null -w %{http_code} --max-time 2 "
        f"--unix-socket {socket_path} http://localhost/v1/runs"
    )


def test_installer_probes_the_unix_socket_for_401_before_it_publishes(tmp_path):
    """Serve is published only after the exact socket it targets has answered.

    The probe is the socket's own, not a loopback request: nothing listens on
    a port, and what Serve will reach is the socket. A 401 is the whole of a
    healthy answer, because the gate refuses an unauthenticated request before
    any route runs.
    """
    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert recorded.index(probe(tmp_path)) < recorded.index("romper run serve enable")
    assert recorded.count("romper run serve enable") == 1


@pytest.mark.parametrize(
    ("kind", "arguments"),
    [
        ("another status", {"http_code": "200"}),
        ("no answer at all", {"http_code": "000"}),
        ("no socket", {"socket": False}),
    ],
)
def test_installer_publishes_nothing_when_the_socket_does_not_answer(
    tmp_path, kind, arguments
):
    result = run_installer(tmp_path, **arguments)

    assert result.returncode == 1, kind
    assert "run service" in result.stderr, result.stderr
    assert not any("serve enable" in line for line in calls(tmp_path)), kind


def test_uninstall_removes_the_recorded_runs_serve_entry():
    """Uninstall takes romper's own Serve entry down, beside the MCP one."""
    text = UNINSTALL.read_text()

    assert "if [[ -f $ETC/runs-serve.json ]]; then" in text
    branch = text.split("if [[ -f $ETC/runs-serve.json ]]; then", 1)[1].split(
        "\nfi\n", 1
    )[0]
    assert "[[ -x /opt/romper/bin/romper ]] ||" in branch
    assert "/opt/romper/bin/romper run serve disable" in branch


def test_runs_install_is_safe_to_run_again(tmp_path):
    first = run_installer(tmp_path)
    assert first.returncode == 0, first.stderr
    audit = tmp_path / "varlog" / "runs-audit.jsonl"
    audit.write_text('{"event": "earlier run"}\n')

    second = run_installer(tmp_path)

    assert second.returncode == 0, second.stderr
    assert audit.read_text() == '{"event": "earlier run"}\n'
    assert oct(audit.stat().st_mode & 0o777) == "0o600"
    assert (tmp_path / "owned").read_text().count(str(audit)) == 1


@pytest.mark.parametrize("kind", ["unowned", "unowned-link", "link", "file"])
def test_runs_install_refuses_unowned_or_linked_state(tmp_path, kind):
    state = tmp_path / "lib" / "runs"
    state.parent.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if kind == "file":
        state.write_text("not a directory\n")
    elif kind.endswith("link"):
        state.symlink_to(elsewhere, target_is_directory=True)
    else:
        state.mkdir()
    if kind in ("link", "file"):
        (tmp_path / "owned").write_text(f"{state}\n")

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(state) in result.stderr
    assert not (tmp_path / "varlog" / "runs-audit.jsonl").exists()
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("kind", ["unowned", "unowned-link", "link", "directory"])
def test_runs_install_refuses_an_unowned_or_linked_audit_log(tmp_path, kind):
    audit = tmp_path / "varlog" / "runs-audit.jsonl"
    audit.parent.mkdir()
    elsewhere = tmp_path / "elsewhere.jsonl"
    elsewhere.write_text("someone else's log\n")
    elsewhere.chmod(0o644)
    if kind == "directory":
        audit.mkdir()
    elif kind.endswith("link"):
        audit.symlink_to(elsewhere)
    else:
        audit.write_text("earlier log\n")
    if kind in ("link", "directory"):
        (tmp_path / "owned").write_text(f"{audit}\n")

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(audit) in result.stderr
    assert elsewhere.read_text() == "someone else's log\n"
    assert oct(elsewhere.stat().st_mode & 0o777) == "0o644"
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))


def test_runs_install_resets_its_own_audit_log_to_root_only(tmp_path):
    first = run_installer(tmp_path)
    assert first.returncode == 0, first.stderr
    audit = tmp_path / "varlog" / "runs-audit.jsonl"
    audit.write_text('{"event": "earlier run"}\n')
    # Whoever owned the file and whatever mode it carried, only root reads a
    # run's audit log after setup.
    audit.chmod(0o666)

    second = run_installer(tmp_path)

    assert second.returncode == 0, second.stderr
    assert audit.read_text() == '{"event": "earlier run"}\n'
    assert oct(audit.stat().st_mode & 0o777) == "0o600"
    assert f"chown root:root {audit}" in calls(tmp_path)


def test_runs_install_refuses_a_second_name_for_its_audit_log(tmp_path):
    audit = tmp_path / "varlog" / "runs-audit.jsonl"
    audit.parent.mkdir()
    elsewhere = tmp_path / "elsewhere.jsonl"
    elsewhere.write_text("someone else's log\n")
    elsewhere.chmod(0o644)
    # The record names a path, so a second name for another file passes it.
    # The owner and the mode belong to the inode, not to the name.
    os.link(elsewhere, audit)
    (tmp_path / "owned").write_text(f"{audit}\n")

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(audit) in result.stderr
    assert elsewhere.read_text() == "someone else's log\n"
    assert oct(elsewhere.stat().st_mode & 0o777) == "0o644"
    assert not any(line.startswith("chown ") for line in calls(tmp_path))
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))


def test_runs_install_refuses_a_runtime_directory_holding_other_state(tmp_path):
    runtime = tmp_path / "runtime" / "romper-runs"
    runtime.mkdir(parents=True)
    # Stopping the service deletes its runtime directory, so setup must not
    # hand systemd a directory that holds another program's state.
    (runtime / "other.sock").write_text("someone else's socket\n")

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(runtime) in result.stderr
    assert (runtime / "other.sock").read_text() == "someone else's socket\n"
    assert not (tmp_path / "libexec").exists()
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))


def test_runs_install_refuses_a_linked_runtime_directory(tmp_path):
    runtime = tmp_path / "runtime" / "romper-runs"
    runtime.parent.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "state").write_text("someone else's state\n")
    runtime.symlink_to(elsewhere, target_is_directory=True)

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(runtime) in result.stderr
    assert (elsewhere / "state").read_text() == "someone else's state\n"
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))


def test_runs_install_refuses_an_empty_runtime_directory_it_did_not_create(tmp_path):
    """install.sh stopped an earlier run daemon and systemd took its runtime
    directory with it, so an empty directory at that path is another program's.
    Starting the unit over it would set its owner and mode and delete it on the
    next stop, which romper does to nothing it did not create."""
    runtime = tmp_path / "runtime" / "romper-runs"
    runtime.mkdir(parents=True)

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(runtime) in result.stderr
    assert runtime.is_dir()
    assert not (tmp_path / "libexec").exists()
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))


@pytest.mark.parametrize("stage", ["active", "listing"])
def test_runs_install_fails_when_daemon_never_ready(tmp_path, stage):
    result = run_installer(tmp_path, **{stage: False})

    assert result.returncode == 1
    assert "run daemon" in result.stderr
    assert "systemctl restart romper-runs.service" in calls(tmp_path)
    if stage == "listing":
        assert "romper run list --json" in calls(tmp_path)


def test_runs_install_stops_when_the_romper_run_account_is_missing(tmp_path):
    (tmp_path / "no-run-account").touch()

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert "romper-run" in result.stderr
    assert not (tmp_path / "lib").exists()
    assert calls(tmp_path) == []


def run_wheel_install(
    tmp_path: Path,
    *,
    ours: bool = True,
    load: str = "loaded",
    active: bool = True,
    stop_fails: bool = False,
    stays_active: bool = False,
    query_fails: bool = False,
) -> subprocess.CompletedProcess:
    """Run install.sh's wheel step, from the uv check to the romper link.

    `load` is systemd's `LoadState` and `active` whether the daemon is still
    running: a unit file removed under a live daemon reads `not-found` while
    the daemon still owns the runs. A stop ends the daemon unless
    `stays_active`, so `stop_fails` with no `stays_active` is the error an
    unloaded unit can report after its process has already gone.
    `query_fails` is systemd answering nothing about the state at all.
    """
    uv_version = next(
        line.split("=", 1)[1]
        for line in VERSIONS.read_text().splitlines()
        if line.startswith("UV_VERSION=")
    )
    opt = tmp_path / "opt"
    (opt / "bin").mkdir(parents=True)
    uv = opt / "bin" / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        f'[[ $1 != --version ]] || {{ echo "uv {uv_version}"; exit 0; }}\n'
        f'printf "uv %s\\n" "$*" >> "{tmp_path}/calls"\n'
    )
    uv.chmod(0o755)
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "romper-2.0.0-py3-none-any.whl").write_text("wheel\n")
    source = INSTALL.read_text()
    start = source.index("if [[ $(/opt/romper/bin/uv --version")
    fragment = source[start : source.index("ln -sfn ")].replace("/opt/romper", str(opt))
    if active:
        (tmp_path / "active").touch()
    # The real lib.sh, for the helpers the hook calls, with the stubs below it.
    program = (
        f"set -euo pipefail\nsource {ROOT / 'remote/lib.sh'}\n"
        f"T={tmp_path}\nstage={stage}\nUV_VERSION={uv_version}\nLOAD={load}\n"
        f"STOP_FAILS={int(stop_fails)}\nSTAYS_ACTIVE={int(stays_active)}\n"
        f"QUERY_FAILS={int(query_fails)}\n"
        'log() { printf "%s\\n" "$*" >> "$T/log"; }\n'
        'die() { printf "romper: %s\\n" "$*" >&2; exit 1; }\n'
        f"ours_unit() {{ [[ $1 == romper-runs.service && {int(ours)} == 1 ]]; }}\n"
        + SYSTEMCTL_STUB
        + fragment
    )
    return subprocess.run(
        ["bash", "-c", program], capture_output=True, text=True, check=False
    )


def test_install_stops_owned_runs_service_before_replacing_the_wheel(tmp_path):
    result = run_wheel_install(tmp_path)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert recorded[:2] == [
        "systemctl show -P LoadState romper-runs.service",
        "systemctl stop romper-runs.service",
    ]
    assert any(line.startswith("uv tool install") for line in recorded)
    assert "interrupted" in (tmp_path / "log").read_text()


@pytest.mark.parametrize(
    ("ours", "load", "active"),
    [(False, "loaded", True), (True, "not-found", False)],
    ids=["foreign", "gone"],
)
def test_install_replaces_the_wheel_when_no_run_daemon_is_romper_s(
    tmp_path, ours, load, active
):
    result = run_wheel_install(tmp_path, ours=ours, load=load, active=active)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert "systemctl stop romper-runs.service" not in recorded
    assert any(line.startswith("uv tool install") for line in recorded)


def test_install_stops_a_live_run_daemon_whose_unit_file_is_gone(tmp_path):
    # A unit file removed under a running daemon reads not-found, and the
    # daemon still owns the runs: the wheel must not be replaced under it.
    result = run_wheel_install(tmp_path, load="not-found")

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert "systemctl stop romper-runs.service" in recorded
    assert recorded.index("systemctl stop romper-runs.service") < next(
        index for index, line in enumerate(recorded) if line.startswith("uv tool")
    )
    assert "interrupted" in (tmp_path / "log").read_text()


def test_install_replaces_the_wheel_when_a_stop_errors_after_the_daemon_ended(tmp_path):
    # Stopping an unloaded unit can report an error once its process has gone.
    result = run_wheel_install(tmp_path, load="not-found", stop_fails=True)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert "systemctl is-active romper-runs.service" in recorded
    assert any(line.startswith("uv tool install") for line in recorded)


def test_install_keeps_the_wheel_when_the_run_daemon_will_not_stop(tmp_path):
    result = run_wheel_install(tmp_path, stop_fails=True, stays_active=True)

    assert result.returncode == 1
    assert "run daemon" in result.stderr
    assert not any(line.startswith("uv tool install") for line in calls(tmp_path))


@pytest.mark.parametrize("load", ["loaded", "not-found"])
def test_install_keeps_the_wheel_when_the_daemon_state_cannot_be_read(tmp_path, load):
    # systemd answering nothing about the state is not an answer that the
    # daemon has gone. It may still own the runs, so the code it runs stays
    # where it is (D4).
    result = run_wheel_install(
        tmp_path, load=load, stop_fails=True, stays_active=True, query_fails=True
    )

    assert result.returncode == 1
    assert "run daemon" in result.stderr
    assert not any(line.startswith("uv tool install") for line in calls(tmp_path))


def run_uninstall(
    tmp_path: Path,
    *,
    load: str = "loaded",
    active: bool = True,
    stop_fails: bool = False,
    stays_active: bool = False,
    query_fails: bool = False,
    ledger: tuple[str, ...] = (),
) -> subprocess.CompletedProcess:
    """Run uninstall.sh's removal phase, which starts after its ownership gate.

    The knobs are `run_wheel_install`'s: `load` is systemd's `LoadState`,
    `active` whether the daemon still runs, `stays_active` whether a stop
    leaves it running, and `query_fails` whether systemd answers the state
    question at all. `ledger` adds paths to the ownership ledger beside the
    ones this harness records, for what a later step of setup created.
    """
    state = tmp_path / "lib" / "runs"
    state.mkdir(parents=True)
    (state / "runs.sqlite3").write_text("database\n")
    audit = tmp_path / "varlog" / "runs-audit.jsonl"
    audit.parent.mkdir()
    audit.write_text('{"event": "run.queued"}\n')
    units = tmp_path / "units"
    units.mkdir()
    (units / "romper-runs.service").write_text("[Unit]\n")
    (tmp_path / "owned").write_text(
        "".join(
            f"{line}\n"
            for line in (
                f"{units}/romper-runs.service",
                str(state),
                str(audit),
                *ledger,
            )
        )
    )
    if active:
        (tmp_path / "active").touch()
    body = UNINSTALL.read_text().split("found=$(unowned)\n", 1)[1].split("\nfi\n", 1)[1]
    return run_lib(
        tmp_path,
        "cloudflare=0\n"
        f"LOAD={load}\nSTOP_FAILS={int(stop_fails)}\n"
        f"QUERY_FAILS={int(query_fails)}\n"
        f"STAYS_ACTIVE={int(stays_active)}\n"
        + SYSTEMCTL_STUB
        + 'nft() { printf "nft %s\\n" "$*" >> "$T/calls"; }\n'
        'apparmor_parser() { printf "apparmor_parser %s\\n" "$*" >> "$T/calls"; }\n'
        + body,
    )


def test_uninstall_stops_runs_service_first_and_keeps_run_state(tmp_path):
    result = run_uninstall(tmp_path)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert recorded[0] == "systemctl show -P LoadState romper-runs.service"
    assert recorded[1] == "systemctl stop romper-runs.service"
    # The unit goes; the runs, the database inside them and the audit log stay,
    # and uninstall still records them as romper's for the next setup.
    assert not (tmp_path / "units" / "romper-runs.service").exists()
    state = tmp_path / "lib" / "runs"
    audit = tmp_path / "varlog" / "runs-audit.jsonl"
    assert (state / "runs.sqlite3").read_text() == "database\n"
    assert audit.read_text() == '{"event": "run.queued"}\n'
    ledger = (tmp_path / "owned").read_text().splitlines()
    assert ledger == [str(state), str(audit)]
    assert "/var/lib/romper/runs" in result.stdout
    assert "/var/log/romper/runs-audit.jsonl" in result.stdout


def test_uninstall_stops_a_live_run_daemon_whose_unit_file_is_gone(tmp_path):
    # The daemon still owns the runs, so cleanup must not start around it.
    result = run_uninstall(tmp_path, load="not-found")

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert recorded[:3] == [
        "systemctl show -P LoadState romper-runs.service",
        "systemctl is-active romper-runs.service",
        "systemctl stop romper-runs.service",
    ]
    assert (tmp_path / "lib" / "runs" / "runs.sqlite3").read_text() == "database\n"


def test_uninstall_removes_nothing_when_the_run_daemon_will_not_stop(tmp_path):
    result = run_uninstall(tmp_path, stop_fails=True, stays_active=True)

    assert result.returncode == 1
    assert "run daemon" in result.stderr
    assert (tmp_path / "units" / "romper-runs.service").exists()
    assert calls(tmp_path) == [
        "systemctl show -P LoadState romper-runs.service",
        "systemctl stop romper-runs.service",
        "systemctl is-active romper-runs.service",
    ]


def test_uninstall_removes_nothing_when_the_daemon_state_cannot_be_read(tmp_path):
    # The same rule on the way out: with no answer about the state, the daemon
    # may still own the runs and their workers, so nothing is removed (D5).
    result = run_uninstall(
        tmp_path, stop_fails=True, stays_active=True, query_fails=True
    )

    assert result.returncode == 1
    assert "run daemon" in result.stderr
    assert (tmp_path / "units" / "romper-runs.service").exists()
    assert (tmp_path / "lib" / "runs" / "runs.sqlite3").read_text() == "database\n"


def test_runs_service_waits_for_the_daemon_and_outlives_its_workers():
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.read(UNIT)
    assert unit.has_section("Service"), f"{UNIT} does not exist"
    service = unit["Service"]
    # The daemon reports READY=1 itself, so setup's wait and systemd's own
    # ordering both mean the store is open and the lock is held.
    assert service["Type"] == "notify"
    assert service["NotifyAccess"] == "main"
    # A run scope binds to this service, so on stop systemd stops the scope
    # after the daemon exits. KillMode=mixed sends SIGTERM to the daemon alone
    # and leaves its children to the scope.
    assert service["KillMode"] == "mixed"
    assert service["TimeoutStopSec"] == "90"
    assert service["TimeoutStartSec"] == "120"
    assert service["ExecStart"] == "/opt/romper/bin/romper run daemon"
    assert service["User"] == "root"
    assert service["UMask"] == "0077"
    assert service["RuntimeDirectory"] == "romper-runs"
    assert service["RuntimeDirectoryMode"] == "0700"
    assert service["Restart"] == "on-failure"
    assert service["EnvironmentFile"] == "/etc/romper/romper.env"
    assert unit["Unit"]["Requires"] == "romper-firewall.service"
    assert "romper-firewall.service" in unit["Unit"]["After"]


XAUTH_HELPER = ROOT / "remote/desktop/romper-run-xauth"
# The stub every program the helper runs is wrapped in: it records its own
# command line, as another account could read it from /proc, and then runs the
# real program.
ARGV_WRAPPER = """#!/usr/bin/env bash
printf '%s %s\\n' "${{0##*/}}" "$*" >> "$RECORDED"
exec {real} "$@"
"""


def _wrapped_path(tmp_path: Path, *programs: str) -> Path:
    """A PATH holding a recording wrapper for each of these programs."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for program in programs:
        real = shutil.which(program)
        assert real is not None, program
        wrapper = stubs / program
        wrapper.write_text(ARGV_WRAPPER.format(real=real), encoding="utf-8")
        wrapper.chmod(0o755)
    return stubs


def test_the_run_display_cookie_never_reaches_a_command_line(tmp_path):
    """The cookie is the only thing between another local account and a GUI
    run's screen, and `/proc` on an Ubuntu host hides no process's arguments
    from any account, so no program the helper runs may hold it in its own.

    The helper is run for real, with its runtime directory rewritten the way
    this file rewrites the installer's paths, and with each program it calls
    wrapped in a recorder that then runs the real one.
    """
    for program in ("xauth", "mcookie"):
        if shutil.which(program) is None:
            pytest.skip(f"this machine has no {program}")
    runtime = tmp_path / "romper-run-display-78"
    runtime.mkdir()
    helper = tmp_path / "romper-run-xauth"
    text = XAUTH_HELPER.read_text(encoding="utf-8")
    assert "/run/romper-run-display-" in text
    helper.write_text(
        text.replace("/run/romper-run-display-", f"{tmp_path}/romper-run-display-"),
        encoding="utf-8",
    )
    helper.chmod(0o755)
    recorded = tmp_path / "argv"

    result = subprocess.run(
        [str(helper), "78"],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{_wrapped_path(tmp_path, 'xauth', 'mcookie')}:/usr/bin:/bin",
            "RECORDED": str(recorded),
            "HOME": str(tmp_path),
        },
    )
    assert result.returncode == 0, result.stderr

    # The cookie the helper really wrote, read back through xauth itself.
    authority = runtime / "Xauthority"
    assert oct(authority.stat().st_mode & 0o777) == "0o600"
    listed = subprocess.run(
        ["xauth", "-f", str(authority), "list"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout.split()
    assert listed[1] == "MIT-MAGIC-COOKIE-1", listed
    cookie = listed[2]
    assert len(cookie) == 32, listed

    command_lines = recorded.read_text(encoding="utf-8")
    # Both programs really ran, and the one that took the cookie took it
    # from its input: `source -` is xauth reading its commands from stdin.
    assert "mcookie " in command_lines, command_lines
    assert "xauth -q -f" in command_lines, command_lines
    assert command_lines.rstrip().endswith("source -"), command_lines
    assert cookie not in command_lines, command_lines

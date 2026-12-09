import configparser
import os
import subprocess
from pathlib import Path

import pytest
from test_install_lib import run as run_lib

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "remote/install.d/96-runs.sh"
UNIT = ROOT / "remote/units/romper-runs.service"
INSTALL = ROOT / "remote/install.sh"
UNINSTALL = ROOT / "remote/uninstall.sh"
VERSIONS = ROOT / "remote/versions.env"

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
put() {
  printf 'put %s %s %s\n' "${1##*/}" "$2" "$3" >> "$T/calls"
  command install -D -m "$3" "$1" "$2"
}
apparmor_parser() { printf 'apparmor_parser %s\n' "$*" >> "$T/calls"; }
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
id() {
  [[ $1 == -u && $2 == romper-run && ! -e $T/no-run-account ]] || return 1
  echo 1502
}
systemctl() {
  printf 'systemctl %s\n' "$*" >> "$T/calls"
  [[ $1 != is-active ]] || [[ -e $T/active ]]
}
sleep() { printf 'sleep\n' >> "$T/calls"; }
"""


def run_installer(
    tmp_path: Path,
    *,
    active: bool = True,
    listing: bool = True,
    bind_fd: bool = True,
    ship_profile: bool = True,
) -> subprocess.CompletedProcess:
    remote = tmp_path / "remote"
    remote.mkdir(exist_ok=True)
    (remote / "lib.sh").write_text(STUBS)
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
    # The MCP step creates /var/log/romper before this one runs.
    (tmp_path / "varlog").mkdir(exist_ok=True)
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
        .replace("romper=/opt/romper/bin/romper", f"romper={romper}")
        .replace("bwrap=/usr/bin/bwrap", f"bwrap={bwrap}")
        .replace(
            "sandbox=/opt/romper/libexec/romper-run-bwrap",
            f"sandbox={tmp_path}/libexec/romper-run-bwrap",
        )
    )
    # A path the rewrite missed would reach for the real host.
    code = "\n".join(
        line for line in program.splitlines() if not line.lstrip().startswith("#")
    )
    for outside in ("/opt/romper", "/usr/bin/bwrap", "/var/lib/romper", "/var/log"):
        assert outside not in code, f"the step still names {outside}"
    return subprocess.run(
        ["bash", "-c", program],
        env=os.environ | {"T": str(tmp_path), "ROMPER_REMOTE": str(remote)},
        capture_output=True,
        text=True,
        check=False,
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
        line for line in recorded if line.startswith(("unit ", "systemctl ", "romper "))
    ]
    assert ordered == [
        "unit romper-runs.service",
        "systemctl enable --quiet romper-runs.service",
        "systemctl restart romper-runs.service",
        "systemctl is-active --quiet romper-runs.service",
        "romper run list --json",
    ]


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
    tmp_path: Path, *, ours: bool = True, load: str = "loaded", stop_fails: bool = False
) -> subprocess.CompletedProcess:
    """Run install.sh's wheel step, from the uv check to the romper link."""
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
    program = (
        "set -euo pipefail\n"
        f"T={tmp_path}\nstage={stage}\nUV_VERSION={uv_version}\nLOAD={load}\n"
        f"STOP_FAILS={int(stop_fails)}\n"
        'log() { printf "%s\\n" "$*" >> "$T/log"; }\n'
        'die() { printf "romper: %s\\n" "$*" >&2; exit 1; }\n'
        f"ours_unit() {{ [[ $1 == romper-runs.service && {int(ours)} == 1 ]]; }}\n"
        "systemctl() {\n"
        '  printf "systemctl %s\\n" "$*" >> "$T/calls"\n'
        '  if [[ $* == "show -P LoadState romper-runs.service" ]]; then\n'
        '    printf "%s\\n" "$LOAD"\n'
        "    return 0\n"
        "  fi\n"
        "  [[ $1 != stop ]] || ((!STOP_FAILS))\n"
        "}\n" + fragment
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
    ("ours", "load"),
    [(False, "loaded"), (True, "not-found")],
    ids=["foreign", "absent"],
)
def test_install_replaces_the_wheel_when_no_run_daemon_is_romper_s(
    tmp_path, ours, load
):
    result = run_wheel_install(tmp_path, ours=ours, load=load)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert "systemctl stop romper-runs.service" not in recorded
    assert any(line.startswith("uv tool install") for line in recorded)


def test_install_keeps_the_wheel_when_the_run_daemon_will_not_stop(tmp_path):
    result = run_wheel_install(tmp_path, stop_fails=True)

    assert result.returncode == 1
    assert "run daemon" in result.stderr
    assert not any(line.startswith("uv tool install") for line in calls(tmp_path))


def run_uninstall(
    tmp_path: Path, *, stop_fails: bool = False
) -> subprocess.CompletedProcess:
    """Run uninstall.sh's removal phase, which starts after its ownership gate."""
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
        f"{units}/romper-runs.service\n{state}\n{audit}\n",
    )
    body = UNINSTALL.read_text().split("found=$(unowned)\n", 1)[1].split("\nfi\n", 1)[1]
    return run_lib(
        tmp_path,
        "cloudflare=0\n"
        f"STOP_FAILS={int(stop_fails)}\n"
        "systemctl() {\n"
        '  printf "systemctl %s\\n" "$*" >> "$T/calls"\n'
        '  if [[ ${3:-} == LoadState ]]; then printf "loaded\\n"; return 0; fi\n'
        "  [[ $1 != stop ]] || ((!STOP_FAILS))\n"
        "}\n"
        'nft() { printf "nft %s\\n" "$*" >> "$T/calls"; }\n'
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


def test_uninstall_removes_nothing_when_the_run_daemon_will_not_stop(tmp_path):
    result = run_uninstall(tmp_path, stop_fails=True)

    assert result.returncode == 1
    assert "run daemon" in result.stderr
    assert (tmp_path / "units" / "romper-runs.service").exists()
    assert calls(tmp_path) == [
        "systemctl show -P LoadState romper-runs.service",
        "systemctl stop romper-runs.service",
    ]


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

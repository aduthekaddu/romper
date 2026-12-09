import configparser
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "remote/install.d/96-runs.sh"
UNIT = ROOT / "remote/units/romper-runs.service"

# Stand-ins for the lib.sh helpers 96-runs.sh calls. The ownership ledger, the
# modes and the paths are real, so each test reads back what the step wrote.
# Only the calls a test user cannot make are recorded instead: install's owner
# and group, the unit, the service and the daemon's own readiness answer.
STUBS = r"""
OWNED=$T/owned
die() { printf 'romper: %s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*" >> "$T/log"; }
owned() { grep -qxF "$1" "$OWNED" 2>/dev/null; }
own() { owned "$1" || printf '%s\n' "$1" >> "$OWNED"; }
unit() { printf 'unit %s\n' "$*" >> "$T/calls"; }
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
    tmp_path: Path, *, active: bool = True, listing: bool = True
) -> subprocess.CompletedProcess:
    remote = tmp_path / "remote"
    remote.mkdir(exist_ok=True)
    (remote / "lib.sh").write_text(STUBS)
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
    (tmp_path / "log").mkdir(exist_ok=True)
    # No flag or environment variable moves a host path, so the test rewrites
    # the three the step names and leaves the rest of it alone.
    assert INSTALLER.is_file(), f"{INSTALLER} does not exist"
    program = (
        INSTALLER.read_text()
        .replace("state=/var/lib/romper/runs", f"state={tmp_path}/lib/runs")
        .replace(
            "audit=/var/log/romper/runs-audit.jsonl",
            f"audit={tmp_path}/log/runs-audit.jsonl",
        )
        .replace("romper=/opt/romper/bin/romper", f"romper={romper}")
    )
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
    audit = tmp_path / "log" / "runs-audit.jsonl"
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
    audit = tmp_path / "log" / "runs-audit.jsonl"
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
    assert not (tmp_path / "log" / "runs-audit.jsonl").exists()
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))
    assert list(elsewhere.iterdir()) == []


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

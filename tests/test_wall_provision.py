import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "remote/install.d/95-wall.sh"

STUBS = r"""
UNIT_DIR=$T/units
die() { printf '%s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*" >> "$T/log"; }
owned() { grep -qxF "$1" "$T/owned" 2>/dev/null; }
ours_unit() { owned "$UNIT_DIR/$1"; }
unit() { printf 'unit %s\n' "$*" >> "$T/calls"; }
systemctl() { printf 'systemctl %s\n' "$*" >> "$T/calls"; }
runuser() { printf 'runuser %s\n' "$*" >> "$T/calls"; }
sleep() { :; }
stat() { cat "$T/socket-stat" 2>/dev/null || return 1; }
"""


def run_installer(tmp_path, configured: str, socket_stat: str | None = None):
    remote = tmp_path / "remote"
    remote.mkdir(exist_ok=True)
    (remote / "lib.sh").write_text(STUBS)
    if socket_stat is not None:
        (tmp_path / "socket-stat").write_text(socket_stat + "\n")
        (tmp_path / "notify.sock").write_text("")
    romper = tmp_path / "romper"
    romper.write_text(f'#!/usr/bin/env bash\necho "romper $*" >> "{tmp_path}/calls"\n')
    romper.chmod(0o755)
    program = (
        INSTALLER.read_text()
        .replace("romper=/opt/romper/bin/romper", f"romper={romper}")
        .replace(
            "socket=/run/romper-notify/notify.sock", f"socket={tmp_path}/notify.sock"
        )
    )
    return subprocess.run(
        ["bash", "-c", program],
        env=os.environ
        | {
            "T": str(tmp_path),
            "ROMPER_REMOTE": str(remote),
            "ROMPER_WEB_PORT": "8783",
            "ROMPER_NOTIFY_CONFIGURED": configured,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def calls(tmp_path) -> list[str]:
    return (tmp_path / "calls").read_text().splitlines()


def test_unconfigured_notify_disables_only_an_owned_relay(tmp_path):
    (tmp_path / "owned").write_text(f"{tmp_path}/units/romper-notify.service\n")
    result = run_installer(tmp_path, "false")
    assert result.returncode == 0, result.stderr
    assert "systemctl disable --now romper-notify.service" in calls(tmp_path)
    assert not any(c.startswith("romper notify") for c in calls(tmp_path))
    assert calls(tmp_path)[-1].endswith("http://127.0.0.1:8783/romper/api/wall")


def test_unconfigured_notify_leaves_a_foreign_unit_alone(tmp_path):
    result = run_installer(tmp_path, "false")
    assert result.returncode == 0, result.stderr
    assert not any("romper-notify" in c for c in calls(tmp_path))


def test_configured_notify_installs_and_waits_for_the_relay_socket(tmp_path):
    result = run_installer(tmp_path, "true", socket_stat="socket root romper 660")
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == [
        "romper notify configure",
        "unit romper-notify.service",
        "systemctl enable --quiet romper-notify.service",
        "systemctl restart romper-notify.service",
        (
            "runuser -u romper -- curl -fsS -o /dev/null --max-time 5 "
            "http://127.0.0.1:8783/romper/api/wall"
        ),
    ]


def test_configured_notify_fails_when_the_socket_is_wrong(tmp_path):
    result = run_installer(tmp_path, "true", socket_stat="socket root root 666")
    assert result.returncode == 1
    assert "relay socket" in result.stderr

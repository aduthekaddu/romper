import os
import subprocess
from pathlib import Path

import pytest
from _firewall_step import firewall_program, write_plan_stub

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "remote/install.d/90-usage.sh"

STUBS = r"""
die() { printf '%s\n' "$*" >&2; exit 1; }
owned() { grep -qxF "$1" "$T/owned" 2>/dev/null; }
own() { owned "$1" || printf '%s\n' "$1" >> "$T/owned"; }
unit() { printf 'unit %s\n' "$*" >> "$T/calls"; }
systemctl() { printf 'systemctl %s\n' "$*" >> "$T/calls"; }
runuser() { printf 'runuser %s\n' "$*" >> "$T/calls"; }
stat() {
  python3 -c 'import os, stat, sys
s = os.stat(sys.argv[1])
mode = s.st_mode & 0o7777
if stat.S_ISDIR(s.st_mode):
    mode |= 0o2000
print("root romper", format(mode, "o"))' "${@: -1}"
}
install() {
  printf 'install %s\n' "$*" >> "$T/calls"
  python3 -c 'import os, pathlib, sys
args = sys.argv[1:]
mode = int(args[args.index("-m") + 1], 8)
path = pathlib.Path(args[-1])
if "-d" in args:
    path.mkdir(parents=True, exist_ok=True)
else:
    path.write_bytes(b"")
path.chmod(mode)' "$@"
}
"""


def run_installer(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir(exist_ok=True)
    (remote / "lib.sh").write_text(STUBS)
    program = INSTALLER.read_text().replace(
        "directory=/var/lib/romper/usage", f"directory={tmp_path}/usage"
    )
    return subprocess.run(
        ["bash", "-c", program],
        env=os.environ
        | {
            "T": str(tmp_path),
            "ROMPER_REMOTE": str(remote),
            "ROMPER_WEB_PORT": "8783",
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_usage_install_creates_private_owned_state_and_checks_database_readability(
    tmp_path,
):
    result = run_installer(tmp_path)
    assert result.returncode == 0, result.stderr
    directory = tmp_path / "usage"
    database = directory / "usage.sqlite3"
    assert directory.stat().st_mode & 0o777 == 0o750
    assert database.stat().st_mode & 0o777 == 0o640
    assert (tmp_path / "owned").read_text().splitlines() == [
        str(directory),
        str(database),
    ]
    calls = (tmp_path / "calls").read_text().splitlines()
    assert f"install -d -o root -g romper -m 2750 {directory}" in calls
    assert "systemctl start romper-usage.service" in calls
    assert "systemctl enable --quiet romper-web.service romper-usage.timer" in calls
    assert calls[-1].endswith("http://127.0.0.1:8783/romper/api/usage")


def test_usage_install_reuses_owned_database_without_truncating_it(tmp_path):
    assert run_installer(tmp_path).returncode == 0
    database = tmp_path / "usage/usage.sqlite3"
    database.write_bytes(b"retained ledger")
    result = run_installer(tmp_path)
    assert result.returncode == 0, result.stderr
    assert database.read_bytes() == b"retained ledger"
    assert len((tmp_path / "owned").read_text().splitlines()) == 2


@pytest.mark.parametrize("existing", ["directory", "database", "symlink"])
def test_usage_install_refuses_unowned_paths_before_starting_services(
    tmp_path, existing
):
    directory = tmp_path / "usage"
    database = directory / "usage.sqlite3"
    if existing == "symlink":
        foreign = tmp_path / "foreign"
        foreign.mkdir()
        directory.symlink_to(foreign)
    else:
        directory.mkdir(mode=0o2750)
        directory.chmod(0o2750)
        if existing == "database":
            (tmp_path / "owned").write_text(f"{directory}\n")
            database.write_bytes(b"foreign ledger")
    result = run_installer(tmp_path)
    assert result.returncode == 1
    assert "did not create" in result.stderr
    assert not (tmp_path / "calls").exists()
    if existing == "database":
        assert database.read_bytes() == b"foreign ledger"


def test_usage_install_rejects_a_link_even_with_an_ownership_record(tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    directory = tmp_path / "usage"
    directory.symlink_to(foreign)
    (tmp_path / "owned").write_text(f"{directory}\n")
    result = run_installer(tmp_path)
    assert result.returncode == 1
    assert "regular directory" in result.stderr
    assert not list(foreign.iterdir())


def test_usage_install_rejects_relaxed_database_permissions(tmp_path):
    assert run_installer(tmp_path).returncode == 0
    database = tmp_path / "usage/usage.sqlite3"
    database.chmod(0o644)
    (tmp_path / "calls").unlink()
    result = run_installer(tmp_path)
    assert result.returncode == 1
    assert "mode 0640" in result.stderr
    assert not (tmp_path / "calls").exists()


def test_firewall_protects_the_configured_web_port_with_the_existing_uid_allowlist(
    tmp_path,
):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "lib.sh").write_text(
        STUBS
        + r"""
TABLE='nft inet romper'
id() { if [[ $2 == romper ]]; then echo 1500; else echo 1501; fi; }
port_free() { printf '%s\n' "$1" >> "$T/ports"; }
put() { cp "$1" "$T/saved.nft"; }
nft() { [[ $1 == -c && $2 == -f && -s $3 ]]; }
"""
    )
    result = subprocess.run(
        ["bash", "-c", firewall_program(tmp_path, write_plan_stub(tmp_path))],
        env=os.environ
        | {
            "T": str(tmp_path),
            "ROMPER_REMOTE": str(remote),
            "ROMPER_RUN": str(tmp_path),
            "ROMPER_STREAM_PORT": "8780",
            "ROMPER_TUNNEL_METRICS_PORT": "8781",
            "ROMPER_MCP_PORT": "8782",
            "ROMPER_RUNS_PORT": "8786",
            "ROMPER_WEB_PORT": "9073",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "ports").read_text().splitlines() == [
        "8780",
        "8781",
        "8782",
        "9073",
        "8786",
    ]
    rules = (tmp_path / "saved.nft").read_text()
    assert "elements = { 8780, 8781, 8782, 9073, 8786 }" in rules
    assert rules.count("meta skuid != { 1500, 1501 }") == 4
    for ports in ("ports", "display_ports"):
        assert (
            f"tcp dport @{ports} ip daddr 127.0.0.0/8 meta skuid != {{ 1500, 1501 }}"
            in rules
        )
        assert (
            f"tcp dport @{ports} ip6 daddr ::1 meta skuid != {{ 1500, 1501 }}" in rules
        )

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIREWALL = ROOT / "remote/install.d/40-firewall.sh"

# Stand-ins for the lib.sh helpers that 40-firewall.sh calls. Each account has
# its own uid, so a rule written for the wrong account shows up.
STUBS = r"""
TABLE='nft inet romper'
die() { printf 'romper: %s\n' "$*" >&2; exit 1; }
id() {
  case $2 in
    romper) echo 1500 ;;
    romper-tunnel) echo 1501 ;;
    romper-run) [[ -e $T/run-account ]] && echo 1502 ;;
    *) false ;;
  esac || { printf "id: '%s': no such user\n" "$2" >&2; return 1; }
}
port_free() { :; }
own() { :; }
put() { cp "$1" "$T/saved.nft"; }
unit() { :; }
systemctl() { printf '%s\n' "$*" >> "$T/systemctl"; }
nft() { [[ $1 == -c && $2 == -f && -s $3 ]]; }
"""

# The rules the firewall step saved before the romper-run guards, without
# comment lines.
PREVIOUS_RULES = """\
table inet romper
delete table inet romper
table inet romper {
  include "/run/romper-displays/ports.nft"
  set ports {
    type inet_service
    elements = { 8780, 8781, 8782, 8783 }
  }

  chain output {
    type filter hook output priority filter; policy accept;
    tcp dport @ports ip daddr 127.0.0.0/8 meta skuid != { 1500, 1501 } counter reject with tcp reset
    tcp dport @ports ip6 daddr ::1 meta skuid != { 1500, 1501 } counter reject with tcp reset
    tcp dport @display_ports ip daddr 127.0.0.0/8 meta skuid != { 1500, 1501 } counter reject with tcp reset
    tcp dport @display_ports ip6 daddr ::1 meta skuid != { 1500, 1501 } counter reject with tcp reset
  }
}
"""

# Every local and broadcast address of this host, link-local and cloud metadata addresses, and
# the tailnet.
RUN_DESTINATIONS = [
    "fib daddr type { local, broadcast }",
    "ip daddr 169.254.0.0/16",
    "ip6 daddr fe80::/10",
    "ip6 daddr fd00:ec2::254",
    'oifname "tailscale0"',
    "ip daddr 100.64.0.0/10",
    "ip6 daddr fd7a:115c:a1e0::/48",
]


def run_firewall(tmp_path: Path, *, run_account: bool) -> subprocess.CompletedProcess:
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "lib.sh").write_text(STUBS)
    if run_account:
        (tmp_path / "run-account").touch()
    return subprocess.run(
        ["bash", str(FIREWALL)],
        env=os.environ
        | {
            "T": str(tmp_path),
            "ROMPER_REMOTE": str(remote),
            "ROMPER_RUN": str(tmp_path),
            "ROMPER_STREAM_PORT": "8780",
            "ROMPER_TUNNEL_METRICS_PORT": "8781",
            "ROMPER_MCP_PORT": "8782",
            "ROMPER_WEB_PORT": "8783",
            "ROMPER_FAST_ENABLED": "false",
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_firewall_adds_run_egress_guards_for_the_romper_run_uid(tmp_path):
    result = run_firewall(tmp_path, run_account=True)

    assert result.returncode == 0, result.stderr
    lines = [
        line
        for line in (tmp_path / "saved.nft").read_text().splitlines()
        if not line.lstrip().startswith("#")
    ]
    rules = [line.strip() for line in lines]
    output_start = rules.index("chain output {")
    output_end = rules.index("}", output_start)
    guards = set()
    for destination in RUN_DESTINATIONS:
        tcp = f"meta skuid 1502 {destination} meta l4proto tcp counter reject with tcp reset"
        other = f"meta skuid 1502 {destination} counter reject"
        assert tcp in rules
        assert other in rules
        assert output_start < rules.index(tcp) < rules.index(other) < output_end
        guards |= {tcp, other}
    previous = [line for line in lines if line.strip() not in guards]
    assert "\n".join(previous) + "\n" == PREVIOUS_RULES
    assert "reload romper-firewall.service" in (tmp_path / "systemctl").read_text()


def test_firewall_stops_when_the_romper_run_account_is_missing(tmp_path):
    result = run_firewall(tmp_path, run_account=False)

    assert result.returncode == 1
    assert any(
        line.startswith("romper: ") and "romper-run" in line
        for line in result.stderr.splitlines()
    )
    assert not (tmp_path / "saved.nft").exists()
    assert not (tmp_path / "systemctl").exists()

"""The firewall step: romper's own table, Slice 3B's guards for the run
account, and the egress plan it loads with them.

The step asks `romper run egress-plan --nft` once and splices what it answers
into the table it writes, so these tests render the block with the real
renderer and read back where each line landed. The loaded file is a path under
the test's own root, so the keep-and-restore order can be read back too.
"""

import ast
import ipaddress
import os
import subprocess
from pathlib import Path

import pytest
from _firewall_step import (
    DIE,
    FIREWALL,
    RUN_UID,
    firewall_program,
    loaded_path,
    write_plan_stub,
)

from romper.runs.egress import (
    DIGEST_MARKER,
    RULES_MARKER,
    build_plan,
    render_nft,
)

# The one harness that runs the step: tests/_firewall_step.py.
HARNESS = "_firewall_step"

# Stand-ins for the lib.sh helpers that 40-firewall.sh calls. Each account has
# its own uid, so a rule written for the wrong account shows up. put, install
# and the loaded file are real, so each test reads back what the step wrote.
STUBS = (
    DIE
    + r"""
TABLE='nft inet romper'
id() {
  case $2 in
    romper) echo 1500 ;;
    romper-tunnel) echo 1501 ;;
    romper-run) [[ -e $T/run-account ]] && echo 1502 ;;
    *) false ;;
  esac || { printf "id: '%s': no such user\n" "$2" >&2; return 1; }
}
port_free() { printf 'port_free %s\n' "$*" >> "$T/ports"; }
own() { :; }
put() {
  cp "$1" "$T/saved.nft"
  printf 'put %s %s\n' "$2" "$3" >> "$T/calls"
  [[ -f $2 ]] && cmp -s "$1" "$2" && return 1
  command install -D -m "$3" "$1" "$2"
}
unit() { :; }
systemctl() {
  printf '%s\n' "$*" >> "$T/systemctl"
  case $1 in
    reload | start) [[ ! -e $T/load-fails ]] ;;
    *) : ;;
  esac
}
nft() { [[ $1 == -c && $2 == -f && -s $3 ]]; }
"""
)

# The rules the firewall step saved before the romper-run guards and the
# egress plan, without comment lines.
PREVIOUS_RULES = """\
table inet romper
delete table inet romper
table inet romper {
  include "/run/romper-displays/ports.nft"
  set ports {
    type inet_service
    elements = { 8780, 8781, 8782, 8783, 8786 }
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


def _v4(*octets: int) -> str:
    """A literal public address fails scripts/personal_values.py, so every
    address a test needs is built from its octets (decision 21)."""
    return str(ipaddress.IPv4Address(bytes(octets)))


PUBLIC_RESOLVER = _v4(1, 1, 1, 1)
PRIVATE_RESOLVER = "10.0.0.53"
PUBLIC_NETWORK = f"{_v4(93, 184, 216, 0)}/24"
OTHER_NETWORK = f"{_v4(93, 184, 217, 0)}/24"


def _plan(listed: list[str], routes: list[str]):
    return build_plan(
        listed=listed, host_resolvers=[], routes=routes, host_addresses=[]
    )


def run_firewall(
    tmp_path: Path,
    *,
    run_account: bool = True,
    listed: list[str] | None = None,
    routes: list[str] | None = None,
    plan_fails: bool = False,
    load_fails: bool = False,
):
    """Run the step with one plan, and return the result and that plan."""
    remote = tmp_path / "remote"
    remote.mkdir(exist_ok=True)
    (remote / "lib.sh").write_text(STUBS)
    if run_account:
        (tmp_path / "run-account").touch()
    if load_fails:
        (tmp_path / "load-fails").touch()
    elif (tmp_path / "load-fails").exists():
        (tmp_path / "load-fails").unlink()
    plan = _plan(listed or [], routes or [])
    stub = write_plan_stub(tmp_path, render_nft(plan, run_uid=RUN_UID))
    if plan_fails:
        (tmp_path / "plan-fails").touch()
    result = subprocess.run(
        ["bash", "-c", firewall_program(tmp_path, stub)],
        env=os.environ
        | {
            "T": str(tmp_path),
            "ROMPER_REMOTE": str(remote),
            "ROMPER_RUN": str(tmp_path),
            "ROMPER_STREAM_PORT": "8780",
            "ROMPER_TUNNEL_METRICS_PORT": "8781",
            "ROMPER_MCP_PORT": "8782",
            "ROMPER_WEB_PORT": "8783",
            "ROMPER_RUNS_PORT": "8786",
            "ROMPER_FAST_ENABLED": "false",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, plan


def _loaded(tmp_path: Path) -> str:
    path = loaded_path(tmp_path)
    return path.read_text() if path.is_file() else ""


def _rules(tmp_path: Path) -> list[str]:
    return [
        line.strip()
        for line in (tmp_path / "saved.nft").read_text().splitlines()
        if not line.lstrip().startswith("#")
    ]


def _ports(tmp_path: Path) -> list[str]:
    """Every port the step asked lib.sh to check, in order."""
    path = tmp_path / "ports"
    return path.read_text().splitlines() if path.exists() else []


def _calls(tmp_path: Path) -> list[str]:
    path = tmp_path / "calls"
    return path.read_text().splitlines() if path.exists() else []


def test_firewall_adds_run_egress_guards_for_the_romper_run_uid(tmp_path):
    result, plan = run_firewall(tmp_path)

    assert result.returncode == 0, result.stderr
    rules = _rules(tmp_path)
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
    # The plan arrives as two whole blocks, and what is left is Slice 3B's
    # own rules, byte for byte.
    saved = (tmp_path / "saved.nft").read_text()
    sets, _, rules = render_nft(plan, run_uid=RUN_UID).partition(f"\n{RULES_MARKER}\n")
    assert f"{sets}\n" in saved
    assert f"{rules}\n" in saved
    remainder = saved.replace(f"{sets}\n", "", 1).replace(f"{rules}\n", "", 1)
    previous = [
        line
        for line in remainder.splitlines()
        if not line.lstrip().startswith("#") and line.strip() not in guards
    ]
    assert "\n".join(previous) + "\n" == PREVIOUS_RULES
    assert "reload romper-firewall.service" in (tmp_path / "systemctl").read_text()


def test_firewall_rules_name_the_runs_port(tmp_path):
    """The run service's reserved port is protected like every other romper
    port, although nothing listens on it yet (O1): only romper and
    romper-tunnel may reach it on the loopback addresses, and the step refuses
    to write rules while another program holds it."""
    result, _ = run_firewall(tmp_path)

    assert result.returncode == 0, result.stderr
    rules = _rules(tmp_path)
    elements = [line for line in rules if line.startswith("elements = {")]
    assert elements == ["elements = { 8780, 8781, 8782, 8783, 8786 }"], rules
    assert "port_free 8786" in _ports(tmp_path), _ports(tmp_path)


def test_firewall_stops_when_the_romper_run_account_is_missing(tmp_path):
    result, _ = run_firewall(tmp_path, run_account=False)

    assert result.returncode == 1
    assert any(
        line.startswith("romper: ") and "romper-run" in line
        for line in result.stderr.splitlines()
    )
    assert not (tmp_path / "saved.nft").exists()
    assert not (tmp_path / "systemctl").exists()
    assert _calls(tmp_path) == []


def test_first_install_writes_sets_rules_and_digest_together(tmp_path):
    result, plan = run_firewall(
        tmp_path, listed=[PUBLIC_RESOLVER], routes=[PUBLIC_NETWORK]
    )

    assert result.returncode == 0, result.stderr
    # One call, so the sets, the rules and the digest all describe one plan.
    assert [line for line in _calls(tmp_path) if line.startswith("romper ")] == [
        "romper run egress-plan --nft"
    ]
    loaded = _loaded(tmp_path)
    assert f'comment "{DIGEST_MARKER}{plan.digest}"' in loaded
    for name in ("run_resolvers4", "run_resolvers6", "run_onlink4", "run_onlink6"):
        assert f"set {name} {{" in loaded
    assert f"elements = {{ {PUBLIC_RESOLVER} }}" in loaded
    assert f"elements = {{ {PUBLIC_NETWORK} }}" in loaded
    assert f"meta skuid {RUN_UID} ip daddr @run_resolvers4 udp dport 53" in loaded
    assert loaded == (tmp_path / "saved.nft").read_text()


def test_rule_order_is_guards_resolver_accept_private_onlink(tmp_path):
    result, _ = run_firewall(
        tmp_path, listed=[PRIVATE_RESOLVER], routes=[PUBLIC_NETWORK]
    )

    assert result.returncode == 0, result.stderr
    rules = _rules(tmp_path)
    output_start = rules.index("chain output {")
    output_end = rules.index("}", output_start)
    # Slice 3B's guards stay first and unchanged, byte for byte.
    guard_lines = [
        rules.index(
            f"meta skuid 1502 {destination} meta l4proto tcp counter reject "
            "with tcp reset"
        )
        for destination in RUN_DESTINATIONS
    ]
    accept = rules.index(
        f"meta skuid {RUN_UID} ip daddr @run_resolvers4 udp dport 53 counter accept"
    )
    private = next(
        index
        for index, line in enumerate(rules)
        if line.startswith(f"meta skuid {RUN_UID} ip daddr {{")
    )
    onlink = rules.index(f"meta skuid {RUN_UID} ip daddr @run_onlink4 counter reject")
    assert output_start < max(guard_lines) < accept < private < onlink < output_end
    # Azure's platform address is among the private refusals, and the plan
    # alone carries it.
    assert f"{_v4(168, 63, 129, 16)}/32" in rules[private]


def test_listed_private_resolver_is_reachable_on_port_53_only(tmp_path):
    result, _ = run_firewall(
        tmp_path, listed=[PRIVATE_RESOLVER], routes=[PUBLIC_NETWORK]
    )

    assert result.returncode == 0, result.stderr
    rules = _rules(tmp_path)
    # The address appears in its set and nowhere else, so the only way a
    # packet reaches it is through the two accepts for port 53.
    naming = [index for index, line in enumerate(rules) if PRIVATE_RESOLVER in line]
    assert [rules[index] for index in naming] == [
        f"elements = {{ {PRIVATE_RESOLVER} }}"
    ]
    accepts = [
        rules.index(
            f"meta skuid {RUN_UID} ip daddr @run_resolvers4 {protocol} dport 53 "
            "counter accept"
        )
        for protocol in ("udp", "tcp")
    ]
    covering = [
        index
        for index, line in enumerate(rules)
        if line.startswith(
            (
                f"meta skuid {RUN_UID} ip daddr {{",
                f"meta skuid {RUN_UID} ip daddr @run_onlink4",
            )
        )
    ]
    assert covering, "no rule refuses the range the resolver sits in"
    assert max(accepts) < min(covering)


def test_plan_change_replaces_sets_and_digest_together(tmp_path):
    first, plan_a = run_firewall(
        tmp_path, listed=[PUBLIC_RESOLVER], routes=[PUBLIC_NETWORK]
    )
    assert first.returncode == 0, first.stderr

    second, plan_b = run_firewall(
        tmp_path, listed=[PRIVATE_RESOLVER], routes=[OTHER_NETWORK]
    )

    assert second.returncode == 0, second.stderr
    assert plan_a.digest != plan_b.digest
    loaded = _loaded(tmp_path)
    assert f'comment "{DIGEST_MARKER}{plan_b.digest}"' in loaded
    assert plan_a.digest not in loaded
    assert f"elements = {{ {OTHER_NETWORK} }}" in loaded
    assert PUBLIC_NETWORK not in loaded
    assert PUBLIC_RESOLVER not in loaded
    assert "reload romper-firewall.service" in (tmp_path / "systemctl").read_text()


def test_failed_rule_load_keeps_previous_rules(tmp_path):
    first, plan_a = run_firewall(
        tmp_path, listed=[PUBLIC_RESOLVER], routes=[PUBLIC_NETWORK]
    )
    assert first.returncode == 0, first.stderr
    kept = _loaded(tmp_path)

    failed, plan_b = run_firewall(
        tmp_path, listed=[PRIVATE_RESOLVER], routes=[OTHER_NETWORK], load_fails=True
    )

    assert failed.returncode != 0
    assert _loaded(tmp_path) == kept
    assert plan_b.digest not in _loaded(tmp_path)
    # The control: the same change with a reload that works writes the new
    # file with the new digest.
    passed, plan_c = run_firewall(
        tmp_path, listed=[PRIVATE_RESOLVER], routes=[OTHER_NETWORK]
    )
    assert passed.returncode == 0, passed.stderr
    assert f'comment "{DIGEST_MARKER}{plan_c.digest}"' in _loaded(tmp_path)
    assert plan_a.digest not in _loaded(tmp_path)


def test_a_plan_that_cannot_be_read_leaves_the_rules_alone(tmp_path):
    first, plan_a = run_firewall(tmp_path, listed=[PUBLIC_RESOLVER])
    assert first.returncode == 0, first.stderr
    kept = _loaded(tmp_path)

    refused, _ = run_firewall(tmp_path, listed=[PRIVATE_RESOLVER], plan_fails=True)

    assert refused.returncode == 1
    assert "egress" in refused.stderr
    assert _loaded(tmp_path) == kept
    assert f'comment "{DIGEST_MARKER}{plan_a.digest}"' in kept


@pytest.mark.parametrize("listed", [[], [PUBLIC_RESOLVER]])
def test_setup_without_runs_writes_empty_resolver_sets(tmp_path, listed):
    result, _ = run_firewall(tmp_path, listed=listed, routes=[PUBLIC_NETWORK])

    assert result.returncode == 0, result.stderr
    loaded = _loaded(tmp_path)
    assert ("set run_resolvers4 {\n    type ipv4_addr\n  }" in loaded) == (not listed)
    # The refusals never depend on a resolver being listed.
    assert f"{_v4(168, 63, 129, 16)}/32" in loaded
    assert f"meta skuid {RUN_UID} ip daddr @run_onlink4 counter reject" in loaded


def test_every_test_that_runs_the_step_moves_its_host_paths():
    """The step names two paths of an installed host: the romper binary it
    asks for the plan, and the ruleset it loads and keeps a copy of. A test
    that runs the step as it stands reaches both on this host, so every test
    that runs it goes through `_firewall_step`, which moves the two paths
    under the test's own root and refuses what is left behind.
    """
    # The installer's list of steps names this one; that test runs nothing.
    names_only = {"test_node.py"}
    reached = []
    for path in sorted(Path(__file__).parent.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if path.name in names_only or FIREWALL.name not in text:
            continue
        # The import, read from the syntax, so naming the harness in a
        # comment or a string is no answer.
        imported = any(
            node.module == HARNESS
            for node in ast.walk(ast.parse(text, filename=path.name))
            if isinstance(node, ast.ImportFrom)
        )
        if not imported:
            reached.append(path.name)
    assert reached == []

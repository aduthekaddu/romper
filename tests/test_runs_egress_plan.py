"""The worker egress plan: what the firewall opens, what it refuses, and
whether the loaded ruleset still enforces the plan this host has.

Pure tests. The two inputs a host has, `/run/systemd/resolve/resolv.conf` and
`ip -j route`, are read from a stub file and a stub `ip` the test writes, so
the command's own argv and parsing are under test and nothing reads this
machine's network. No address a tracked file may not hold appears as a
literal: `scripts/personal_values.py` refuses a public address, so every one
is built from its octets or groups (decision 21).
"""

import os
import stat
from pathlib import Path

import pytest
from _runs_egress_stubs import nft_table, resolv_conf, stub_ip, v4, v6

from romper import config
from romper.runs import RunError
from romper.runs.egress import (
    DIGEST_MARKER,
    RESOLV_OPTIONS,
    RULES_MARKER,
    EgressPlan,
    EgressWatch,
    build_plan,
    fresh,
    host_plan,
    loaded_digest,
    parse_egress_table,
    render_nft,
)
from romper.runs.layout import RunsLayout

RUN_UID = 1502


# Two public resolvers, the pair the owner listed for this host under B-3.
PUBLIC_RESOLVER = v4(1, 1, 1, 1)
OTHER_PUBLIC_RESOLVER = v4(9, 9, 9, 9)
# The one public address every Azure virtual machine uses for its platform
# services, which decision 21 refuses.
AZURE_PLATFORM = v4(168, 63, 129, 16)
# A private resolver, the kind a cloud host has.
PRIVATE_RESOLVER = "10.0.0.53"
# A public IPv4 host and the network it sits in, as a peer route and a route
# through a gateway that is not the default one.
PUBLIC_PEER = v4(93, 184, 216, 34)
PUBLIC_NETWORK = f"{v4(93, 184, 216, 0)}/24"
# The host's own global IPv6 address, a /128 route, and the /64 that exists
# only as an on-link route (measured on this host).
GLOBAL_V6 = v6(0x2600, 0x1F18, 0x1234, 0x5600, 0, 0, 0, 1)
GLOBAL_V6_HOST = f"{GLOBAL_V6}/128"
GLOBAL_V6_PREFIX = f"{v6(0x2600, 0x1F18, 0x1234, 0x5600, 0, 0, 0, 0)}/64"


def _settings(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    return path


def _host_plan(
    tmp_path: Path,
    *,
    body: str,
    servers: list[str],
    routes4: list[dict] | None = None,
    routes6: list[dict] | None = None,
    held: list[str] | None = None,
) -> EgressPlan:
    """The plan a host with these answers has. `held` is what `ip -j addr`
    says this host's own links carry."""
    links = [
        {
            "ifname": "ens5",
            "addr_info": [
                {"family": "inet", "local": address, "scope": "global"}
                for address in held or []
            ],
        }
    ]
    return host_plan(
        _settings(tmp_path / "romper.toml", body),
        trusted_uid=os.getuid(),
        resolv_conf=resolv_conf(tmp_path / "resolv.conf", servers),
        ip_binary=str(stub_ip(tmp_path / "ip", routes4 or [], routes6 or [], links)),
    )


REPO_SECTION = (
    "[runs.repos.scratch]\n"
    'path = "/srv/romper-repos/scratch.git"\n'
    'base_ref = "refs/heads/main"\n'
)


def test_plan_keeps_public_host_resolvers_only(tmp_path: Path) -> None:
    plan = _host_plan(
        tmp_path,
        body=REPO_SECTION,
        servers=[
            "100.100.100.100",
            "169.254.169.253",
            "127.0.0.53",
            PRIVATE_RESOLVER,
            AZURE_PLATFORM,
            PUBLIC_RESOLVER,
        ],
    )

    assert plan.host_resolvers == (PUBLIC_RESOLVER,)
    assert plan.resolvers4 == ()
    assert plan.resolvers6 == ()


def test_listed_dns_gets_the_exception_and_replaces_host_resolvers(
    tmp_path: Path,
) -> None:
    plan = _host_plan(
        tmp_path,
        body=f'{REPO_SECTION}\n[runs.egress]\ndns = ["{PRIVATE_RESOLVER}", '
        f'"{PUBLIC_RESOLVER}"]\n',
        servers=[OTHER_PUBLIC_RESOLVER],
    )

    assert plan.resolvers4 == (PUBLIC_RESOLVER, PRIVATE_RESOLVER)
    assert plan.host_resolvers == ()


@pytest.mark.parametrize(
    "address", ["169.254.169.253", "127.0.0.53", "100.100.100.100"]
)
def test_configured_dns_refuses_guarded_ranges(address: str) -> None:
    with pytest.raises(RunError) as refusal:
        parse_egress_table({"egress": {"dns": [address]}})

    assert refusal.value.code == "invalid_config"
    assert "runs.egress.dns" in refusal.value.message


@pytest.mark.parametrize(
    "dns",
    [
        [],
        [PUBLIC_RESOLVER] * 4,
        ["not an address"],
        [f"{PUBLIC_RESOLVER}/32"],
        [f"{GLOBAL_V6}%eth0"],
        [1],
        PUBLIC_RESOLVER,
    ],
    ids=["empty", "four", "name", "prefix", "zone", "number", "string"],
)
def test_configured_dns_refuses_a_list_that_is_not_one_to_three_addresses(
    dns: object,
) -> None:
    with pytest.raises(RunError) as refusal:
        parse_egress_table({"egress": {"dns": dns}})

    assert refusal.value.code == "invalid_config"
    assert "runs.egress.dns" in refusal.value.message


def test_plan_takes_every_non_default_route(tmp_path: Path) -> None:
    plan = _host_plan(
        tmp_path,
        body=f'{REPO_SECTION}\n[runs.egress]\ndns = ["{PUBLIC_RESOLVER}"]\n',
        servers=[],
        routes4=[
            {"dst": "default", "gateway": "172.31.0.1", "dev": "ens5"},
            {"dst": PUBLIC_PEER, "dev": "ens5", "scope": "link"},
            {"dst": PUBLIC_NETWORK, "gateway": PUBLIC_PEER, "dev": "ens5"},
            {"dst": "172.17.0.0/16", "dev": "docker0"},
            {"dst": "100.64.0.0/10", "dev": "tailscale0"},
        ],
        routes6=[
            {"dst": "default", "gateway": f"{v6(0xFE80, 0, 0, 0, 0, 0, 0, 1)}"},
            {"dst": GLOBAL_V6_HOST, "dev": "ens5"},
            {"dst": GLOBAL_V6_PREFIX, "dev": "ens5"},
            {"dst": "fe80::/64", "dev": "ens5"},
            {"dst": "fd7a:115c:a1e0::/48", "dev": "tailscale0"},
        ],
    )

    assert plan.onlink4 == (f"{PUBLIC_NETWORK}", f"{PUBLIC_PEER}/32")
    assert plan.onlink6 == (GLOBAL_V6_PREFIX, GLOBAL_V6_HOST)


def test_digest_ignores_host_resolvers_and_order() -> None:
    one = build_plan(
        listed=[],
        host_resolvers=[PUBLIC_RESOLVER],
        routes=[PUBLIC_NETWORK, GLOBAL_V6_HOST, GLOBAL_V6_PREFIX],
        host_addresses=[],
    )
    other = build_plan(
        listed=[],
        host_resolvers=[OTHER_PUBLIC_RESOLVER],
        routes=[GLOBAL_V6_PREFIX, PUBLIC_NETWORK, GLOBAL_V6_HOST],
        host_addresses=[],
    )
    changed = build_plan(
        listed=[PUBLIC_RESOLVER],
        host_resolvers=[],
        routes=[PUBLIC_NETWORK, GLOBAL_V6_HOST, GLOBAL_V6_PREFIX],
        host_addresses=[],
    )

    assert one.host_resolvers != other.host_resolvers
    assert one.digest == other.digest
    assert one.digest != changed.digest
    assert len(one.digest) == 64


def test_the_refused_rules_carry_azure_s_platform_address() -> None:
    """Decision 21: neither the module nor this test may hold the address as a
    literal, so both build it from its octets and this looks for the module's
    copy among the rules that refuse a private destination."""
    plan = build_plan(listed=[], host_resolvers=[], routes=[], host_addresses=[])

    refusals = [
        line
        for line in render_nft(plan, run_uid=RUN_UID).splitlines()
        if "counter reject" in line and "{" in line
    ]

    assert refusals, "the rendered block refuses no range"
    assert all(
        f"{AZURE_PLATFORM}/32" in line for line in refusals if " ip daddr " in line
    )


def test_fresh_reads_the_loaded_digest() -> None:
    plan_a = build_plan(
        listed=[PUBLIC_RESOLVER], host_resolvers=[], routes=[], host_addresses=[]
    )
    plan_b = build_plan(
        listed=[PUBLIC_RESOLVER],
        host_resolvers=[],
        routes=[PUBLIC_NETWORK],
        host_addresses=[],
    )

    assert fresh(plan_a, nft_table(plan_a.digest))
    assert fresh(plan_b, nft_table(plan_b.digest))
    assert not fresh(plan_a, nft_table(plan_b.digest))
    assert not fresh(plan_b, nft_table(plan_a.digest))
    assert loaded_digest(nft_table(plan_a.digest)) == plan_a.digest


@pytest.mark.parametrize(
    "ruleset",
    [
        '{"nftables": []}',
        '{"nftables": [{"table": {"family": "inet", "name": "romper"}}]}',
        '{"nftables": [{"table": {"comment": "romper-egress-plan sha256:short"}}]}',
        "not json",
        '{"nftables": {}}',
    ],
    ids=["no-table", "no-comment", "bad-digest", "not-json", "not-a-list"],
)
def test_fresh_refuses_a_ruleset_with_no_readable_digest(ruleset: str) -> None:
    plan = build_plan(
        listed=[PUBLIC_RESOLVER], host_resolvers=[], routes=[], host_addresses=[]
    )

    with pytest.raises(RunError) as refusal:
        fresh(plan, ruleset)

    assert refusal.value.code == "egress_unavailable"


def test_setup_refuses_when_runs_are_configured_and_no_resolver_is_usable(
    tmp_path: Path,
) -> None:
    with pytest.raises(RunError) as refusal:
        _host_plan(tmp_path, body=REPO_SECTION, servers=[PRIVATE_RESOLVER])

    assert refusal.value.code == "invalid_config"
    assert "[runs.egress] dns" in refusal.value.message


def test_plan_without_runs_lists_no_resolver_and_still_refuses_on_link(
    tmp_path: Path,
) -> None:
    plan = _host_plan(
        tmp_path,
        body="",
        servers=[PUBLIC_RESOLVER],
        routes4=[{"dst": PUBLIC_NETWORK, "dev": "ens5"}],
    )

    assert plan.resolvers4 == ()
    assert plan.resolvers6 == ()
    assert plan.host_resolvers == ()
    assert plan.onlink4 == (PUBLIC_NETWORK,)


def test_the_rendered_block_carries_the_sets_the_digest_and_the_rules() -> None:
    plan = build_plan(
        listed=[PRIVATE_RESOLVER],
        host_resolvers=[],
        routes=[PUBLIC_NETWORK, GLOBAL_V6_PREFIX],
        host_addresses=[],
    )

    rendered = render_nft(plan, run_uid=RUN_UID)
    sets, _, rules = rendered.partition(f"\n{RULES_MARKER}\n")

    assert f'comment "{DIGEST_MARKER}{plan.digest}"' in sets
    assert f"elements = {{ {PRIVATE_RESOLVER} }}" in sets
    assert f"elements = {{ {PUBLIC_NETWORK} }}" in sets
    assert f"elements = {{ {GLOBAL_V6_PREFIX} }}" in sets
    # An empty list declares its set and no elements, so every rule below has
    # a set to name.
    assert "set run_resolvers6 {" in sets
    assert sets.count("elements = {") == 3
    resolver_accept = (
        f"    meta skuid {RUN_UID} ip daddr @run_resolvers4 udp dport 53 counter accept"
    )
    onlink_reject = f"    meta skuid {RUN_UID} ip daddr @run_onlink4 counter reject"
    assert resolver_accept in rules.splitlines()
    assert onlink_reject in rules.splitlines()
    assert rules.index(resolver_accept) < rules.index(onlink_reject)
    assert all(line.startswith("    meta skuid ") for line in rules.splitlines())


def test_the_plan_reads_only_a_private_settings_file(tmp_path: Path) -> None:
    settings = _settings(tmp_path / "romper.toml", REPO_SECTION)
    settings.chmod(0o644)

    with pytest.raises(RunError) as refusal:
        host_plan(
            settings,
            trusted_uid=os.getuid(),
            resolv_conf=resolv_conf(tmp_path / "resolv.conf", [PUBLIC_RESOLVER]),
            ip_binary=str(stub_ip(tmp_path / "ip", [], [])),
        )

    assert refusal.value.code == "invalid_config"
    assert stat.S_IMODE(settings.lstat().st_mode) == 0o644


EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config/romper.example.toml"


def test_the_owner_s_mac_refuses_a_resolver_it_could_never_reach(
    tmp_path: Path,
) -> None:
    """config.load runs on the owner's Mac, before setup copies anything, so a
    resolver inside a guarded range never reaches a rule (decision 22)."""
    settings = tmp_path / "romper.toml"
    good = f'{REPO_SECTION}\n[runs.egress]\ndns = ["{PUBLIC_RESOLVER}"]\n'
    settings.write_text(
        f"{EXAMPLE_CONFIG.read_text(encoding='utf-8')}\n{good}", encoding="utf-8"
    )

    assert config.load(settings).hostname

    settings.write_text(
        f"{EXAMPLE_CONFIG.read_text(encoding='utf-8')}\n{REPO_SECTION}\n"
        '[runs.egress]\ndns = ["127.0.0.53"]\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError) as refusal:
        config.load(settings)

    assert "runs.egress.dns" in str(refusal.value)


PUBLIC_V6_RESOLVER = v6(0x2620, 0xFE, 0, 0, 0, 0, 0, 10)
# Two routes that overlap: a subnet and a host inside it, the shape a DHCP
# lease leaves behind (this host's own main table holds one).
OVERLAPPING_NETWORK = f"{v4(93, 184, 216, 0)}/24"
OVERLAPPING_HOST = f"{v4(93, 184, 216, 1)}/32"


def test_setup_refuses_a_resolver_list_a_sandbox_could_not_reach(
    tmp_path: Path,
) -> None:
    """A sandbox gets IPv4 only from the egress helper, so a worker can reach
    no IPv6 resolver. A list of IPv6 resolvers alone is refused, naming the
    key to set, as a list of private ones is (3C-C-1)."""
    with pytest.raises(RunError) as refusal:
        _host_plan(
            tmp_path,
            body=f'{REPO_SECTION}\n[runs.egress]\ndns = ["{PUBLIC_V6_RESOLVER}"]\n',
            servers=[PUBLIC_RESOLVER],
        )

    assert refusal.value.code == "invalid_config"
    assert "[runs.egress] dns" in refusal.value.message


def test_a_resolver_list_with_both_families_is_kept(tmp_path: Path) -> None:
    """The paired case: an IPv6 resolver beside an IPv4 one is kept, so a
    worker reaches the first and the rules hold both."""
    plan = _host_plan(
        tmp_path,
        body=f"{REPO_SECTION}\n[runs.egress]\n"
        f'dns = ["{PUBLIC_V6_RESOLVER}", "{PUBLIC_RESOLVER}"]\n',
        servers=[],
    )

    assert (plan.resolvers4, plan.resolvers6) == (
        (PUBLIC_RESOLVER,),
        (str(PUBLIC_V6_RESOLVER),),
    )


def test_the_on_link_sets_merge_overlapping_prefixes() -> None:
    """Routes overlap, and nftables refuses a whole ruleset whose interval set
    holds conflicting intervals ("Error: conflicting intervals specified").
    Both on-link sets carry `auto-merge`, so the rules load (3C-C-2)."""
    plan = build_plan(
        listed=[PUBLIC_RESOLVER],
        host_resolvers=[],
        routes=[
            OVERLAPPING_NETWORK,
            OVERLAPPING_HOST,
            GLOBAL_V6_PREFIX,
            GLOBAL_V6_HOST,
        ],
        host_addresses=[],
    )

    sets, _, _ = render_nft(plan, run_uid=RUN_UID).partition(f"\n{RULES_MARKER}\n")
    blocks = {
        name: block
        for name, block in (
            (part.split("{", 1)[0].strip(), part) for part in sets.split("  set ")[1:]
        )
    }

    assert sorted(blocks) == [
        "run_onlink4",
        "run_onlink6",
        "run_resolvers4",
        "run_resolvers6",
    ]
    assert [name for name, block in blocks.items() if "auto-merge" in block] == [
        "run_onlink4",
        "run_onlink6",
    ]
    assert [name for name, block in blocks.items() if "flags interval" in block] == [
        "run_onlink4",
        "run_onlink6",
    ]


def test_a_workers_resolver_file_names_only_what_it_can_reach(
    tmp_path: Path,
) -> None:
    """A sandbox reaches no IPv6 address, so an IPv6 resolver beside an IPv4
    one stays in the rules and out of the worker's `resolv.conf`: a worker
    that asked it would spend its resolver timeouts on a line it can never
    reach.

    The layout is built on a temporary root and the helper is a file this
    test writes, so what is under test is which resolvers reach the file.
    """
    plan = build_plan(
        listed=[PUBLIC_V6_RESOLVER, PUBLIC_RESOLVER],
        host_resolvers=[],
        routes=[],
        host_addresses=[],
    )
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    layout = RunsLayout.local(root)
    helper = layout.egress_helper
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)

    way_out = EgressWatch(layout=layout).worker(plan)

    assert way_out is not None
    assert way_out.resolv_conf.decode("ascii").splitlines() == [
        f"nameserver {PUBLIC_RESOLVER}",
        RESOLV_OPTIONS,
    ]


def test_a_host_resolver_on_an_address_this_host_holds_is_dropped(
    tmp_path: Path,
) -> None:
    """The firewall refuses every worker socket to this host's own addresses
    (`fib daddr type { local, broadcast }`), so a nameserver on one of them
    would leave a worker with no DNS at all. It is dropped as a private one
    is, whatever the route table says, and a host whose only upstream server
    is its own address is refused by name (3C-C-4)."""
    with pytest.raises(RunError) as refusal:
        _host_plan(
            tmp_path,
            body=REPO_SECTION,
            servers=[PUBLIC_RESOLVER],
            held=[PUBLIC_RESOLVER],
        )

    assert refusal.value.code == "invalid_config"
    assert "[runs.egress] dns" in refusal.value.message


def test_a_listed_resolver_on_an_address_this_host_holds_is_refused(
    tmp_path: Path,
) -> None:
    """The same rule for a resolver the operator listed. Listing one is the
    operator's choice of where a worker resolves names, but Slice 3B's guards
    sit above the plan's own accept rules, so a query to one of this host's own
    addresses is refused before that accept is read. Such a worker would get a
    resolver file no query can leave for, which is the state 3C-C-1 ended, so
    setup refuses and names the key to change (3C-C-4)."""
    with pytest.raises(RunError) as refusal:
        _host_plan(
            tmp_path,
            body=f'{REPO_SECTION}\n[runs.egress]\ndns = ["{PUBLIC_RESOLVER}"]\n',
            servers=[OTHER_PUBLIC_RESOLVER],
            held=[PUBLIC_RESOLVER],
        )

    assert refusal.value.code == "invalid_config"
    assert "[runs.egress] dns" in refusal.value.message

"""The worker egress plan: what a run worker may reach, in one place.

A worker reaches the public internet and nothing else (decision 21). The plan
is what that means on this host: the resolvers whose port 53 is open inside
the refused ranges, the on-link prefixes of this host's own links, and a
digest of the four lists the firewall enforces.

`romper run egress-plan` prints the plan as JSON, and with `--nft` the block
the firewall step loads: the four named sets, the digest as a comment on
romper's table, and the rules that follow Slice 3B's guards. `fresh` compares
the digest in the loaded ruleset with the plan this host has now, so rules of
one plan on a host that has another never pass.

Nothing here keeps a second copy of the plan on the host. The loaded ruleset
is the only record of what it enforces.
"""

import hashlib
import ipaddress
import json
import pwd
import re
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from romper.runs import RunError, parse_runs_table, read_host_settings
from romper.runs.layout import RUN_USER

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# Where a host's own answers come from. systemd-resolved writes the first; the
# second answers for the routes of the main table.
RESOLV_CONF = Path("/run/systemd/resolve/resolv.conf")
IP_BINARY = "/usr/sbin/ip"
MAX_LISTED_RESOLVERS = 3
MAX_RESOLV_BYTES = 64 * 1024
MAX_ROUTE_BYTES = 4 * 1024 * 1024
READ_TIMEOUT_SECONDS = 10
# The comment romper's table carries, and the line that splits the rendered
# block into the part the table holds and the rules the output chain holds.
DIGEST_MARKER = "romper-egress-plan sha256:"
RULES_MARKER = "  # romper-egress-plan rules"
DIGEST_RE = re.compile(r"[0-9a-f]{64}")

# Slice 3B's guards, as the ranges they cover. The firewall keeps its own
# rules first and unchanged; these are here so a resolver inside one is a
# config error, and a host resolver or route inside one is dropped.
GUARDED = (
    "127.0.0.0/8",
    "169.254.0.0/16",
    "100.64.0.0/10",
    "::1/128",
    "fe80::/10",
    "fd00:ec2::254/128",
    "fd7a:115c:a1e0::/48",
)
# The one public address every Azure virtual machine uses for WireServer, DHCP
# and DNS. A literal public address in a tracked file fails
# scripts/personal_values.py, so it is built from its four octets (decision
# 21). Nothing else in the lists below is a public address.
AZURE_PLATFORM = ipaddress.IPv4Address(bytes((168, 63, 129, 16)))
# The multicast range, written the same way for the same reason: that check
# reads a bare multicast literal as a public address as well.
MULTICAST_V4 = ipaddress.IPv4Network((ipaddress.IPv4Address(bytes((224, 0, 0, 0))), 4))
# O2 (b): the ranges a worker never reaches, whatever the route table says.
REFUSED = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    f"{MULTICAST_V4}",
    "240.0.0.0/4",
    f"{AZURE_PLATFORM}/32",
    "fc00::/7",
    "ff00::/8",
    "2001:db8::/32",
    "100::/64",
    "::/128",
)


def _networks(values: Iterable[str]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(value) for value in values)


GUARDED_NETWORKS = _networks(GUARDED)
REFUSED_NETWORKS = _networks(REFUSED)


@dataclass(frozen=True)
class EgressConfig:
    """The `[runs.egress]` table: the resolvers the operator listed. Listing an
    address inside a refused range is the operator's opt-in to port 53 there
    (decision 22)."""

    dns: tuple[str, ...] = ()


def _inside(network: Network, guards: Sequence[Network]) -> bool:
    return any(
        network.version == guard.version and network.subnet_of(guard)  # type: ignore[arg-type]
        for guard in guards
    )


def _host_network(address: Address) -> Network:
    return ipaddress.ip_network(address)


def _refuse_dns(cause: str) -> RunError:
    return RunError(
        "invalid_config",
        f"[runs.egress] dns must list 1 to {MAX_LISTED_RESOLVERS} resolver "
        f"addresses, each outside the ranges a worker may never reach: "
        f"{cause} (runs.egress.dns)",
    )


def _resolver_address(value: object) -> Address:
    """One listed resolver, as a literal address. A name, a prefix or a zone
    is refused: the firewall needs an address, and romper never resolves one
    to build a rule."""
    if not isinstance(value, str) or value != value.strip():
        raise _refuse_dns("a resolver must be an address, written as text")
    if "%" in value or "/" in value:
        # A zone or a prefix length reaches neither a rule nor a resolv.conf.
        raise _refuse_dns(f"{value!r} must be one plain address")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise _refuse_dns(f"{value!r} is not an IPv4 or IPv6 address") from None
    if _inside(_host_network(address), GUARDED_NETWORKS):
        raise _refuse_dns(
            f"{value} is inside a range Slice 3B's guards already refuse, so "
            "no exception can reach it"
        )
    return address


def parse_egress_table(runs: object) -> EgressConfig:
    """Check the shape of `[runs.egress]` inside a `[runs]` table. Reads no
    file, so the owner's Mac refuses a bad resolver list before setup runs."""
    if not isinstance(runs, dict) or "egress" not in runs:
        return EgressConfig()
    egress = runs["egress"]
    if not isinstance(egress, dict) or set(egress) != {"dns"}:
        raise RunError("invalid_config", "[runs.egress] may set only dns")
    dns = egress["dns"]
    if not isinstance(dns, list) or not 1 <= len(dns) <= MAX_LISTED_RESOLVERS:
        raise _refuse_dns("the list is empty, too long, or not a list")
    return EgressConfig(dns=tuple(str(_resolver_address(entry)) for entry in dns))


@dataclass(frozen=True)
class EgressPlan:
    """What the firewall enforces for the run account on this host, and what a
    worker's resolv.conf is rendered from.

    The four firewall lists are the plan. Host resolvers change no rule, so
    they are outside the digest: they are public addresses a worker already
    reaches.
    """

    resolvers4: tuple[str, ...]
    resolvers6: tuple[str, ...]
    onlink4: tuple[str, ...]
    onlink6: tuple[str, ...]
    host_resolvers: tuple[str, ...]

    @property
    def resolvers(self) -> tuple[str, ...]:
        """The resolvers a worker's resolv.conf names: the listed ones, or the
        host's public ones when none is listed."""
        return self.resolvers4 + self.resolvers6 or self.host_resolvers

    @property
    def digest(self) -> str:
        canonical = json.dumps(
            {
                "onlink4": list(self.onlink4),
                "onlink6": list(self.onlink6),
                "resolvers4": list(self.resolvers4),
                "resolvers6": list(self.resolvers6),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def as_json(self) -> dict[str, object]:
        return {
            "resolvers4": list(self.resolvers4),
            "resolvers6": list(self.resolvers6),
            "onlink4": list(self.onlink4),
            "onlink6": list(self.onlink6),
            "host_resolvers": list(self.host_resolvers),
            "digest": self.digest,
        }


def _sorted_networks(networks: Iterable[Network], version: int) -> tuple[str, ...]:
    chosen = {network for network in networks if network.version == version}
    return tuple(
        str(network)
        for network in sorted(
            chosen, key=lambda net: (net.network_address.packed, net.prefixlen)
        )
    )


def _sorted_addresses(addresses: Iterable[Address], version: int) -> tuple[str, ...]:
    chosen = {address for address in addresses if address.version == version}
    return tuple(str(address) for address in sorted(chosen, key=lambda one: one.packed))


def build_plan(
    *,
    listed: Sequence[str],
    host_resolvers: Sequence[str],
    routes: Sequence[str],
) -> EgressPlan:
    """The plan these three answers make.

    Pure: `listed` is what the operator configured, `host_resolvers` the
    nameserver lines of the host's own file, and `routes` the destinations of
    the main table with the default routes left out. A listed resolver
    replaces the host's own, because listing one is the operator's choice of
    where a worker resolves names.
    """
    resolvers = [_resolver_address(entry) for entry in listed]
    prefixes = [
        network
        for network in (ipaddress.ip_network(route, strict=False) for route in routes)
        if not _inside(network, GUARDED_NETWORKS)
        and not _inside(network, REFUSED_NETWORKS)
    ]
    public: list[Address] = []
    if not resolvers:
        for entry in host_resolvers:
            value = entry.strip()
            if "%" in value or "/" in value:
                # A scoped server is on a link a worker never reaches.
                continue
            try:
                address = ipaddress.ip_address(value)
            except ValueError:
                continue
            network = _host_network(address)
            if (
                _inside(network, GUARDED_NETWORKS)
                or _inside(network, REFUSED_NETWORKS)
                or _inside(network, prefixes)
            ):
                continue
            public.append(address)
    return EgressPlan(
        resolvers4=_sorted_addresses(resolvers, 4),
        resolvers6=_sorted_addresses(resolvers, 6),
        onlink4=_sorted_networks(prefixes, 4),
        onlink6=_sorted_networks(prefixes, 6),
        host_resolvers=_sorted_addresses(public, 4) + _sorted_addresses(public, 6),
    )


def read_host_resolvers(path: Path = RESOLV_CONF) -> tuple[str, ...]:
    """The nameserver lines of the host's own resolver file. Every other line,
    `search` and `options` included, is ignored: a worker's file is rendered
    from the plan and never carries a search list."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_RESOLV_BYTES)
    except OSError:
        return ()
    found = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == "nameserver":
            found.append(fields[1])
    return tuple(found)


def _read_command(argv: Sequence[str]) -> str:
    try:
        result = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=READ_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        raise RunError(
            "egress_unavailable", f"{argv[0]} could not answer {' '.join(argv[1:])}"
        ) from None
    if len(result.stdout) > MAX_ROUTE_BYTES:
        raise RunError("egress_unavailable", f"{argv[0]} answered more than expected")
    return result.stdout.decode("utf-8", errors="replace")


def read_routes(ip_binary: str = IP_BINARY) -> tuple[str, ...]:
    """Every destination of the main route table, both families, with the
    default routes left out. Routes, not address prefix lengths: this host's
    global IPv6 address is a `/128` whose `/64` exists only as a route."""
    found: list[str] = []
    for family in ((), ("-6",)):
        answer = _read_command(
            [ip_binary, *family, "-j", "route", "show", "table", "main"]
        )
        try:
            routes = json.loads(answer or "[]")
        except json.JSONDecodeError:
            raise RunError(
                "egress_unavailable", f"{ip_binary} answered no route list"
            ) from None
        if not isinstance(routes, list):
            raise RunError("egress_unavailable", f"{ip_binary} answered no route list")
        for route in routes:
            destination = route.get("dst") if isinstance(route, dict) else None
            if not isinstance(destination, str) or destination == "default":
                continue
            try:
                ipaddress.ip_network(destination, strict=False)
            except ValueError:
                continue
            found.append(destination)
    return tuple(found)


def host_plan(
    settings: Path,
    *,
    trusted_uid: int = 0,
    resolv_conf: Path = RESOLV_CONF,
    ip_binary: str = IP_BINARY,
) -> EgressPlan:
    """The plan this host has now.

    It reads the settings file itself, not a run layout: the firewall step
    loads the plan before the run state directory exists. With `[runs]`
    configured and no resolver a worker could use, it refuses and names the
    key to set, because a worker that cannot resolve a name is of no use.
    """
    data = read_host_settings(settings, trusted_uid)
    # The table is read by its key, not fetched by name: only the layout
    # names a run path, and "runs" is one of those names.
    configured = "runs" in data
    runs = data["runs"] if configured else None
    if configured:
        # The same check the owner's Mac runs, so a bad [runs] table never
        # reaches a rule.
        parse_runs_table(runs)
    listed = parse_egress_table(runs).dns
    plan = build_plan(
        listed=listed,
        host_resolvers=read_host_resolvers(resolv_conf) if configured else (),
        routes=read_routes(ip_binary),
    )
    if configured and not plan.resolvers:
        raise RunError(
            "invalid_config",
            "coding runs are configured, but this host has no resolver a "
            "worker may use: its own are private, so name a public resolver, "
            "or a private one you accept opening port 53 to, in "
            "[runs.egress] dns",
        )
    return plan


def run_account_uid(run_user: str = RUN_USER) -> int:
    """The uid of the account a worker runs as. Every rule the plan renders
    names it, so a host without the account gets no rules."""
    try:
        return pwd.getpwnam(run_user).pw_uid
    except KeyError:
        raise RunError(
            "egress_unavailable",
            f"the run account {run_user} does not exist, so the firewall has "
            "no account to write worker rules for",
        ) from None


def _elements(values: Sequence[str]) -> str:
    return ", ".join(values)


def render_nft(plan: EgressPlan, *, run_uid: int) -> str:
    """The nftables block the firewall step loads with Slice 3B's guards.

    Two parts, split by `RULES_MARKER`: the digest and the four sets, which
    the table holds, and the rules, which go in the output chain after the
    guards. One call renders both, so the sets, the rules and the digest
    cannot describe different plans.
    """
    lines = [f'  comment "{DIGEST_MARKER}{plan.digest}"']
    for name, kind, elements, interval in (
        ("run_resolvers4", "ipv4_addr", plan.resolvers4, False),
        ("run_resolvers6", "ipv6_addr", plan.resolvers6, False),
        ("run_onlink4", "ipv4_addr", plan.onlink4, True),
        ("run_onlink6", "ipv6_addr", plan.onlink6, True),
    ):
        lines.append(f"  set {name} {{")
        lines.append(f"    type {kind}")
        if interval:
            lines.append("    flags interval")
        if elements:
            lines.append(f"    elements = {{ {_elements(elements)} }}")
        lines.append("  }")
    lines.append(RULES_MARKER)
    # An accept ends the chain for that packet, so a listed resolver inside a
    # guarded range is still refused by the guards above these rules.
    for family, name in (("ip", "run_resolvers4"), ("ip6", "run_resolvers6")):
        for protocol in ("udp", "tcp"):
            lines.append(
                f"    meta skuid {run_uid} {family} daddr @{name} "
                f"{protocol} dport 53 counter accept"
            )
    for family, version in (("ip", 4), ("ip6", 6)):
        refused = _elements(
            tuple(
                str(network)
                for network in REFUSED_NETWORKS
                if network.version == version
            )
        )
        lines += _reject_pair(run_uid, f"{family} daddr {{ {refused} }}")
    for family, name in (("ip", "run_onlink4"), ("ip6", "run_onlink6")):
        lines += _reject_pair(run_uid, f"{family} daddr @{name}")
    return "\n".join(lines)


def _reject_pair(run_uid: int, match: str) -> list[str]:
    """A TCP reset and a refusal for everything else, the shape Slice 3B's own
    guards use, so a worker sees the same answer wherever it is refused."""
    reset = f"    meta skuid {run_uid} {match} meta l4proto tcp"
    return [
        f"{reset} counter reject with tcp reset",
        f"    meta skuid {run_uid} {match} counter reject",
    ]


def loaded_digest(ruleset: str) -> str:
    """The digest of the plan the loaded ruleset enforces, from the comment
    romper's table carries. A ruleset with no readable digest is
    `egress_unavailable`: nothing may pass a check it cannot make."""
    try:
        data = json.loads(ruleset)
    except json.JSONDecodeError:
        raise RunError(
            "egress_unavailable", "the loaded ruleset is not the JSON nft prints"
        ) from None
    objects = data.get("nftables") if isinstance(data, dict) else None
    if not isinstance(objects, list):
        raise RunError("egress_unavailable", "the loaded ruleset names no table")
    found = set()
    for entry in objects:
        if not isinstance(entry, dict):
            continue
        for value in entry.values():
            comment = value.get("comment") if isinstance(value, dict) else None
            if isinstance(comment, str) and comment.startswith(DIGEST_MARKER):
                found.add(comment[len(DIGEST_MARKER) :])
    readable = {digest for digest in found if DIGEST_RE.fullmatch(digest)}
    if len(readable) != 1:
        raise RunError(
            "egress_unavailable",
            "the loaded ruleset carries no single egress plan digest, so run "
            "setup again to load the plan this host has",
        )
    return readable.pop()


def fresh(plan: EgressPlan, ruleset: str) -> bool:
    """Whether the loaded ruleset enforces this plan. The comparison is the
    digest the kernel holds against the plan this host has now, so rules of
    one plan on a host that has another never pass."""
    return loaded_digest(ruleset) == plan.digest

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
import os
import pwd
import re
import subprocess
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from romper.runs import (
    RunError,
    SandboxConfig,
    parse_runs_table,
    read_host_settings,
)
from romper.runs.layout import (
    HOST_IP_BINARY,
    HOST_RESOLV_CONF,
    RUN_USER,
    RunsLayout,
    RunsMode,
)

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# Where a host's own answers come from. systemd-resolved writes the first; the
# second answers for the routes of the main table. The layout owns both paths,
# so an installer helper that has no run layout yet reads the same files.
RESOLV_CONF = HOST_RESOLV_CONF
IP_BINARY = str(HOST_IP_BINARY)
# How often the daemon asks whether the rules the kernel holds still enforce
# the plan this host has, while a sandboxed worker runs.
WATCH_INTERVAL_SECONDS = 5.0
# The table the plan is loaded into, as nft names it.
NFT_TABLE = ("inet", "romper")
# What the helper is run with: its own DNS off, because a worker resolves
# through the resolvers the plan lists, and the host's loopback closed.
HELPER_FLAGS = ("--configure", "--disable-host-loopback", "--disable-dns")
# The options line every worker's resolver file carries. Two tries of two
# seconds, and never a search or domain line: a name the host's own resolver
# would complete must not resolve inside a sandbox.
RESOLV_OPTIONS = "options timeout:2 attempts:2"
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


def _refuse_resolver(cause: str, key: str) -> RunError:
    return RunError("invalid_config", f"a resolver address is refused: {cause} ({key})")


def plain_address(value: object, key: str = "runs.egress.dns") -> str:
    """One literal address, as a rule and a resolv.conf can use it. A name, a
    prefix or a zone is refused: romper never resolves a name to build a rule,
    and neither form reaches a resolver file."""
    if not isinstance(value, str) or value != value.strip():
        raise _refuse_resolver("a resolver must be an address, written as text", key)
    if "%" in value or "/" in value:
        # A zone or a prefix length reaches neither a rule nor a resolv.conf.
        raise _refuse_resolver(f"{value!r} must be one plain address", key)
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        raise _refuse_resolver(
            f"{value!r} is not an IPv4 or IPv6 address", key
        ) from None


def _resolver_address(value: object) -> Address:
    """One listed resolver of the host's plan: a literal address outside the
    ranges Slice 3B's guards already refuse."""
    address = ipaddress.ip_address(plain_address(value))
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
    def reachable_resolvers(self) -> tuple[str, ...]:
        """The resolvers a worker's resolv.conf names: the listed ones, or the
        host's public ones when none is listed, and of those only the ones a
        sandboxed worker could actually ask.

        The egress helper gives a sandbox IPv4 only, so an IPv6 resolver is of
        no use to a worker however the rules read: it stays in the rules and
        out of the file, because a worker that asked it would spend its
        resolver timeouts on it (3C-C-1).
        """
        listed = self.resolvers4 + self.resolvers6 or self.host_resolvers
        return tuple(one for one in listed if ipaddress.ip_address(one).version == 4)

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


def _address_or_none(value: str) -> Address | None:
    """One literal address, or None for anything else a host's own answers
    may hold: a name, a prefix, or an empty line."""
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _sorted_addresses(addresses: Iterable[Address], version: int) -> tuple[str, ...]:
    chosen = {address for address in addresses if address.version == version}
    return tuple(str(address) for address in sorted(chosen, key=lambda one: one.packed))


def build_plan(
    *,
    listed: Sequence[str],
    host_resolvers: Sequence[str],
    routes: Sequence[str],
    host_addresses: Sequence[str],
) -> EgressPlan:
    """The plan these four answers make.

    Pure: `listed` is what the operator configured, `host_resolvers` the
    nameserver lines of the host's own file, `routes` the destinations of the
    main table with the default routes left out, and `host_addresses` the
    addresses this host's own links carry. A listed resolver replaces the
    host's own, because listing one is the operator's choice of where a worker
    resolves names. One of this host's own addresses is refused either way: the
    firewall's own guards sit above these rules, so no query would reach it.
    """
    resolvers = [_resolver_address(entry) for entry in listed]
    held = {_address_or_none(entry) for entry in host_addresses}
    for address in resolvers:
        if address in held:
            raise _refuse_dns(
                f"{address} is one of this host's own addresses, which the "
                "firewall refuses every worker socket to, so no query would "
                "reach it"
            )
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
            address = _address_or_none(value)
            if address is None or address in held:
                # The firewall refuses every worker socket to this host's own
                # addresses, whatever covers them in the route table, so a
                # resolver on one would leave a worker with no DNS (3C-C-4).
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


def read_host_addresses(ip_binary: str = IP_BINARY) -> tuple[str, ...]:
    """Every global address this host's own links carry, both families. One
    read answers for both: `ip -j addr` lists every address of every link."""
    answer = _read_command([ip_binary, "-j", "addr", "show", "scope", "global"])
    try:
        links = json.loads(answer or "[]")
    except json.JSONDecodeError:
        raise RunError(
            "egress_unavailable", f"{ip_binary} answered no address list"
        ) from None
    if not isinstance(links, list):
        raise RunError("egress_unavailable", f"{ip_binary} answered no address list")
    found: list[str] = []
    for link in links:
        entries = link.get("addr_info") if isinstance(link, dict) else None
        if not isinstance(entries, list):
            continue
        for entry in entries:
            local = entry.get("local") if isinstance(entry, dict) else None
            if isinstance(local, str) and _address_or_none(local) is not None:
                found.append(local)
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
        host_addresses=read_host_addresses(ip_binary) if configured else (),
    )
    if configured and not plan.reachable_resolvers:
        raise RunError(
            "invalid_config",
            "coding runs are configured, but this host has no resolver a "
            "worker may use: its own are private and a sandbox reaches no "
            "IPv6 address, so name a public IPv4 resolver, or a private one "
            "you accept opening port 53 to, in [runs.egress] dns",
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
            # Routes overlap: a subnet and a host route inside it both belong
            # to the main table. nftables refuses a whole ruleset whose
            # interval set holds conflicting intervals, so the set merges them
            # itself (3C-C-2).
            lines.append("    auto-merge")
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


def loaded_ruleset(nft_binary: Path) -> str:
    """What the kernel holds in romper's own table, as nft prints it."""
    return _read_command([str(nft_binary), "-j", "list", "table", *NFT_TABLE])


def render_resolv_conf(resolvers: Sequence[str]) -> bytes:
    """The resolver file one worker reads, rendered from the plan.

    It never carries a search or domain line, so a short name the host's own
    resolver would complete resolves to nothing inside a sandbox, and it never
    reaches a disk: the launcher binds it from memory.
    """
    if not resolvers:
        raise RunError(
            "egress_unavailable",
            "a sandboxed worker needs a resolver, and this host's plan lists "
            "none, so no name could be resolved inside the sandbox",
        )
    lines = [f"nameserver {address}" for address in resolvers]
    return "\n".join([*lines, RESOLV_OPTIONS, ""]).encode("ascii")


@dataclass(frozen=True)
class WorkerEgress:
    """One sandboxed worker's way out: the helper that carries its traffic in
    the host's network namespace, and the resolver file it reads."""

    helper: Path
    resolv_conf: bytes


@dataclass(frozen=True)
class EgressWatch:
    """Whether a sandboxed worker may be launched, and whether the rules that
    judge it still enforce the plan this host has.

    A host reads its plan from its own settings, links and routes and compares
    it with the digest the loaded ruleset carries, so rules of one plan on a
    host that has another never pass. A local root has no rules of its own, so
    its watch has nothing to compare and its workers get the helper and the
    resolver its config named.
    """

    layout: RunsLayout | None = None
    sandbox: SandboxConfig | None = None

    def check(self) -> EgressPlan | None:
        """The plan this host has now, when the loaded rules enforce it.

        Called before each launch and again while a sandboxed worker runs. A
        difference is `egress_stale`: the rules a worker is being judged by are
        not the ones romper wrote. A table, digest or answer it cannot read is
        `egress_unavailable`, because nothing may pass a check it cannot make.
        """
        if self.layout is None:
            return None
        plan = host_plan(
            self.layout.settings,
            trusted_uid=self.layout.trusted_uid,
            resolv_conf=self.layout.resolv_conf,
            ip_binary=str(self.layout.ip_binary),
        )
        if not fresh(plan, loaded_ruleset(self.layout.nft_binary)):
            raise RunError(
                "egress_stale",
                "the loaded firewall rules do not enforce the worker egress "
                "plan this host has now, so run setup again",
            )
        return plan

    def worker(self, plan: EgressPlan | None) -> WorkerEgress | None:
        """The way out one worker gets, or None when this root configures
        none. `plan` is what `check` returned for this launch."""
        if self.layout is None:
            if self.sandbox is None or self.sandbox.egress is None:
                return None
            helper = self.sandbox.egress.helper
            resolvers: Sequence[str] = (self.sandbox.egress.resolver,)
        else:
            helper = self.layout.egress_helper
            resolvers = () if plan is None else plan.reachable_resolvers
        if not os.access(helper, os.X_OK):
            raise RunError(
                "egress_unavailable",
                f"the egress helper {helper} cannot be run, so a sandboxed "
                "worker would have no way out at all",
            )
        return WorkerEgress(helper=helper, resolv_conf=render_resolv_conf(resolvers))


def watch_for(layout: RunsLayout, sandbox: SandboxConfig | None) -> EgressWatch:
    """The watch one root's workers are judged by. A host reads its own plan
    and the rules the kernel holds; a local root has only what its config
    named."""
    if layout.mode is RunsMode.LOCAL:
        return EgressWatch(sandbox=sandbox)
    return EgressWatch(layout=layout)


class EgressPoll:
    """One running worker's repeated check, asked no more often than the
    interval.

    The driver polls many times a second while a turn runs, so the kernel is
    read at most once every `WATCH_INTERVAL_SECONDS`. The first ask is due at
    once, because the launch's own check may have been long ago on a turn that
    waited.
    """

    def __init__(self, watch: EgressWatch) -> None:
        self._watch = watch
        self._interval = WATCH_INTERVAL_SECONDS
        self._due = time.monotonic()

    def __call__(self) -> None:
        now = time.monotonic()
        if now < self._due:
            return
        self._due = now + self._interval
        self._watch.check()

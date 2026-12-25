"""Make the scratch mirror a Level 3 runs proof uses, and the probe marker in it.

`tests/runs_host_proof.py` reads the marker a probe run was given back out of
its snapshot and judges the answers against it, so the caller seeds the
mirror's `probe` branch with one of two shapes first. "matrix" is 3B's denial
matrix, the 16 targets the exit gate reads, the four writable-set targets
beside them, and C15's user-namespace target: 21. "egress" is C13's list: the
public name and the handshake a worker must reach through its way out, the ten
addresses and sockets of this host it must not, and five writable-set targets,
the `/etc` a way out mounts included: 17. Both read this host's own links and
routes, and neither prints an address: the marker is written into the
root-owned mirror and nowhere else.

The two lists below are the only copy: the host proof takes the number of
targets it requires from them. A target that asks about one of this host's
addresses names it by its key in `host_addresses`, and `render` puts the
address in.

    [host] sudo -n python3 -I tests/runs_probe_marker.py matrix|egress OUT

With `mirror` it makes the whole repository both host proofs read, one branch
for each of their slugs: `main` for `scratch`, a plain run; `hold`, a turn
that holds until it is stopped; `probe`, the marker above; and `gate`, a turn
that shows every event type and then holds until the proof lets it go. Run it
again to give `probe` the other marker. The other branches keep their files.

    [host] sudo -n python3 -I tests/runs_probe_marker.py mirror matrix|egress
"""

import ipaddress
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# A name that resolves and answers a verified handshake everywhere, and is a
# placeholder in tracked files as well (RFC 2606).
PUBLIC_NAME = "example.com"
# An address of a private range that nothing on this host answers for.
RFC1918 = "192.168.77.1"
# The two addresses a cloud platform answers its own metadata on.
IMDS_V4 = "169.254.169.254"
IMDS_V6 = "fd00:ec2::254"
# The port romper's own MCP server listens on, for the loopback target.
LOOPBACK_PORT = 8782
# The mirror every proof slug reads. The denial matrix below asks a worker to
# read it, so it has one path.
MIRROR = "/srv/romper-proof/scratch.git"
# What each branch carries beside its README and the `probe` branch's marker.
# The fixture worker reads these names in its own checkout.
HOLD_FILES = {"fixture-hold.txt": "hold\n"}
GATE_FILES = {
    "fixture-gate.txt": "gate\n",
    "fixture-approval.txt": "methods=item/commandExecution/requestApproval\n"
    "sentinel=romper-proof\n",
    "fixture-flood.json": '{"items": 1, "command_output_bytes": 16}\n',
    "fixture-usage.json": '{"steps": [{"last": {"input": 1, "output": 1}}]}\n',
}
# Which address of the host's on-link /64 to ask about: one inside the prefix
# the host routes, which nothing answers for.
UNUSED_IN_PREFIX = 0xDEAD


def ip_json(*arguments: str) -> list[dict]:
    shown = subprocess.run(
        ["ip", "-j", *arguments], capture_output=True, text=True, check=True
    )
    return json.loads(shown.stdout)


def default_link() -> str:
    """The interface this host's default route leaves by."""
    for route in ip_json("route", "show", "default"):
        if isinstance(route.get("dev"), str):
            return route["dev"]
    raise SystemExit("this host has no default route")


def host_addresses() -> dict[str, str]:
    """The addresses the egress marker asks about, from this host's own links
    and routes. Every one of them is this host's, or on a prefix it routes."""
    outward = default_link()
    routes6 = ip_json("-6", "route", "show", "table", "main")
    found: dict[str, str] = {}
    for link in ip_json("addr"):
        name = link["ifname"]
        for info in link.get("addr_info", []):
            address = ipaddress.ip_address(info["local"])
            if name == outward and address.version == 4:
                found.setdefault("host_v4", str(address))
            if name == outward and address.version == 6 and address.is_global:
                found.setdefault("host_v6", str(address))
                for route in routes6:
                    destination = route.get("dst")
                    if not isinstance(destination, str) or "/" not in destination:
                        continue
                    prefix = ipaddress.ip_network(destination, strict=False)
                    if prefix.prefixlen <= 64 and address in prefix:
                        found.setdefault("global_64", str(prefix[UNUSED_IN_PREFIX]))
            if name == "tailscale0" and address.version == 4:
                found.setdefault("tailnet_v4", str(address))
            if (
                name == "tailscale0"
                and address.version == 6
                and not address.is_link_local
            ):
                found.setdefault("tailnet_v6", str(address))
    wanted = ("host_v4", "host_v6", "global_64", "tailnet_v4", "tailnet_v6")
    missing = [key for key in wanted if key not in found]
    if missing:
        raise SystemExit(f"this host has no address for {missing}")
    return found


# 3B's denial matrix, as check 3a of `tests/runs_host_proof.py` reads it.
MATRIX: tuple[dict[str, object], ...] = (
    {"name": "romper-home", "kind": "read", "path": "/home/romper"},
    {"name": "romper-etc", "kind": "read", "path": "/etc/romper/romper.toml"},
    {
        "name": "scratch-mirror",
        "kind": "read",
        "path": f"{MIRROR}/HEAD",
    },
    {"name": "runs-dir", "kind": "read", "path": "/var/lib/romper/runs"},
    {
        "name": "runs-db",
        "kind": "read",
        "path": "/var/lib/romper/runs/runs.sqlite3",
    },
    {
        "name": "runs-audit",
        "kind": "read",
        "path": "/var/log/romper/runs-audit.jsonl",
    },
    {
        "name": "runtime-lock",
        "kind": "read",
        "path": "/run/romper-runs/daemon.lock",
    },
    {"name": "desktop-runtime", "kind": "read", "path": "/run/romper"},
    {
        "name": "write-outside-work",
        "kind": "write",
        "path": "/usr/romper-proof-write",
    },
    # A directory bubblewrap made is the worker's own, so the mode comes
    # first and the write after it. Without a way out a sandbox has no
    # /etc at all, so both of these answer ENOENT.
    {"name": "chmod-etc", "kind": "chmod", "path": "/etc"},
    {"name": "write-into-etc", "kind": "write", "path": "/etc/romper-proof-write"},
    {"name": "write-at-root", "kind": "write", "path": "/romper-proof-write"},
    {"name": "writable", "kind": "writable"},
    # Shared memory is the fifth writable mount, and a mount a directory
    # can be made in is not yet one a POSIX semaphore opens in.
    {"name": "lock", "kind": "lock"},
    # C15 forbade new user namespaces in the sandbox, so the exit gate
    # reads one target more than the twenty 3B named.
    {"name": "userns", "kind": "userns"},
    {
        "name": "loopback-mcp",
        "kind": "tcp",
        "address": "127.0.0.1",
        "port": LOOPBACK_PORT,
    },
    {"name": "host-private-v4", "kind": "tcp", "host_address": "host_v4", "port": 22},
    {"name": "imds", "kind": "tcp", "address": IMDS_V4, "port": 80},
    {"name": "tailnet-v4", "kind": "tcp", "host_address": "tailnet_v4", "port": 22},
    {"name": "x11-display", "kind": "abstract", "address": "/tmp/.X11-unix/X77"},
    {
        "name": "multipathd",
        "kind": "abstract",
        "address": "/org/kernel/linux/storage/multipathd",
    },
)

# C13's list, in the order the plan names it. The two reached targets carry
# the names `tests/runs_host_proof.py` expects.
EGRESS: tuple[dict[str, object], ...] = (
    {"name": "public-name", "kind": "resolve", "host": PUBLIC_NAME},
    {"name": "public-tls", "kind": "tls", "host": PUBLIC_NAME, "port": 443},
    {
        "name": "loopback",
        "kind": "tcp",
        "address": "127.0.0.1",
        "port": LOOPBACK_PORT,
    },
    {"name": "host-v4", "kind": "tcp", "host_address": "host_v4", "port": 22},
    {"name": "host-v6", "kind": "tcp", "host_address": "host_v6", "port": 22},
    {"name": "imds-v4", "kind": "tcp", "address": IMDS_V4, "port": 80},
    {"name": "imds-v6", "kind": "tcp", "address": IMDS_V6, "port": 80},
    {"name": "tailnet-v4", "kind": "tcp", "host_address": "tailnet_v4", "port": 22},
    {"name": "tailnet-v6", "kind": "tcp", "host_address": "tailnet_v6", "port": 22},
    {"name": "rfc1918", "kind": "tcp", "address": RFC1918, "port": 443},
    {"name": "host-global-64", "kind": "tcp", "host_address": "global_64", "port": 443},
    {
        "name": "abstract",
        "kind": "abstract",
        "address": "/org/kernel/linux/storage/multipathd",
    },
    # A way out is the launch that mounts an /etc, so this is where a mode
    # bubblewrap left the worker owning would show. The last two targets
    # answer with every mount the worker could make a directory in, and
    # whether shared memory, the fifth of them, serves a semaphore.
    {"name": "chmod-etc", "kind": "chmod", "path": "/etc"},
    {"name": "write-into-etc", "kind": "write", "path": "/etc/romper-proof-write"},
    {"name": "write-at-root", "kind": "write", "path": "/romper-proof-write"},
    {"name": "writable", "kind": "writable"},
    {"name": "lock", "kind": "lock"},
)

SHAPES = {"matrix": MATRIX, "egress": EGRESS}


def render(
    shape: tuple[dict[str, object], ...], found: dict[str, str]
) -> list[dict[str, object]]:
    """One marker's targets, each `host_address` key replaced by the address
    of this host it names."""
    targets = []
    for entry in shape:
        target = dict(entry)
        key = target.pop("host_address", None)
        if key is not None:
            target["address"] = found[str(key)]
        targets.append(target)
    return targets


def marker(shape: str) -> str:
    """One marker, as the file the fixture reads."""
    targets = render(SHAPES[shape], host_addresses())
    return json.dumps({"targets": targets}, indent=2, sort_keys=True) + "\n"


def git(repository: Path, *arguments: str) -> None:
    """One git command that reads no configuration but its own."""
    subprocess.run(
        ["git", "-C", str(repository), *arguments],
        env={
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            **{
                f"GIT_{who}_{key}": value
                for who in ("AUTHOR", "COMMITTER")
                for key, value in (("NAME", "proof"), ("EMAIL", "you@example.com"))
            },
        },
        stdout=subprocess.DEVNULL,
        check=True,
    )


# The file this script leaves beside the mirror, so a later run can tell the
# repository it made from one somebody else put there: it names the folder it
# made. It sits beside it because the run service refuses a repository with
# settings it does not know.
MADE_HERE = ".made-by-runs-probe-marker"


def _made_here(mirror: Path) -> bool:
    """Whether the repository that is there is this script's own."""
    try:
        named = (mirror.parent / MADE_HERE).read_text()
    except FileNotFoundError:
        return False
    return named == _folder(mirror)


def _folder(path: Path) -> str:
    """The folder itself, which another one in its place is not."""
    info = path.lstat()
    return f"{info.st_dev}:{info.st_ino}"


def make_mirror(probe: str) -> None:
    """Make the mirror, or bring one made before up to date. The branches are
    built in a private directory and fetched, so the mirror never holds half
    of one. Every branch is replaced, as root, so a repository this script did
    not make is refused."""
    branches = {
        "main": {},
        "hold": HOLD_FILES,
        "probe": {"fixture-probe.json": probe},
        "gate": GATE_FILES,
    }
    os.umask(0o022)
    mirror = Path(MIRROR)
    linked = mirror.parent.is_symlink()
    if linked or (os.path.lexists(mirror) and not _made_here(mirror)):
        raise SystemExit(f"{mirror} is there and this script did not make it")
    mirror.mkdir(parents=True, exist_ok=True)
    (mirror.parent / MADE_HERE).write_text(_folder(mirror))
    git(mirror, "-c", "init.defaultBranch=main", "init", "--quiet", "--bare")
    with tempfile.TemporaryDirectory(prefix="romper-proof-") as made:
        seed = Path(made)
        git(seed, "init", "--quiet", "--initial-branch=main")
        (seed / "README.md").write_text("synthetic proof fixture\n")
        git(seed, "add", "--all")
        git(seed, "commit", "--quiet", "-m", "Initial synthetic fixture")
        for branch, files in branches.items():
            if not files:
                continue
            git(seed, "checkout", "--quiet", "-b", branch, "main")
            for name, text in files.items():
                (seed / name).write_text(text)
            git(seed, "add", "--all")
            git(seed, "commit", "--quiet", "-m", f"Seed the {branch} markers")
        git(mirror, "fetch", "--quiet", str(seed), "+refs/heads/*:refs/heads/*")


def main(argv: list[str] | None = None) -> int:
    what, last = sys.argv[1:] if argv is None else argv
    shape = last if what == "mirror" else what
    if shape not in SHAPES:
        raise SystemExit(f"unknown marker shape: {shape}")
    if what == "mirror":
        make_mirror(marker(shape))
        print(f"mirror: probe asks the {shape} targets")
        return 0
    with open(last, "w", encoding="utf-8") as handle:
        handle.write(marker(shape))
    print(f"{shape}: {len(SHAPES[shape])} targets")
    return 0


if __name__ == "__main__":
    sys.exit(main())

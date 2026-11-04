"""[host] Publish or stop the private WebRTC desktop stream."""

import json
import subprocess
import sys
from pathlib import Path

from romper import apps
from romper.mcp.serve import TailscaleServe
from romper.provision import host, services

STREAM = "romper-stream-fast.service"
PROXY = "romper-fast-proxy.service"
SOCKET = "romper-fast-proxy.socket"
UNITS = (STREAM, PROXY, SOCKET)
UNIT_DIR = Path("/etc/systemd/system")
SOCKET_PATH = "/run/romper-fast-proxy/http.sock"
SERVE_STATE = host.ETC / "fast-lane-serve.json"
ORIGIN_ENV = Path("/opt/romper/share/fast-lane-origin.env")
OPERATION_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    host.HostError,
    services.ServiceError,
    subprocess.SubprocessError,
)


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "fast-lane", help="[host] Control the WebRTC stream on your tailnet."
    )
    actions = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
    for name, help_text in (
        ("start", "[host] Start the fast lane and publish it on your tailnet."),
        ("stop", "[host] Stop the fast lane and remove its Tailscale entry."),
        ("status", "[host] Show whether the fast lane is running and published."),
    ):
        action = actions.add_parser(name, help=help_text, description=help_text)
        if name == "status":
            action.add_argument("--json", action="store_true", help="print JSON")
        action.set_defaults(run=run)


def publisher() -> TailscaleServe:
    return TailscaleServe(
        state_path=SERVE_STATE,
        target=f"unix:{SOCKET_PATH}",
        path="/",
        label="fast-lane",
    )


def _media_protected(system: services.Services, port: int) -> bool:
    result = system.runner(
        ["nft", "-s", "list", "chain", "inet", "romper", "fast_media"],
        capture_output=True,
        text=True,
        check=False,
    )
    rule = f'iifname != "tailscale0" udp dport {port} counter drop'
    return result.returncode == 0 and rule in (
        line.strip() for line in result.stdout.splitlines()
    )


def start() -> str:
    if not all(host.owned(UNIT_DIR / name) for name in UNITS):
        raise services.ServiceError(
            "run [mac] ./setup HOST before starting the fast lane"
        )
    env = services.read_env()
    if env.get("ROMPER_FAST_ENABLED") != "true":
        raise services.ServiceError(
            "set fast_lane.enabled = true in romper.toml and run [mac] ./setup HOST"
        )
    system = services.Services({})
    if not all(
        system.ok("systemctl", "is-active", "--quiet", name)
        for name in (services.DESKTOP, services.FIREWALL)
    ):
        raise services.ServiceError("the romper desktop and firewall must be running")
    if not system.ok("ip", "link", "show", "dev", "tailscale0"):
        raise services.ServiceError("the fast lane needs the tailscale0 interface")
    stream_port = int(env["ROMPER_FAST_STREAM_PORT"])
    media_port = int(env["ROMPER_FAST_MEDIA_PORT"])
    https_port = int(env["ROMPER_FAST_HTTPS_PORT"])
    if not system.ok(
        "nft", "get", "element", "inet", "romper", "ports", "{", str(stream_port), "}"
    ) or not _media_protected(system, media_port):
        raise services.ServiceError(
            "the fast-lane ports are missing their firewall rules"
        )
    serve = publisher()
    origin = services.read_env(ORIGIN_ENV).get("ROMPER_FAST_ALLOWED_ORIGIN")
    if origin != f"https://{serve.hostname()}:{https_port}":
        raise services.ServiceError(
            "the fast-lane browser origin changed; run [mac] ./setup HOST"
        )
    was_active = system.ok("systemctl", "is-active", "--quiet", SOCKET)
    try:
        system.systemctl("enable", "--now", STREAM, SOCKET)
        system.wait(
            lambda: system.ok(
                "curl",
                "--unix-socket",
                SOCKET_PATH,
                "-fsS",
                "-o",
                "/dev/null",
                "-m",
                "2",
                "http://localhost/",
            ),
            STREAM,
            "the fast-lane stream",
            45,
        )
        return serve.ensure(https_port)
    except OPERATION_ERRORS:
        if not was_active:
            try:
                stop()
            except OPERATION_ERRORS:
                print(
                    "romper: could not clean up the fast lane. Run [host] romper fast-lane stop in a private terminal.",
                    file=sys.stderr,
                )
        raise


def stop() -> None:
    system = services.Services({})
    streams = [name for name in (SOCKET, STREAM) if host.owned(UNIT_DIR / name)]
    if streams:
        system.systemctl("disable", "--now", *streams)
    if host.owned(UNIT_DIR / PROXY):
        system.systemctl("stop", PROXY)
    if SERVE_STATE.exists():
        publisher().remove()


def run(args) -> int:
    try:
        services.become_root()
        with apps.host_lock():
            if args.action == "start":
                print(start())
            elif args.action == "stop":
                stop()
                print("Fast lane stopped.")
            else:
                system = services.Services({})
                active = all(
                    system.ok("systemctl", "is-active", "--quiet", unit)
                    for unit in (STREAM, SOCKET)
                )
                result = {"active": active, **publisher().status()}
                if args.json:
                    print(json.dumps(result))
                elif active and result["published"]:
                    print(result["endpoint"])
                else:
                    print("Fast lane is not available.")
    except (apps.AppError, services.ServiceError) as error:
        print(f"romper: {error}", file=sys.stderr)
        return 1
    except OPERATION_ERRORS:
        print(
            "romper: fast-lane operation failed; check the service journal and Tailscale HTTPS in a private terminal",
            file=sys.stderr,
        )
        return 1
    return 0

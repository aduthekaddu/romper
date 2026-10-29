"""[mac] Drive the installed MCP endpoint over Tailscale and read back over SSH.

Run inside the verification skill's host session after deploying this checkout.
The proof token travels through an SSH pipe into memory and is never saved.
Review the private screenshots before attaching any image to a PR.
"""

import argparse
import asyncio
import base64
import ipaddress
import json
import logging
import os
import struct
import subprocess
import uuid
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from romper.provision.ssh import Remote

PYTHON = "/opt/romper/tools/romper/bin/python"
MARKER = "romper-audit-redaction-proof"
X = [
    "sudo",
    "-n",
    "-u",
    "romper",
    "env",
    "DISPLAY=:77",
    "XAUTHORITY=/run/romper/Xauthority",
    "xdotool",
]


class ProofError(RuntimeError):
    pass


class Host:
    def __init__(self, target: str):
        self.remote = Remote(target)

    def command(self, argv: list[str]) -> bytes:
        result = subprocess.run(
            self.remote.argv(argv), capture_output=True, timeout=90, check=False
        )
        if result.returncode:
            raise ProofError("SSH proof action failed")
        return result.stdout

    def python(self, source: str, *args: str) -> bytes:
        return self.command(["sudo", "-n", PYTHON, "-c", source, *args])

    def windows(self) -> set[str]:
        result = subprocess.run(
            self.remote.argv(
                [*X, "search", "--onlyvisible", "--class", "Google-chrome"]
            ),
            capture_output=True,
            timeout=20,
            check=False,
        )
        if result.returncode not in (0, 1):
            raise ProofError("Chrome window readback failed")
        return set(result.stdout.decode().split())


def compare_serve(before: dict, after: dict, https_port: int) -> None:
    """Require one new HTTPS port and root UDS handler, preserving everything else."""
    import copy

    remaining = copy.deepcopy(after)
    port = str(https_port)
    if port in (before.get("TCP") or {}):
        raise ProofError("Serve proof requires a newly added owned port")
    if remaining.get("TCP", {}).pop(port, None) != {"HTTPS": True}:
        raise ProofError("Serve HTTPS entry differs from the owned entry")
    web = remaining.get("Web", {})
    keys = [key for key in web if key.endswith(":" + port)]
    if len(keys) != 1:
        raise ProofError("Serve web entry missing or ambiguous")
    entry = web.pop(keys[0])
    if entry != {"Handlers": {"/": {"Proxy": "unix:/run/romper-mcp/http.sock"}}}:
        raise ProofError("Serve target differs from the owned entry")
    for key in ("TCP", "Web"):
        if not remaining.get(key) and key not in before:
            remaining.pop(key, None)
    if remaining != before:
        raise ProofError("Unrelated Serve configuration changed")


def without_serve_sockets(
    snapshot: str, tailnet_ips: list[str], https_port: int
) -> str:
    """Filter exact MCP frontend sockets after checking their Serve entry."""
    remaining = []
    for line in snapshot.splitlines(keepends=True):
        fields = line.split()
        if (
            len(fields) == 5
            and fields[:2] == ["socket", "tcp"]
            and fields[3:] == ["tailscaled.service", "tailscaled"]
        ):
            address, _, port = fields[2].rpartition(":")
            if (
                port == str(https_port)
                and address.split("%", 1)[0].strip("[]") in tailnet_ips
            ):
                continue
        remaining.append(line)
    return "".join(remaining)


async def drive(host: Host, out: Path, report: list[str]) -> None:
    name = "proof-" + uuid.uuid4().hex[:12]
    before = host.windows()
    created: set[str] = set()
    token = ""
    try:
        facts = json.loads(
            host.python("""
import json
from romper import config
from romper.provision import host, tailscale
s = config.load(host.SETTINGS)
t = tailscale.status(__import__('subprocess').run)
print(json.dumps({'url': f'https://{tailscale.tailnet_name(t)}:{s.mcp_https_port}/mcp', 'port': s.mcp_port, 'https_port': s.mcp_https_port, 'public_name': s.hostname}))
""")
        )
        token = host.python(
            """
import os, pty, re, select, subprocess, sys, time
from romper.mcp.tokens import Tokens
master, slave = pty.openpty()
p = subprocess.Popen(['/opt/romper/bin/romper','token','add',sys.argv[1]], stdin=slave, stdout=slave, stderr=slave)
os.close(slave)
raw = bytearray()
try:
 deadline = time.monotonic() + 20
 while time.monotonic() < deadline:
  if select.select([master],[],[],0.1)[0]:
   try: chunk = os.read(master,65536)
   except OSError: break
   if not chunk: break
   raw.extend(chunk)
  if p.poll() is not None: break
 if p.wait(timeout=2): raise SystemExit(1)
 for candidate in re.findall(rb'[A-Za-z0-9_-]{43,}', raw):
  bearer = candidate.decode()
  if Tokens().authenticate(bearer) == sys.argv[1]:
   sys.stdout.write(bearer)
   break
 else: raise SystemExit(1)
finally:
 if p.poll() is None: p.terminate(); p.wait(timeout=5)
 os.close(master)
""",
            name,
        ).decode()
        if not token:
            raise ProofError("Private token terminal returned no credential")
        report.append(
            "PASS token created through the host CLI in a private PTY; bearer kept in memory"
        )
        async with (
            httpx.AsyncClient(
                headers={"Authorization": "Bearer " + token},
                timeout=60,
                trust_env=False,
            ) as http,
            streamable_http_client(facts["url"], http_client=http) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            expected = {
                "screenshot",
                "click",
                "type",
                "key",
                "scroll",
                "launch_app",
            }
            if {tool.name for tool in tools.tools} != expected:
                raise ProofError("Unexpected MCP tool set")
            report.append(
                "PASS official SDK initialized over Tailscale HTTPS and listed exactly six tools"
            )

            async def call(tool: str, args: dict):
                result = await session.call_tool(tool, args)
                if result.isError:
                    raise ProofError("MCP tool failed: " + tool)
                return result

            await call("launch_app", {"app_id": "chrome"})
            for _ in range(30):
                if host.windows():
                    break
                await asyncio.sleep(0.1)
            if not host.windows():
                raise ProofError("Chrome absent in independent X window readback")
            report.append(
                "PASS launch_app chrome; independent xdotool found a visible Chrome window"
            )
            await call("key", {"keys": "ctrl+n"})
            for _ in range(30):
                created = host.windows() - before
                if created:
                    break
                await asyncio.sleep(0.1)
            if not created:
                raise ProofError("No proof-owned Chrome window to drive")
            window = max(created, key=int)
            host.command([*X, "windowactivate", "--sync", window])
            await call("key", {"keys": "alt+F10"})
            await call("click", {"x": 400, "y": 300})
            pointer = host.command([*X, "getmouselocation", "--shell"]).decode()
            if "X=400\n" not in pointer or "Y=300\n" not in pointer:
                raise ProofError("Pointer readback did not match click")
            await call("scroll", {"direction": "down", "amount": 2})
            await call("key", {"keys": "ctrl+l"})
            await call("type", {"text": MARKER})
            result = await call("screenshot", {})
            image = next(
                content for content in result.content if content.type == "image"
            )
            data = base64.b64decode(image.data)
            if image.mimeType != "image/png" or data[:8] != b"\x89PNG\r\n\x1a\n":
                raise ProofError("Screenshot is not PNG")
            width, height = struct.unpack(">II", data[16:24])
            if width < 1024 or height < 768:
                raise ProofError("Screenshot contains too little desktop data")
            (out / "marker.private.png").write_bytes(data)
            await call("key", {"keys": "ctrl+a"})
            await call("key", {"keys": "BackSpace"})
            await call("key", {"keys": "Escape"})
            result = await call("screenshot", {})
            image = next(
                content for content in result.content if content.type == "image"
            )
            (out / "chrome.private.png").write_bytes(base64.b64decode(image.data))
            report.append(
                f"PASS all six tools returned success; click position read back; screenshot {width}x{height} saved privately"
            )
            audit = json.loads(
                host.python(
                    """
import hashlib,json,os,stat,sys
p='/var/log/romper/mcp-audit.jsonl'
rows=[json.loads(x) for x in open(p) if x.strip()]
rows=[x for x in rows if x['token']==sys.argv[1]]
marker='romper-audit-redaction-proof'
types=[x for x in rows if x['tool']=='type']
assert len(types)==1
assert types[0]['arguments']['text']=={'length':len(marker),'sha256':hashlib.sha256(marker.encode()).hexdigest()}
assert marker not in json.dumps(rows)
assert {'screenshot','click','type','key','scroll','launch_app'} <= {x['tool'] for x in rows}
s=os.stat(p)
assert s.st_uid==0 and stat.S_IMODE(s.st_mode)==0o600
print(json.dumps({'calls':len(rows),'redacted':True,'root_0600':True}))
""",
                    name,
                )
            )
            report.append(
                f"PASS independent audit readback attributed {audit['calls']} calls; raw text absent; length and SHA256 correct; root mode 0600"
            )
            host.command(
                [
                    "sudo",
                    "-n",
                    "/opt/romper/bin/romper",
                    "token",
                    "revoke",
                    name,
                ]
            )
            response = await http.post(
                facts["url"],
                json={"jsonrpc": "2.0", "id": 99, "method": "tools/list"},
                headers={"Accept": "application/json, text/event-stream"},
            )
            if response.status_code != 401:
                raise ProofError("Revoked token did not receive HTTP 401")
            report.append(
                "PASS revoked token received HTTP 401 on the next request using the same HTTP client"
            )

        isolation = json.loads(
            host.python(
                """
import json,subprocess,sys
port=sys.argv[1]
def check(user):
 a=['curl','--noproxy','*','-s','-o','/dev/null','-w','%{http_code}','--max-time','3',f'http://127.0.0.1:{port}/mcp']
 if user: a=['runuser','-u',user,'--',*a]
 r=subprocess.run(a,capture_output=True,text=True)
 return r.returncode,r.stdout
assert check('romper')==(0,'401')
assert check('nobody')[0]!=0
assert check(None)[0]!=0
print(json.dumps({'romper_401':True,'nobody_refused':True,'root_refused':True}))
""",
                str(facts["port"]),
            )
        )
        if not all(isolation.values()):
            raise ProofError("Loopback isolation failed")
        report.append(
            "PASS loopback refused nobody and ordinary root; romper received HTTP 401"
        )
        resolved = await asyncio.to_thread(
            subprocess.run,
            ["ssh", "-G", host.remote.host],
            capture_output=True,
            text=True,
            check=True,
        )
        hostname = next(
            line.split(maxsplit=1)[1]
            for line in resolved.stdout.splitlines()
            if line.startswith("hostname ")
        )
        try:
            public = ipaddress.ip_address(hostname).is_global
        except ValueError:
            public = False
        if not public:
            raise ProofError(
                "Public-address proof requires the SSH alias to resolve to a public IP"
            )
        async with httpx.AsyncClient(
            timeout=5, follow_redirects=False, trust_env=False
        ) as http:
            for port in (facts["port"], facts["https_port"]):
                try:
                    response = await http.post(
                        f"http://{hostname}:{port}/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    )
                except httpx.TransportError:
                    continue
                raise ProofError("Public address accepted a connection on an MCP port")
            response = await http.post(
                "https://" + facts["public_name"] + "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            if response.status_code not in (301, 302, 303, 307, 308, 401, 403, 404):
                raise ProofError("Cloudflare hostname did not reject MCP")
        report.append(
            "PASS public MCP ports refused connections; Cloudflare hostname did not expose MCP"
        )
    finally:
        token = ""
        try:
            host.command(
                ["sudo", "-n", "/opt/romper/bin/romper", "token", "revoke", name]
            )
        finally:
            for window in created:
                host.command([*X, "windowclose", window])
        report.append(
            "PASS cleanup revoked only the proof token and closed only proof-created Chrome windows"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", metavar="HOST")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.out.chmod(0o700)
    logging.disable(logging.CRITICAL)
    report: list[str] = []
    try:
        asyncio.run(drive(Host(args.host), args.out, report))
    except (
        ProofError,
        OSError,
        ValueError,
        TimeoutError,
        ExceptionGroup,
        httpx.HTTPError,
    ) as error:
        report.append(
            "BLOCKED or FAIL "
            + (str(error) if isinstance(error, ProofError) else type(error).__name__)
            + "; live MCP proof incomplete"
        )
        (args.out / "result.txt").write_text("\n".join(report) + "\n")
        print("\n".join(report))
        return 1
    (args.out / "result.txt").write_text("\n".join(report) + "\n")
    print("\n".join(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

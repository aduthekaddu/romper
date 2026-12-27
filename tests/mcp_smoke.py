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
import tempfile
import uuid
from contextlib import AsyncExitStack
from pathlib import Path
from textwrap import dedent

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from romper.provision.ssh import Remote

PYTHON = "/opt/romper/tools/romper/bin/python"
MARKER = "romper-audit-redaction-proof"
# The socket the desktop's Serve entry targets. The runs proof passes its own.
MCP_SERVE_TARGET = "unix:/run/romper-mcp/http.sock"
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


def failure_details(error: BaseException) -> list[dict]:
    details = []
    seen = set()

    def visit(item):
        if id(item) in seen:
            return
        seen.add(id(item))
        fact = {"type": type(item).__name__}
        if isinstance(item, httpx.HTTPStatusError):
            fact["http_status"] = item.response.status_code
        if isinstance(item, OSError) and item.errno is not None:
            fact["errno"] = item.errno
        code = getattr(getattr(item, "error", None), "code", None)
        if isinstance(code, int):
            fact["mcp_error_code"] = code
        details.append(fact)
        if isinstance(item, BaseExceptionGroup):
            for child in item.exceptions:
                visit(child)
        for cause in (item.__cause__, item.__context__):
            if cause is not None:
                visit(cause)

    visit(error)
    return details


def validate_playback(state: dict) -> None:
    if (
        state["time"] <= state["start"]
        or state["frames"] <= 0
        or state["width"] <= 0
        or state["height"] <= 0
    ):
        raise ProofError("Browser did not decode and play the recording")


async def browser_playback(host, port, recording_id, out, *, stream_port=None):
    from playwright.async_api import Error as BrowserError
    from playwright.async_api import async_playwright
    from stream_smoke import Host as RelayHost
    from stream_smoke import relay_server, wait_for_frames

    with tempfile.TemporaryDirectory(
        prefix="romper-playback-", dir="/tmp"
    ) as temporary:
        relay_host = RelayHost(host.remote.host, Path(temporary) / "ssh")
        servers = []
        try:
            try:
                relay_host.open()
            except SystemExit as error:
                raise ProofError("Browser relay SSH connection failed") from error
            relay = await relay_server(relay_host, port)
            servers.append(relay)
            stream = None
            if stream_port is not None:
                stream = await relay_server(relay_host, stream_port)
                servers.append(stream)
            relay_port = relay.sockets[0].getsockname()[1]
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    channel="chrome",
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                phase = "recording playback"
                try:
                    page = await browser.new_page(
                        viewport={"width": 1280, "height": 960}
                    )
                    await page.goto(f"http://127.0.0.1:{relay_port}/romper/recordings")
                    video = page.locator(
                        f'video[src="/romper/recordings/{recording_id}.mp4"]'
                    )
                    await video.wait_for()
                    await video.evaluate(
                        "async video => { video.muted = true; video.currentTime = 0; await video.play(); }"
                    )
                    await page.wait_for_function(
                        "id => { const v = document.querySelector(`video[src='/romper/recordings/${id}.mp4']`); return v && v.currentTime > 0.25 && v.getVideoPlaybackQuality().totalVideoFrames > 0; }",
                        arg=recording_id,
                    )
                    state = await video.evaluate(
                        "v => ({start: 0, time: v.currentTime, frames: v.getVideoPlaybackQuality().totalVideoFrames, width: v.videoWidth, height: v.videoHeight})"
                    )
                    validate_playback(state)
                    await video.evaluate("v => v.pause()")
                    await video.screenshot(path=out / "playback.private.png")
                    (out / "playback-readback.json").write_text(json.dumps(state))
                    if stream is not None:
                        phase = "optional stream load"
                        stream_local_port = stream.sockets[0].getsockname()[1]
                        live = await browser.new_page(
                            viewport={"width": 1280, "height": 960}
                        )
                        await live.goto(f"http://127.0.0.1:{stream_local_port}/")
                        phase = "optional stream frames"
                        try:
                            frames = await wait_for_frames(live)
                        except SystemExit as error:
                            (out / "stream-failure.private.txt").write_text(
                                str(error) + "\n"
                            )
                            raise ProofError(
                                "Optional display stream produced no decoded frames"
                            ) from None
                        (out / "stream-readback.json").write_text(json.dumps(frames))
                        phase = "optional stream screenshot"
                        await live.screenshot(path=out / "stream.private.png")
                except BrowserError as error:
                    (out / "browser-failure.json").write_text(
                        json.dumps({"stage": phase, "type": type(error).__name__})
                    )
                    raise ProofError(f"Browser {phase} failed") from None
                finally:
                    await browser.close()
        finally:
            for server in servers:
                server.close()
            try:
                relay_host.close()
            finally:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*(server.wait_closed() for server in servers)),
                        timeout=10,
                    )
                except TimeoutError:
                    raise ProofError(
                        "Browser relay connections did not close"
                    ) from None


def require_unchanged(before: dict, after: dict) -> None:
    if before != after:
        raise ProofError("Display isolation readback changed")


def validate_video_probe(
    probe: dict, *, expected_size: tuple[int, int] | None = None
) -> None:
    videos = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
    format_ = probe.get("format", {})
    if (
        not videos
        or any(
            s.get("width", 0) <= 0
            or s.get("height", 0) <= 0
            or int(s.get("nb_read_frames", 0)) <= 0
            or (
                expected_size is not None
                and (s.get("width"), s.get("height")) != expected_size
            )
            for s in videos
        )
        or float(format_.get("duration", 0)) <= 0
        or int(format_.get("size", 0)) <= 0
    ):
        raise ProofError("Recording has no complete video data")


class Host:
    def __init__(self, target: str, *, evidence: Path | None = None):
        self.remote = Remote(target)
        self.evidence = evidence

    def command(self, argv: list[str]) -> bytes:
        result = subprocess.run(
            self.remote.argv(argv), capture_output=True, timeout=180, check=False
        )
        if result.returncode:
            if self.evidence is not None:
                path = self.evidence / ("host-failure-" + uuid.uuid4().hex + ".private")
                path.write_bytes(result.stderr)
                path.chmod(0o600)
            raise ProofError("SSH proof action failed")
        return result.stdout

    def python(self, source: str, *args: str) -> bytes:
        return self.command(["sudo", "-n", PYTHON, "-c", dedent(source), *args])

    def cli(self, *args: str):
        return json.loads(
            self.command(["sudo", "-n", "/opt/romper/bin/romper", *args, "--json"])
        )

    def desktop(self, display: str, argv: list[str]) -> bytes:
        return self.python(
            """
import subprocess,sys
from romper import desktop
env=desktop.current_env(display=sys.argv[1])
result=subprocess.run(desktop.as_desktop_user(sys.argv[2:],env),capture_output=True,timeout=15)
if result.returncode: raise SystemExit(1)
sys.stdout.buffer.write(result.stdout)
""",
            display,
            *argv,
        )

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


def compare_serve(
    before: dict, after: dict, https_port: int, *, target: str = MCP_SERVE_TARGET
) -> None:
    """Require one new HTTPS port and root UDS handler, preserving everything else.

    The target defaults to the MCP socket, so the MCP proof's call is the call
    it always was, and the runs proof passes its own socket instead. One
    comparator, one target per proof, and neither accepts the other's entry.
    """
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
    if entry != {"Handlers": {"/": {"Proxy": target}}}:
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


def create_token(host: Host, name: str, scope: str = "mcp") -> str:
    return host.python(
        """
import os, pty, re, select, subprocess, sys, time
from romper.mcp.tokens import Tokens
master, slave = pty.openpty()
p = subprocess.Popen(['/opt/romper/bin/romper','token','add',sys.argv[1],'--scope',sys.argv[2]], stdin=slave, stdout=slave, stderr=slave)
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
  if Tokens().authenticate(bearer, sys.argv[2].split(',')[0]) == sys.argv[1]:
   sys.stdout.write(bearer)
   break
 else: raise SystemExit(1)
finally:
 if p.poll() is None: p.terminate(); p.wait(timeout=5)
 os.close(master)
""",
        name,
        scope,
    ).decode()


async def verify_transport(host: Host, facts: dict, report: list[str]) -> None:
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
        token = create_token(host, name)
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
            if not expected <= {tool.name for tool in tools.tools}:
                raise ProofError("Unexpected MCP tool set")
            report.append(
                "PASS official SDK initialized over Tailscale HTTPS and listed the six original tools"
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

        await verify_transport(host, facts, report)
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


GUI_SOURCE = """
import json,signal,sys
from pathlib import Path
import gi
gi.require_version('Gtk','3.0')
from gi.repository import Gtk,GLib,Gdk
Gtk.init([])
provider=Gtk.CssProvider()
provider.load_from_data(b"* { font-size: 48px; }")
Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(),provider,Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
root=Path(sys.argv[1])
window=Gtk.Window(title='romper desktop proof '+sys.argv[2])
window.set_default_size(1024,768)
box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=24)
box.set_border_width(60)
window.add(box)
heading=Gtk.Label(label='romper desktop proof '+sys.argv[2])
box.pack_start(heading,False,False,0)
entry=Gtk.Entry()
entry.get_accessible().set_name('Proof input')
box.pack_start(entry,False,False,0)
button=Gtk.Button(label='Apply proof')
button.get_accessible().set_name('Apply proof')
box.pack_start(button,False,False,0)
label=Gtk.Label(label='Clicks 0')
box.pack_start(label,False,False,0)
state={'text':'','clicks':0}
def save():
 temp=root/'state.new'
 temp.write_text(json.dumps(state))
 temp.replace(root/'state.json')
def changed(widget):
 state['text']=widget.get_text()
 save()
def clicked(widget):
 state['clicks']+=1
 label.set_text('Clicks '+str(state['clicks']))
 save()
entry.connect('changed',changed)
button.connect('clicked',clicked)
window.connect('destroy',Gtk.main_quit)
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT,signal.SIGTERM,Gtk.main_quit)
window.show_all()
window.fullscreen()
entry.grab_focus()
save()
Gtk.main()
"""


def proof_window(host: Host, display: str) -> dict:
    return json.loads(
        host.python(
            """
import json,os,pwd,shutil,signal,subprocess,sys,tempfile,time
from pathlib import Path
from romper import desktop
env=desktop.current_env(display=sys.argv[1])
def run(args):
 return subprocess.run(desktop.as_desktop_user(args,env),capture_output=True,timeout=10)
pointer=dict(line.split('=',1) for line in run(['xdotool','getmouselocation','--shell']).stdout.decode().splitlines())
previous_focus=run(['xdotool','getactivewindow']).stdout.decode().strip()
root=Path(tempfile.mkdtemp(prefix='romper-proof-',dir='/run'))
p=None
try:
 if sys.argv[1]==':77':
  snapshot=subprocess.run(desktop.as_desktop_user(['xclip','-selection','clipboard','-out'],env),capture_output=True,check=True,timeout=5).stdout
  with (root/'clipboard.private').open('wb') as saved:
   os.fchmod(saved.fileno(),0o600)
   os.fchown(saved.fileno(),0,0)
   saved.write(snapshot)
 user=pwd.getpwnam('romper')
 os.chown(root,user.pw_uid,user.pw_gid)
 script=root/'window.py'
 script.write_text(sys.argv[2])
 script.chmod(0o644)
 with (root/'stderr.private').open('wb') as errors:
  os.fchmod(errors.fileno(),0o600)
  p=subprocess.Popen(desktop.as_desktop_user(['/usr/bin/python3',str(script),str(root),sys.argv[1]],env),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=errors,start_new_session=True)
 for attempt in range(100):
  if (root/'state.json').exists(): break
  if p.poll() is not None: raise SystemExit(1)
  time.sleep(.1)
 else: raise SystemExit(1)
 window=subprocess.run(desktop.as_desktop_user(['xdotool','search','--name','^romper desktop proof '+sys.argv[1]+'$'],env),capture_output=True,check=True,timeout=10).stdout.decode().split()
 assert len(window)==1
 subprocess.run(desktop.as_desktop_user(['xdotool','windowactivate','--sync',window[0]],env),capture_output=True,check=True,timeout=10)
except BaseException:
 if p is not None and p.poll() is None:
  os.killpg(p.pid,signal.SIGTERM)
  p.wait(timeout=10)
 if (root/'stderr.private').exists():
  sys.stderr.buffer.write((root/'stderr.private').read_bytes())
 shutil.rmtree(root)
 raise
print(json.dumps({'directory':str(root),'pid':p.pid,'display':sys.argv[1],'window':int(window[0]),'previous_pointer':[int(pointer['X']),int(pointer['Y'])],'previous_focus':previous_focus}))
""",
            display,
            GUI_SOURCE,
        )
    )


def cleanup_window(host: Host, fixture: dict) -> None:
    errors = []
    if fixture["display"] == ":77":
        try:
            host.desktop(":77", ["xdotool", "windowclose", str(fixture["window"])])
        except ProofError:
            pass
    try:
        host.python(
            """
import os,shutil,signal,subprocess,sys,time
from pathlib import Path
from romper import desktop
pid=int(sys.argv[1])
root=Path(sys.argv[2])
def alive():
 try: os.kill(pid,0)
 except ProcessLookupError: return False
 return True
for attempt in range(30):
 if not alive(): break
 time.sleep(.1)
else:
 try: os.killpg(pid,signal.SIGTERM)
 except ProcessLookupError: pass
 for attempt in range(100):
  if not alive(): break
  time.sleep(.1)
 else: raise SystemExit('Proof GUI did not stop')
if sys.argv[3]==':77':
 env=desktop.current_env(display=sys.argv[3])
 snapshot=(root/'clipboard.private').read_bytes()
 subprocess.run(desktop.as_desktop_user(['xclip','-selection','clipboard','-in'],env),input=snapshot,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True,check=True,timeout=5)
 restored=subprocess.run(desktop.as_desktop_user(['xclip','-selection','clipboard','-out'],env),capture_output=True,check=True,timeout=5).stdout
 if restored!=snapshot: raise SystemExit('Clipboard restore readback differs')
shutil.rmtree(root)
""",
            str(fixture["pid"]),
            fixture["directory"],
            fixture["display"],
        )
    except ProofError:
        errors.append("window")
    if fixture["display"] == ":77":
        try:
            host.desktop(
                ":77", ["xdotool", "mousemove", *map(str, fixture["previous_pointer"])]
            )
        except ProofError:
            errors.append("pointer")
        try:
            host.python(
                """
import subprocess,sys
from romper import desktop
env=desktop.current_env(display=':77')
if sys.argv[1]:
 subprocess.run(desktop.as_desktop_user(['xdotool','windowactivate',sys.argv[1]],env),capture_output=True,timeout=10)
""",
                fixture["previous_focus"],
            )
        except ProofError:
            errors.append("focus")
    if errors:
        raise ProofError("Proof window cleanup incomplete")


def read_display(host: Host, fixture: dict) -> dict:
    return json.loads(
        host.python(
            """
import hashlib,json,subprocess,sys
from pathlib import Path
from romper import desktop
env=desktop.current_env(display=sys.argv[1])
def run(args):
 return subprocess.run(desktop.as_desktop_user(args,env),capture_output=True,check=True,timeout=10).stdout
pointer=dict(line.split('=',1) for line in run(['xdotool','getmouselocation','--shell']).decode().splitlines())
clipboard=run(['xclip','-selection','clipboard','-out'])
state=json.loads((Path(sys.argv[2])/'state.json').read_text())
print(json.dumps({'pointer':[int(pointer['X']),int(pointer['Y'])],'focus':run(['xdotool','getactivewindow']).decode().strip(),'clipboard':hashlib.sha256(clipboard).hexdigest(),**state}))
""",
            fixture["display"],
            fixture["directory"],
        )
    )


def tool_json(result):
    text = next(item.text for item in result.content if item.type == "text")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def desktop_drive(host: Host, out: Path, report: list[str]) -> None:
    names = ["proof-desktop-" + uuid.uuid4().hex[:12] for _ in range(2)]
    fixtures = []
    recording = None
    display_created = False
    facts = json.loads(
        host.python("""
import json,subprocess
from romper import config
from romper.provision import host,tailscale
s=config.load(host.SETTINGS)
t=tailscale.status(subprocess.run)
print(json.dumps({'url':f'https://{tailscale.tailnet_name(t)}:{s.mcp_https_port}/mcp','port':s.mcp_port,'https_port':s.mcp_https_port,'public_name':s.hostname,'web_port':s.web_port}))
""")
    )
    try:
        tokens = [
            create_token(host, names[0]),
            create_token(host, names[1], "mcp,mcp:exec"),
        ]
        async with AsyncExitStack() as stack:
            sessions = []
            clients = []
            for token in tokens:
                http = await stack.enter_async_context(
                    httpx.AsyncClient(
                        headers={"Authorization": "Bearer " + token},
                        timeout=180,
                        trust_env=False,
                    )
                )
                read, write, _ = await stack.enter_async_context(
                    streamable_http_client(facts["url"], http_client=http)
                )
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                sessions.append(session)
                clients.append(http)
            report.append(
                "PASS two independent MCP clients initialized over Tailscale HTTPS"
            )

            async def call(client: int, name: str, **arguments):
                result = await sessions[client].call_tool(name, arguments)
                if result.isError:
                    raise ProofError("Desktop MCP tool failed: " + name)
                return result

            tools = {tool.name for tool in (await sessions[0].list_tools()).tools}
            required = {
                "screenshot",
                "click",
                "type",
                "key",
                "scroll",
                "launch_app",
                "move",
                "double_click",
                "triple_click",
                "drag",
                "windows",
                "clipboard",
                "a11y_tree",
                "a11y_action",
                "exec",
                "display_create",
                "display_list",
                "display_stop",
                "record_start",
                "record_stop",
                "record_list",
            }
            if not required <= tools:
                raise ProofError("Desktop MCP tool discovery is incomplete")
            listed = tool_json(await call(1, "display_list"))
            if any(item["display"] == ":78" for item in listed):
                raise ProofError(
                    "Display :78 is already in use; proof needs exclusive ownership"
                )
            stream_port = int(
                host.python("""
import socket
with socket.socket() as listener:
 listener.bind(('127.0.0.1',0))
 print(listener.getsockname()[1])
""")
            )
            await call(1, "display_create", display=":78", stream_port=stream_port)
            display_created = True
            host.cli("display", "start", ":78")
            if host.cli("display", "status", ":78")["display"] != ":78":
                raise ProofError("CLI display status readback differs")
            if not any(
                item["display"] == ":78" for item in host.cli("display", "list")
            ):
                raise ProofError("CLI display list omitted the created display")
            report.append(
                "PASS MCP created :78; CLI start, status and list read back the same display"
            )
            host.python(
                """
import subprocess,sys,time
port=int(sys.argv[1])
base=['curl','--noproxy','*','-s','-o','/dev/null','-w','%{http_code}','--max-time','2',f'http://127.0.0.1:{port}/']
for attempt in range(20):
 allowed=subprocess.run(['runuser','-u','romper','--',*base],capture_output=True)
 if allowed.returncode==0 and allowed.stdout==b'200': break
 time.sleep(.2)
else: raise SystemExit(1)
for prefix in ([],['runuser','-u','nobody','--']):
 assert subprocess.run([*prefix,*base],capture_output=True).returncode!=0
""",
                str(stream_port),
            )
            report.append(
                "PASS optional display stream admitted romper and refused nobody and ordinary root"
            )

            for display in (":77", ":78"):
                fixtures.append(proof_window(host, display))
            for client, fixture in enumerate(fixtures):
                display = fixture["display"]
                await call(
                    client,
                    "clipboard",
                    action="write",
                    text="clipboard-" + display,
                    display=display,
                )
                await call(client, "move", x=300 + client * 100, y=400, display=display)
            before = [read_display(host, fixture) for fixture in fixtures]

            async def type_on(client: int):
                await call(
                    client,
                    "type",
                    text="typed-" + fixtures[client]["display"],
                    display=fixtures[client]["display"],
                )

            await asyncio.gather(type_on(0), type_on(1))
            for index, fixture in enumerate(fixtures):
                current = read_display(host, fixture)
                if current["text"] != "typed-" + fixture["display"]:
                    raise ProofError("Concurrent typing reached the wrong display")
                if (
                    current["pointer"] != before[index]["pointer"]
                    or current["focus"] != before[index]["focus"]
                ):
                    raise ProofError(
                        "Concurrent typing changed display focus or pointer"
                    )
            primary = read_display(host, fixtures[0])
            second = ":78"
            await call(1, "move", x=700, y=600, display=second)
            require_unchanged(primary, read_display(host, fixtures[0]))
            await call(
                1,
                "clipboard",
                action="write",
                text="clipboard-isolated",
                display=second,
            )
            copied = tool_json(
                await call(1, "clipboard", action="read", display=second)
            )
            if copied != "clipboard-isolated":
                raise ProofError("MCP clipboard readback differs")
            require_unchanged(primary, read_display(host, fixtures[0]))

            windows = tool_json(await call(1, "windows", action="list", display=second))
            window = int(read_display(host, fixtures[1])["focus"])
            if not any(int(item["id"]) == window for item in windows):
                raise ProofError("MCP window list omitted the proof window")
            await call(1, "windows", action="focus", window=window, display=second)
            await call(
                1, "windows", action="move", window=window, x=0, y=0, display=second
            )
            await call(
                1,
                "windows",
                action="resize",
                window=window,
                width=1024,
                height=768,
                display=second,
            )
            for name in ("click", "double_click", "triple_click"):
                await call(1, name, x=700, y=600, display=second)
            await call(1, "click", x=700, y=600, modifiers=["ctrl"], display=second)
            await call(1, "drag", x=700, y=600, to_x=750, to_y=650, display=second)
            await call(1, "scroll", direction="down", amount=2, display=second)
            require_unchanged(primary, read_display(host, fixtures[0]))

            tree = tool_json(await call(1, "a11y_tree", display=second))
            button = next(
                (c for c in tree["controls"] if c.get("name") == "Apply proof"), None
            )
            if button is None:
                raise ProofError("Accessibility tree omitted the named GTK button")
            clicks = read_display(host, fixtures[1])["clicks"]
            await call(
                1,
                "a11y_action",
                control_id=button["control_id"],
                action="click",
                display=second,
            )
            if read_display(host, fixtures[1])["clicks"] != clicks + 1:
                raise ProofError(
                    "Named accessibility action did not reach the GTK button"
                )
            stale = await sessions[1].call_tool(
                "a11y_action",
                {
                    "control_id": button["control_id"],
                    "action": "click",
                    "display": second,
                },
            )
            if not stale.isError:
                raise ProofError(
                    "Changed accessibility tree accepted a stale reference"
                )
            require_unchanged(primary, read_display(host, fixtures[0]))
            report.append(
                "PASS concurrent typing and secondary pointer, focus, window, clipboard and named accessibility actions left :77 unchanged"
            )
            report.append(
                "PASS all pointer gestures and window operations completed; changed accessibility tree rejected its stale control ID"
            )

            command = "python3 -c 'import os,pwd,time; print(pwd.getpwuid(os.getuid()).pw_name); print(time.time_ns())'"
            refused = await sessions[0].call_tool(
                "exec", {"command": command, "cwd": "/home/romper"}
            )
            if not refused.isError:
                raise ProofError("Ordinary MCP token executed a host command")
            execution = tool_json(
                await call(1, "exec", command=command, cwd="/home/romper")
            )
            command_output = execution["stdout"].splitlines()
            if (
                execution["returncode"] != 0
                or len(command_output) != 2
                or command_output[0] != "romper"
            ):
                raise ProofError("Scoped exec did not run as romper")
            host.python(
                """
import hashlib,json,os,sys
path='/var/log/romper/mcp-audit.jsonl'
rows=[json.loads(x) for x in open(path) if x.strip()]
rows=[x for x in rows if x['token']==sys.argv[1] and x['tool']=='exec']
assert rows
args=rows[-1]['arguments']
assert args['command']=={'length':len(sys.argv[2].encode()),'sha256':hashlib.sha256(sys.argv[2].encode()).hexdigest()}
assert args['cwd']=='/home/romper'
assert sys.argv[2] not in json.dumps(rows)
assert os.stat(path).st_mtime_ns<=int(sys.argv[3])
""",
                names[1],
                command,
                command_output[1],
            )
            report.append(
                "PASS standard token refused exec; scoped token ran as romper; audit file write preceded the command timestamp and stored byte length, SHA256, cwd and token name"
            )

            recording = tool_json(
                await call(1, "record_start", display=second, duration=10)
            )
            await asyncio.sleep(1)
            await call(1, "move", x=600, y=500, display=second)
            await asyncio.sleep(1)
            stopped = tool_json(
                await call(1, "record_stop", recording_id=recording["id"])
            )
            if stopped["state"] != "complete":
                raise ProofError("Recording did not finalize")
            if not any(
                item["id"] == recording["id"]
                for item in tool_json(await call(1, "record_list"))
            ):
                raise ProofError("MCP recording list omitted the capture")
            if not any(
                item["id"] == recording["id"] for item in host.cli("record", "list")
            ):
                raise ProofError("CLI recording list omitted the capture")
            probe = json.loads(
                host.python(
                    """
import grp,json,os,stat,subprocess,sys
path='/var/lib/romper/recordings/'+sys.argv[1]+'.mp4'
s=os.stat(path)
assert s.st_uid==0 and s.st_gid==grp.getgrnam('romper').gr_gid and stat.S_IMODE(s.st_mode)==0o640
r=subprocess.run(['ffprobe','-v','error','-count_frames','-show_streams','-show_format','-of','json',path],capture_output=True,check=True)
print(r.stdout.decode())
""",
                    recording["id"],
                )
            )
            geometry = tuple(
                map(
                    int, host.desktop(second, ["xdotool", "getdisplaygeometry"]).split()
                )
            )
            validate_video_probe(
                probe, expected_size=tuple((value + 1) // 2 * 2 for value in geometry)
            )
            (out / "ffprobe.private.json").write_text(json.dumps(probe))
            (out / "recording.private.mp4").write_bytes(
                host.command(
                    [
                        "sudo",
                        "-n",
                        "cat",
                        f"/var/lib/romper/recordings/{recording['id']}.mp4",
                    ]
                )
            )
            host.python(
                """
import json,subprocess,sys
from romper.provision import host
from romper import config
s=config.load(host.SETTINGS)
url=f'http://127.0.0.1:{s.web_port}/romper/recordings/{sys.argv[1]}.mp4'
r=subprocess.run(['runuser','-u','romper','--','curl','--noproxy','*','-fsS','-r','0-1023','-D','-','-o','/dev/null',url],capture_output=True,check=True)
assert b'206 Partial Content' in r.stdout
""",
                recording["id"],
            )
            report.append(
                "PASS :78 recording finalized as root:romper 0640; ffprobe found video frames and positive duration; romper-web served a byte range with HTTP 206"
            )
            await browser_playback(
                host, facts["web_port"], recording["id"], out, stream_port=stream_port
            )
            report.append(
                "PASS Chrome decoded recording frames and playback time advanced through romper-web; optional display stream decoded live frames; screenshots retained privately"
            )
            short = host.cli("record", "start", "--display", second, "--duration", "3")
            await asyncio.sleep(1)
            host.cli("record", "stop", short["id"])
            report.append("PASS CLI record start, list and stop completed")

            for client, fixture in enumerate(fixtures):
                result = await call(client, "screenshot", display=fixture["display"])
                image = next(item for item in result.content if item.type == "image")
                data = base64.b64decode(image.data)
                if data[:8] != b"\x89PNG\r\n\x1a\n":
                    raise ProofError("Synthetic screenshot is not PNG")
                (
                    out / ("display-" + fixture["display"][1:] + ".private.png")
                ).write_bytes(data)
            report.append(
                "PASS screenshots of synthetic GTK windows retained privately; inspection required before publication"
            )
            await call(
                1,
                "windows",
                action="close",
                window=int(read_display(host, fixtures[1])["focus"]),
                display=second,
            )
            await call(1, "display_stop", display=second)
            host.cli("display", "start", second)
            host.cli("display", "stop", second)
            display_created = False
            for index, name in enumerate(names):
                host.command(
                    ["sudo", "-n", "/opt/romper/bin/romper", "token", "revoke", name]
                )
                response = await clients[index].post(
                    facts["url"],
                    json={"jsonrpc": "2.0", "id": 99, "method": "tools/list"},
                    headers={"Accept": "application/json, text/event-stream"},
                )
                if response.status_code != 401:
                    raise ProofError("Revoked desktop token remained valid")
            tokens.clear()
            report.append(
                "PASS both revoked tokens received HTTP 401 on their next request"
            )
        await verify_transport(host, facts, report)
    finally:
        cleanup_errors = []
        for name in names:
            try:
                host.command(
                    ["sudo", "-n", "/opt/romper/bin/romper", "token", "revoke", name]
                )
            except ProofError:
                cleanup_errors.append("token")
        if display_created:
            try:
                host.cli("display", "stop", ":78")
            except ProofError:
                cleanup_errors.append("display")
        for fixture in fixtures:
            try:
                cleanup_window(host, fixture)
            except ProofError:
                cleanup_errors.append("window")
        if cleanup_errors:
            raise ProofError("Proof cleanup incomplete")
        report.append(
            "PASS cleanup revoked proof tokens, stopped the created display, restored primary pointer, focus, and clipboard text bytes with exact readback, and removed synthetic GUI state; recordings retained for playback review"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", metavar="HOST")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--desktop",
        action="store_true",
        help="Exercise v2 desktop isolation and recording.",
    )
    args = parser.parse_args()
    os.umask(0o077)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    args.out.chmod(0o700)
    logging.disable(logging.CRITICAL)
    report: list[str] = []
    try:
        run = desktop_drive if args.desktop else drive
        asyncio.run(run(Host(args.host, evidence=args.out), args.out, report))
    except (
        ProofError,
        OSError,
        ValueError,
        TimeoutError,
        ExceptionGroup,
        httpx.HTTPError,
    ) as error:
        (args.out / "failure-details.json").write_text(
            json.dumps(failure_details(error))
        )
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

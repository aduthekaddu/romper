"""Compare the frames and input delay a Chrome client sees on both lanes."""

import argparse
import base64
import json
import math
import os
import select
import shlex
import statistics
import struct
import subprocess
import sys
import time
import zlib
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

SECONDS = 60
CLICKS = 10
REPEATS = 5
VIEWPORT = {"width": 1280, "height": 800}
SCENE = r"""
import ctypes as C
import json
import os
import select
import subprocess
import sys
import time

x = C.CDLL('libX11.so.6')
D, W, I, U = C.c_void_p, C.c_ulong, C.c_int, C.c_uint

class Attributes(C.Structure):
    _fields_ = [(name, kind) for name, kind in (
        ('background_pixmap', W), ('background_pixel', W), ('border_pixmap', W),
        ('border_pixel', W), ('bit_gravity', I), ('win_gravity', I),
        ('backing_store', I), ('backing_planes', W), ('backing_pixel', W),
        ('save_under', I), ('event_mask', C.c_long), ('do_not_propagate_mask', C.c_long),
        ('override_redirect', I), ('colormap', W), ('cursor', W),
    )]

for name, result, args in (
    ('XOpenDisplay', D, [C.c_char_p]), ('XDefaultRootWindow', W, [D]),
    ('XCreateSimpleWindow', W, [D, W, I, I, U, U, U, W, W]),
    ('XChangeWindowAttributes', I, [D, W, W, C.POINTER(Attributes)]),
    ('XSelectInput', I, [D, W, C.c_long]), ('XMapRaised', I, [D, W]),
    ('XCreateGC', D, [D, W, W, D]), ('XSetForeground', I, [D, D, W]),
    ('XFillRectangle', I, [D, W, D, I, I, U, U]),
    ('XDrawString', I, [D, W, D, I, I, C.c_char_p, I]),
    ('XSync', I, [D, I]), ('XPending', I, [D]), ('XNextEvent', I, [D, D]),
    ('XGetGeometry', I, [D, W, C.POINTER(W), C.POINTER(I), C.POINTER(I),
                       C.POINTER(U), C.POINTER(U), C.POINTER(U), C.POINTER(U)]),
    ('XCloseDisplay', I, [D]),
):
    function = getattr(x, name)
    function.restype, function.argtypes = result, args

display = x.XOpenDisplay(None)
if not display:
    sys.exit('probe cannot open the romper X display')
root = x.XDefaultRootWindow(display)

def size():
    returned_root, left, top = W(), I(), I()
    width, height, border, depth = U(), U(), U(), U()
    assert x.XGetGeometry(display, root, *(C.byref(item) for item in (
        returned_root, left, top, width, height, border, depth,
    )))
    return width.value, height.value

width, height = size()
background, dark, light = 0x20243B, 0x101010, 0xF4F4F4
window = x.XCreateSimpleWindow(display, root, 0, 0, width, height, 0, 0, background)
x.XChangeWindowAttributes(display, window, 1 << 9, C.byref(Attributes(override_redirect=1)))
x.XSelectInput(display, window, 1 << 2)
x.XMapRaised(display, window)
gc = x.XCreateGC(display, window, 0, None)

def rect(left, top, w, h, color):
    x.XSetForeground(display, gc, color)
    x.XFillRectangle(display, window, gc, int(left*width), int(top*height),
                     int(w*width), int(h*height))

rect(.08, .13, .14, .14, 0x18E0CA)
x.XSetForeground(display, gc, light)
label = b'ROMPER STREAM PROBE'
x.XDrawString(display, window, gc, int(.27*width), int(.20*height), label, len(label))
x.XSync(display, 0)
interfaces = json.loads(subprocess.check_output(['ip', '-j', 'address', 'show', 'dev', 'tailscale0']))
addresses = [info['local'] for interface in interfaces for info in interface['addr_info']]
print('ready', width, height, os.environ['ROMPER_PROBE_MEDIA_PORT'], *addresses, flush=True)
start = time.monotonic()
last, clicks = -1, 0
try:
    while time.monotonic() - start < 120:
        if select.select([sys.stdin], [], [], 1 / 240)[0]:
            if not sys.stdin.readline():
                break
            current = size()
            if current != (width, height):
                sys.exit('the display resized during this scene')
            with open('/proc/stat') as stats:
                cpu = stats.readline().strip()
            print(cpu, clicks, flush=True)
        while x.XPending(display):
            event = (C.c_long * 24)()
            x.XNextEvent(display, event)
            if C.cast(event, C.POINTER(I))[0] == 4:
                clicks += 1
        tick = int((time.monotonic() - start) * 60)
        if tick == last:
            continue
        last = tick
        counter = (tick % 256) ^ ((tick % 256) >> 1)
        for bit in range(8):
            rect(.115 + .1*bit, .35, .07, .20, light if counter & (1 << bit) else dark)
        rect(.42, .62, .16, .18, light if clicks % 2 else dark)
        rect(.08, .86, .84, .05, background)
        rect(.08 + (tick % 60) / 80, .86, .075, .05, 0xE89843)
        x.XSync(display, 0)
finally:
    x.XCloseDisplay(display)
"""

TRACK_PEERS = """
window.romperPeers = [];
window.RTCPeerConnection = new Proxy(window.RTCPeerConnection, {
    construct(target, args) {
        const peer = Reflect.construct(target, args);
        window.romperPeers.push(peer);
        return peer;
    },
});
"""

WEBRTC_STATS = """
async () => {
    for (const peer of window.romperPeers) {
        const stats = await peer.getStats();
        const reports = [...stats.values()];
        const video = reports.find(s => s.type === 'inbound-rtp' && s.kind === 'video');
        const transport = reports.find(s => s.type === 'transport' && s.selectedCandidatePairId);
        const pair = stats.get(transport?.selectedCandidatePairId);
        const local = stats.get(pair?.localCandidateId);
        const remote = stats.get(pair?.remoteCandidateId);
        if (video?.framesDecoded && local && remote) {
            return {
                decoded: video.framesDecoded, local: local.candidateType, remote: remote.candidateType,
                protocol: remote.protocol, address: remote.address, port: remote.port,
            };
        }
    }
    return null;
}
"""


class ProbeError(RuntimeError):
    pass


def png_pixels(data: bytes, points):
    width, height, depth, color, _, _, interlace = struct.unpack_from(
        ">IIBBBBB", data, 16
    )
    if depth != 8 or color not in (2, 6) or interlace:
        raise ProbeError("Chrome returned an unsupported compositor PNG")
    channels = 3 if color == 2 else 4
    compressed = []
    pos = 8
    while pos < len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        if kind == b"IDAT":
            compressed.append(data[pos + 8 : pos + 8 + length])
        pos += length + 12
    raw = zlib.decompress(b"".join(compressed))
    locations = [(int(x * width), int(y * height)) for x, y in points]
    stride = width * channels + 1
    row_width = (max(x for x, _ in locations) + 1) * channels
    prev = bytes(row_width)
    pixels = {}
    for y in range(max(y for _, y in locations) + 1):
        method = raw[y * stride]
        row = bytearray(raw[y * stride + 1 : y * stride + 1 + row_width])
        if method:
            for i, value in enumerate(row):
                left = row[i - channels] if i >= channels else 0
                up = prev[i]
                if method == 1:
                    delta = left
                elif method == 2:
                    delta = up
                elif method == 3:
                    delta = (left + up) // 2
                elif method == 4:
                    corner = prev[i - channels] if i >= channels else 0
                    a, b, c = (
                        abs(up - corner),
                        abs(left - corner),
                        abs(left + up - 2 * corner),
                    )
                    delta = left if a <= min(b, c) else up if b <= c else corner
                else:
                    raise ProbeError("Chrome returned an unsupported PNG filter")
                row[i] = (value + delta) & 255
        for x, point_y in locations:
            if y == point_y:
                pixels[x, y] = tuple(row[x * channels : x * channels + 3])
        prev = row
    return [pixels[point] for point in locations]


MARKERS = [(0.15, 0.20), *((0.15 + 0.10 * bit, 0.45) for bit in range(8)), (0.50, 0.71)]


def scene_markers(png: bytes, points=MARKERS):
    (red, green, blue), *bits, click = png_pixels(png, points)
    if not (red < 100 and green > 140 and blue > 120):
        return None
    return sum((rgb[0] > 128) << bit for bit, rgb in enumerate(bits)), click[0] > 128


@dataclass(frozen=True)
class Frame:
    time: float
    marks: tuple[int, bool] | None


class Compositor:
    def __init__(self, page):
        self.page = page
        self.cdp = page.context.new_cdp_session(page)
        self.frames: list[Frame] = []
        self.clicks: list[float] = []
        self.error = None

    def receive(self, event):
        from playwright.sync_api import Error

        try:
            marks = scene_markers(base64.b64decode(event["data"]))
            self.frames.append(Frame(event["metadata"]["timestamp"], marks))
        except (KeyError, ValueError, IndexError, struct.error, zlib.error, ProbeError):
            self.error = "Chrome returned an unreadable compositor frame"
        finally:
            try:
                self.cdp.send(
                    "Page.screencastFrameAck", {"sessionId": event["sessionId"]}
                )
            except Error:
                self.error = (
                    self.error or "Chrome did not acknowledge a compositor frame"
                )

    def start(self):
        self.cdp.on("Page.screencastFrame", self.receive)
        self.page.expose_function(
            "romperProbeClick", lambda stamp: self.clicks.append(stamp)
        )
        self.page.evaluate("""() => {
            document.addEventListener('mousedown', event => {
                window.romperProbeClick((performance.timeOrigin + event.timeStamp) / 1000);
            }, true);
        }""")
        self.cdp.send(
            "Page.startScreencast",
            {
                "format": "png",
                "maxWidth": 160,
                "maxHeight": 100,
                "everyNthFrame": 1,
            },
        )

    def close(self):
        self.cdp.remove_listener("Page.screencastFrame", self.receive)
        try:
            self.cdp.send("Page.stopScreencast")
        finally:
            self.cdp.detach()

    def wait(self, condition, seconds: float, failure: str):
        deadline = time.monotonic() + seconds
        while True:
            if self.error:
                raise ProbeError(self.error)
            if condition():
                return
            if time.monotonic() >= deadline:
                raise ProbeError(failure)
            self.page.wait_for_timeout(20)

    def click(self):
        previous = next(
            (frame.marks for frame in reversed(self.frames) if frame.marks), None
        )
        if not previous:
            raise ProbeError("the synthetic scene disappeared before a click")
        old_count = len(self.clicks)
        first = len(self.frames)
        self.page.mouse.click(
            VIEWPORT["width"] / 2,
            VIEWPORT["height"] / 2,
        )

        def response():
            if len(self.clicks) != old_count + 1:
                return None
            clicked = self.clicks[-1]
            return next(
                (
                    frame
                    for frame in self.frames[first:]
                    if frame.time >= clicked
                    and frame.marks
                    and frame.marks[1] != previous[1]
                ),
                None,
            )

        self.wait(response, 2, "Chrome did not display the synthetic click response")
        return (response().time - self.clicks[-1]) * 1000

    def count(self, start: float, end: float) -> tuple[int, int]:
        count = missing = 0
        previous = None
        for frame in self.frames:
            if not start <= frame.time < end:
                continue
            if frame.marks is None:
                missing += 1
            else:
                counter, _ = frame.marks
                if counter != previous:
                    count += 1
                previous = counter
        return count, missing

    def save(self, path: Path):
        data = self.page.screenshot(timeout=10_000)
        if scene_markers(data) is None:
            raise ProbeError("the screenshot does not show the synthetic scene")
        path.write_bytes(data)


@dataclass(frozen=True)
class Peer:
    protocol: str
    local_candidate: str
    remote_candidate: str
    remote_port: int
    decoded_frames: int


@dataclass(frozen=True)
class Sample:
    frames: int
    clicks: int
    fps: float
    delay_ms: float
    cpu_pct: float
    screen: tuple[int, int]
    peer: Peer | None = None


def line(process: subprocess.Popen) -> str:
    if not select.select([process.stdout], [], [], 10)[0]:
        raise ProbeError("the X11 scene stopped responding")
    response = process.stdout.readline()
    if not response:
        raise ProbeError("the X11 scene exited")
    return response


@contextmanager
def scene(host: str):
    launch = (
        'source /etc/romper/romper.env; exec runuser -u romper -- env DISPLAY="$ROMPER_DISPLAY" '
        'XAUTHORITY=/run/romper/Xauthority ROMPER_PROBE_MEDIA_PORT="$ROMPER_FAST_MEDIA_PORT" '
        "python3 -u -c " + shlex.quote(SCENE)
    )
    command = shlex.join(["sudo", "-n", "bash", "-c", launch])
    process = subprocess.Popen(
        [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "--",
            host,
            command,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        try:
            prefix, width, height, port, *addresses = line(process).split()
            assert prefix == "ready" and addresses
            size = (int(width), int(height))
            media_port = int(port)
            tailnet = {ip_address(address) for address in addresses}
        except (ValueError, AssertionError):
            raise ProbeError(
                "the X11 scene or tailnet interface did not start"
            ) from None
        yield process, size, tailnet, media_port
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()


def host_sample(process: subprocess.Popen) -> tuple[int, int, int]:
    try:
        process.stdin.write("sample\n")
        process.stdin.flush()
    except BrokenPipeError:
        raise ProbeError("the X11 scene exited before the CPU readback") from None
    try:
        prefix, *fields, clicks = line(process).split()
        ticks = [int(value) for value in fields[:8]]
        assert prefix == "cpu" and len(ticks) == 8
        return sum(ticks), ticks[3] + ticks[4], int(clicks)
    except (ValueError, AssertionError):
        raise ProbeError("the X11 scene returned invalid counters") from None


def peer_stats(page, tailnet, media_port: int) -> Peer:
    stats = page.evaluate(WEBRTC_STATS)
    try:
        valid = (
            stats
            and ip_address(stats["address"]) in tailnet
            and stats["protocol"] == "udp"
            and stats["port"] == media_port
            and stats["local"] != "relay"
            and stats["remote"] != "relay"
        )
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ProbeError(
            "Chrome did not receive direct WebRTC video on HOST's configured tailnet UDP port"
        )
    return Peer(
        stats["protocol"],
        stats["local"],
        stats["remote"],
        stats["port"],
        stats["decoded"],
    )


def run_lane(browser, args, lane: str, url: str, screenshot: Path | None) -> Sample:
    from playwright.sync_api import Error

    stage = "opening Chrome"
    try:
        context = browser.new_context(
            viewport=VIEWPORT,
            device_scale_factor=1,
            storage_state=args.storage_state if lane == "websockets" else None,
        )
        observer = None
        try:
            page = context.new_page()
            if lane == "webrtc":
                page.add_init_script(TRACK_PEERS)
            stage = "opening the stream"
            response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            if not response or not response.ok:
                raise ProbeError("the stream did not return a successful HTTP response")
            stage = "waiting for video"
            page.wait_for_function(
                WEBRTC_STATS if lane == "webrtc" else "window.fps > 0",
                timeout=45_000,
            )
            page.wait_for_timeout(3_000)
            with scene(args.host) as (process, size, tailnet, media_port):
                stage = "waiting for the synthetic scene in the stream"
                observer = Compositor(page)
                observer.start()
                observer.wait(
                    lambda: observer.frames and observer.frames[-1].marks,
                    15,
                    "Chrome's compositor did not display the synthetic scene",
                )
                peer_before = (
                    peer_stats(page, tailnet, media_port) if lane == "webrtc" else None
                )
                stage = "reading the initial host CPU counters"
                total_before, idle_before, clicks_before = host_sample(process)
                stage = "sampling displayed frames and clicking the synthetic scene"
                start = page.evaluate(
                    "(performance.timeOrigin + performance.now()) / 1000"
                )
                elapsed_from = time.monotonic()
                delays = []
                for index in range(CLICKS):
                    deadline = elapsed_from + (index + 1) * 5
                    observer.wait(
                        lambda deadline=deadline: time.monotonic() >= deadline,
                        8,
                        "the click schedule stalled",
                    )
                    delays.append(observer.click())
                end = elapsed_from + SECONDS
                observer.wait(
                    lambda: time.monotonic() >= end, 12, "the scene timer stalled"
                )
                stage = "reading the final frame, input and CPU counts"
                frames, missing = observer.count(start, start + SECONDS)
                total_after, idle_after, clicks_after = host_sample(process)
                total, idle = total_after - total_before, idle_after - idle_before
                clicks = clicks_after - clicks_before
                if (
                    not frames
                    or missing
                    or clicks != CLICKS
                    or len(delays) != CLICKS
                    or not 0 <= idle <= total
                    or not total
                ):
                    raise ProbeError(
                        f"invalid counts: {frames} frames, {clicks} host clicks, "
                        f"{len(delays)} delays, {missing} samples without the scene"
                    )
                peer = peer_stats(page, tailnet, media_port) if peer_before else None
                if peer and peer.decoded_frames <= peer_before.decoded_frames:
                    raise ProbeError(
                        "Chrome did not decode additional WebRTC video during the run"
                    )
                if screenshot:
                    stage = "capturing the synthetic scene"
                    observer.save(screenshot)
                return Sample(
                    frames,
                    clicks,
                    frames / SECONDS,
                    statistics.median(delays),
                    100 * (total - idle) / total,
                    size,
                    peer,
                )
        finally:
            try:
                if observer is not None:
                    observer.close()
            finally:
                context.close()
    except Error:
        raise ProbeError(f"Chrome failed while {stage}") from None


def summarize(samples: list[Sample]) -> tuple[float, float, float]:
    return (
        statistics.median(sample.fps for sample in samples),
        statistics.median(sample.delay_ms for sample in samples),
        max(sample.cpu_pct for sample in samples),
    )


def spread(samples: list[Sample], key: str) -> float:
    values = [getattr(sample, key) for sample in samples]
    return max(values) - min(values)


def compare(browser, args) -> int:
    measurements: dict[str, list[Sample]] = {"websockets": [], "webrtc": []}
    urls = {"websockets": args.websocket_url, "webrtc": args.webrtc_url}
    expected_size = None
    print(f"CPU budget: {args.cpu_budget:g}% of all host cores", flush=True)
    for run in range(1, args.runs + 1):
        for lane, url in urls.items():
            try:
                screenshot = args.out / f"{lane}.png" if run == 1 else None
                sample = run_lane(browser, args, lane, url, screenshot)
            except ProbeError as error:
                raise ProbeError(f"{lane} run {run}: {error}") from None
            expected_size = expected_size or sample.screen
            if sample.screen != expected_size:
                raise ProbeError("the two lanes ran at different desktop resolutions")
            measurements[lane].append(sample)
            print(
                f"{lane} run {run}: {sample.frames} observed frames in {SECONDS}s, "
                f"{sample.clicks} inputs, {sample.fps:.2f} fps, "
                f"{sample.delay_ms:.2f} ms median input delay, {sample.cpu_pct:.2f}% host CPU, "
                f"{sample.screen[0]}x{sample.screen[1]}",
                flush=True,
            )
            if peer := sample.peer:
                print(
                    f"WebRTC media: {peer.protocol}, {peer.local_candidate} to {peer.remote_candidate}, "
                    f"remote port {peer.remote_port}, HOST tailnet address matched, "
                    f"{peer.decoded_frames} total frames decoded",
                    flush=True,
                )
    main_fps, main_delay, _ = summarize(measurements["websockets"])
    fast_fps, fast_delay, fast_cpu = summarize(measurements["webrtc"])
    improved = fast_fps > main_fps and fast_delay < main_delay
    separated = fast_fps - main_fps > max(
        spread(samples, "fps") for samples in measurements.values()
    ) and main_delay - fast_delay > max(
        spread(samples, "delay_ms") for samples in measurements.values()
    )
    if args.runs < REPEATS:
        verdict = "INCONCLUSIVE"
        print(f"Run at least {REPEATS} pairs before deciding whether to keep the lane.")
    elif not improved or fast_cpu > args.cpu_budget:
        verdict = "REJECT"
    elif not separated:
        verdict = "INCONCLUSIVE"
        print("The difference fits within the variation between runs.")
    else:
        verdict = "KEEP"
    report = {
        "seconds_per_run": SECONDS,
        "viewport": VIEWPORT,
        "cpu_budget_pct": args.cpu_budget,
        "runs": {
            lane: [asdict(sample) for sample in samples]
            for lane, samples in measurements.items()
        },
        "verdict": verdict,
    }
    (args.out / "stream-probe.json").write_text(json.dumps(report, indent=2) + "\n")
    for lane, samples in measurements.items():
        fps, delay, cpu = summarize(samples)
        print(
            f"{lane}: {fps:.2f} median fps, {delay:.2f} ms median input delay, {cpu:.2f}% peak run-average host CPU"
        )
    print(verdict)
    return {"KEEP": 0, "REJECT": 1, "INCONCLUSIVE": 2}[verdict]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="[mac] Compare two Selkies streams over alternating 60-second scenes."
    )
    parser.add_argument(
        "host", metavar="HOST", help="SSH destination for the romper Ubuntu host"
    )
    parser.add_argument(
        "--websocket-url", required=True, help="the main lane's browser URL"
    )
    parser.add_argument(
        "--webrtc-url", required=True, help="the fast lane's Tailscale HTTPS URL"
    )
    parser.add_argument(
        "--cpu-budget",
        required=True,
        type=float,
        metavar="PERCENT",
        help="maximum average host CPU per fast-lane run, as a percent of all cores",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        metavar="DIR",
        help="private directory for JSON results and scene screenshots",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=REPEATS,
        metavar="N",
        help=f"alternating runs per lane (default: {REPEATS}, fewer are diagnostic)",
    )
    parser.add_argument(
        "--storage-state",
        type=Path,
        metavar="FILE",
        help="private Playwright login state for the main lane",
    )
    args = parser.parse_args()
    if (
        not math.isfinite(args.cpu_budget)
        or not 0 < args.cpu_budget <= 100
        or args.runs < 1
    ):
        parser.error("provide a CPU budget in (0, 100] and a positive run count")
    try:
        main_url, fast_url = map(urlsplit, (args.websocket_url, args.webrtc_url))
        valid = (
            all(
                url.hostname
                and url.username is None
                and not url.query
                and not url.fragment
                for url in (main_url, fast_url)
            )
            and fast_url.scheme == "https"
            and (
                main_url.scheme == "https"
                or main_url.scheme == "http"
                and main_url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
    except ValueError:
        valid = False
    if not valid:
        parser.error(
            "use HTTPS URLs without credentials, or a local HTTP relay for the main lane"
        )
    os.umask(0o077)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.out.stat().st_mode & 0o077 or any(args.out.iterdir()):
        parser.error("provide an empty private output directory")
    try:
        from playwright.sync_api import Error, sync_playwright
    except ModuleNotFoundError:
        print(
            "INCONCLUSIVE: run the probe with uv run --locked --group smoke",
            file=sys.stderr,
        )
        return 2

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            try:
                return compare(browser, args)
            finally:
                browser.close()
    except ProbeError as error:
        print(f"INCONCLUSIVE: {error}", file=sys.stderr)
        return 2
    except Error:
        print("INCONCLUSIVE: could not run Chrome", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

"""Drive the romper desktop stream in Chrome and check what it shows.

Run it on the Mac after ./setup HOST:

    uv run --group smoke python tests/stream_smoke.py HOST --out DIR

It loads the stream at 1280x800, at 2830x1606, and at 2830x1606 on a 2x
display, which asks for a screen larger than the maximum. For each one it
waits for video frames, reads the X screen size back over SSH and saves a
screenshot. Then it clicks the terminal in the dock, types
`sudo -n true && touch ~/proof-sudo`, and reads the file back over SSH.

romper's loopback firewall admits only the romper and romper-tunnel accounts,
so a plain `ssh -L`, which connects as your SSH user, is refused. This script
instead relays each browser connection through `ssh HOST sudo -u romper`. It
needs Google Chrome on the Mac and sudo for your SSH user on the host.
"""

import argparse
import asyncio
import contextlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.async_api import async_playwright

# As romper's setup: a connection that dies quietly fails instead of hanging.
OPTIONS = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ServerAliveInterval=30",
    "-o",
    "ServerAliveCountMax=6",
)

# Copies bytes between stdin/stdout and the stream port, as the romper user.
RELAY = """
import os, socket, sys, threading
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
def up():
    while data := os.read(0, 65536):
        s.sendall(data)
    s.shutdown(socket.SHUT_WR)
threading.Thread(target=up, daemon=True).start()
while data := s.recv(65536):
    os.write(1, data)
"""
X_ENV = "env DISPLAY=:77 XAUTHORITY=/run/romper/Xauthority"
CASES = (("1280x800", 1280, 800, 1), ("2830x1606", 2830, 1606, 1))
LARGE = ("2830x1606-at-2x", 2830, 1606, 2)
COMMAND = "sudo -n true && touch ~/proof-sudo"


def fit(width: int, height: int, max_width: int, max_height: int) -> tuple[int, int]:
    if width <= max_width and height <= max_height:
        return width, height
    if width * max_height >= height * max_width:
        width, height = max_width, height * max_width // width
    else:
        width, height = width * max_height // height, max_height
    return max(2, width - width % 2), max(2, height - height % 2)


class Host:
    """SSH to the host over one shared connection."""

    def __init__(self, host: str, control: Path):
        self.host = host
        self.control = str(control)
        self.master: subprocess.Popen | None = None

    def base(self) -> list[str]:
        return ["ssh", "-T", *OPTIONS, "-S", self.control, self.host]

    def open(self) -> None:
        self.master = subprocess.Popen(
            ["ssh", "-M", "-N", "-T", *OPTIONS, "-o", "ControlPersist=no"]
            + ["-S", self.control, self.host]
        )
        for _ in range(100):
            check = subprocess.run(
                ["ssh", "-S", self.control, "-O", "check", self.host],
                capture_output=True,
                check=False,
            )
            if check.returncode == 0:
                return
            if self.master.poll() is not None:
                raise SystemExit("ssh to the host failed")
            time.sleep(0.1)
        raise SystemExit("ssh to the host did not connect")

    def close(self) -> None:
        if self.master and self.master.poll() is None:
            self.master.terminate()
            self.master.wait(timeout=10)

    def run(self, command: str) -> str:
        result = subprocess.run(
            [*self.base(), command],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if result.returncode:
            raise SystemExit(f"{command!r} failed on the host: {result.stderr.strip()}")
        return result.stdout

    def as_romper(self, command: str) -> str:
        return self.run(f"sudo -n -u romper {command}")

    def screen_size(self) -> tuple[int, int]:
        output = self.as_romper(f"{X_ENV} xrandr --current")
        match = re.search(r"current (\d+) x (\d+)", output)
        if not match:
            raise SystemExit(f"xrandr gave no screen size: {output!r}")
        return int(match[1]), int(match[2])

    def windows(self) -> str:
        return self.as_romper(f"{X_ENV} xwininfo -root -tree")


async def pump(source, sink) -> None:
    with contextlib.suppress(ConnectionError, BrokenPipeError):
        while data := await source.read(65536):
            sink.write(data)
            await sink.drain()
    with contextlib.suppress(OSError, RuntimeError):
        if sink.can_write_eof():
            sink.write_eof()


async def relay_server(host: Host, port: int) -> asyncio.Server:
    command = f"sudo -n -u romper python3 -c {shlex.quote(RELAY)} {port}"

    async def handle(reader, writer):
        process = await asyncio.create_subprocess_exec(
            *host.base(),
            command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        await asyncio.gather(pump(reader, process.stdin), pump(process.stdout, writer))
        writer.close()
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        await process.wait()

    return await asyncio.start_server(handle, "127.0.0.1", 0)


async def wait_for_frames(page, seconds: float = 45) -> dict:
    deadline = time.monotonic() + seconds
    state = {}
    while time.monotonic() < deadline:
        state = await page.evaluate(
            """() => {
                const canvas = document.getElementById("videoCanvas");
                return {
                    fps: window.fps || 0,
                    open: Boolean(window.stream_stats && window.stream_stats.open),
                    waiting: document.body.innerText.includes("Waiting for stream"),
                    canvas: canvas ? [canvas.width, canvas.height] : null,
                };
            }"""
        )
        if state["fps"] > 0 and not state["waiting"]:
            return state
        await asyncio.sleep(0.5)
    raise SystemExit(f"no video frames arrived: {state}")


async def wait_for_size(host: Host, expected: tuple[int, int], seconds: float = 30):
    deadline = time.monotonic() + seconds
    size = host.screen_size()
    while time.monotonic() < deadline:
        size = host.screen_size()
        if all(abs(a - b) <= 16 for a, b in zip(size, expected, strict=True)):
            return size
        await asyncio.sleep(0.5)
    raise SystemExit(f"the X screen is {size}, expected about {expected}")


def dock_terminal(windows: str, screen: tuple[int, int]) -> tuple[int, int]:
    """The centre of the dock's first launcher, the terminal."""
    for line in windows.splitlines():
        if "xfce4-panel" not in line:
            continue
        match = re.search(r"(\d+)x(\d+)[+-]\d+[+-]\d+\s+\+(-?\d+)\+(-?\d+)\s*$", line)
        if not match:
            continue
        width, height, x, y = map(int, match.groups())
        if height >= 40 and y + height >= screen[1] - 2 and width < screen[0] // 2:
            return x + height // 2, y + height // 2
    raise SystemExit("the dock was not found on the screen")


async def check(browser, url: str, host: Host, case, limits, out: Path) -> tuple:
    name, width, height, scale = case
    context = await browser.new_context(
        viewport={"width": width, "height": height}, device_scale_factor=scale
    )
    page = await context.new_page()
    await page.goto(url)
    state = await wait_for_frames(page)
    expected = fit(width * scale, height * scale, *limits)
    size = await wait_for_size(host, expected)
    await asyncio.sleep(2)
    await page.screenshot(path=out / f"{name}.png")
    result = {"viewport": [width, height], "scale": scale, "expected_screen": expected}
    result |= {"screen": size, **state}
    print(f"PASS {name}: {state['fps']} fps, X screen {size[0]}x{size[1]}")
    return page, context, result


async def main(args) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    limits = (args.max_width, args.max_height)
    results = {}
    with tempfile.TemporaryDirectory(prefix="romper-smoke-") as temp:
        host = Host(args.host, Path(temp) / "ssh")
        host.open()
        try:
            host.as_romper("rm -f /home/romper/proof-sudo")
            server = await relay_server(host, args.port)
            port = server.sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}/"
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    channel="chrome", headless=not args.headed
                )
                for case in (LARGE, *CASES):
                    page, context, results[case[0]] = await check(
                        browser, url, host, case, limits, out
                    )
                    if case is not CASES[-1]:
                        await context.close()
                screen = host.screen_size()
                x, y = dock_terminal(host.windows(), screen)
                await page.mouse.click(x, y)
                for _ in range(40):
                    if "xfce4-terminal" in host.windows().lower():
                        break
                    await asyncio.sleep(0.5)
                await asyncio.sleep(2)
                await page.screenshot(path=out / "terminal-open.png")
                await page.keyboard.type(COMMAND, delay=40)
                await page.keyboard.press("Enter")
                await asyncio.sleep(3)
                await page.screenshot(path=out / "terminal-typed.png")
                await browser.close()
            server.close()
            # As romper: other accounts cannot look inside its home folder.
            proof = host.as_romper("stat -c '%U %a %n' /home/romper/proof-sudo || true")
            results["proof_sudo"] = proof.strip() or "missing"
        finally:
            host.close()
    (out / "stream-smoke.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"proof-sudo: {results['proof_sudo']}")
    return 0 if results["proof_sudo"].startswith("romper ") else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host", help="SSH destination, as user@host")
    parser.add_argument("--out", required=True, help="folder for screenshots")
    parser.add_argument("--port", type=int, default=8780, help="stream port")
    parser.add_argument("--max-width", type=int, default=3840)
    parser.add_argument("--max-height", type=int, default=2160)
    parser.add_argument("--headed", action="store_true", help="show the browser")
    sys.exit(asyncio.run(main(parser.parse_args())))

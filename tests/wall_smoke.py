"""[mac] Drive the machine wall in Chrome and check it against its sources.

    uv run --locked --group smoke python tests/wall_smoke.py --local --out DIR
    uv run --locked --group smoke python tests/wall_smoke.py HOST --out DIR

--local serves the real app on loopback with a fake wall whose capture returns
a new PNG on every call. It checks every theme at 1440, 1024 and 390 pixels
wide, then requires a hidden tab to stop asking for thumbnails.

HOST relays each browser connection through `ssh HOST sudo -u romper` to the
web port, as tests/stream_smoke.py does. It checks the capture time, the
image, health, backup, usage and every installed agent against independent
readbacks over SSH. It starts any installed agent that is not running, then
stops only the processes and tmux server it started. It needs sudo for your
SSH user on the host.
"""

import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import mss.tools
from playwright.sync_api import sync_playwright
from stream_smoke import RELAY, Host
from usage_ui_smoke import check_contrast, check_layout, watch

SIZES = {"desktop": (1440, 900), "tablet": (1024, 768), "phone": (390, 844)}
THEMES = ("paper", "night", "carbon")
UNTRUSTED = '<img src=x onerror="window.__xss=1">'
THUMBNAIL = "/romper/api/wall/machines/host/thumbnail"
TMUX = f"romper-wall-proof-{os.getpid()}"


def fetch(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.loads(response.read())


def open_wall(browser, url: str, size: tuple[int, int], theme: str):
    context = browser.new_context(viewport={"width": size[0], "height": size[1]})
    context.add_init_script(
        f"try{{localStorage.setItem('romper-usage-theme','{theme}')}}catch(e){{}}"
    )
    page = context.new_page()
    problems = watch(page)
    page.goto(url + "/romper/")
    page.locator("#wall[aria-busy='false']").wait_for(timeout=30000)
    page.locator("time[data-captured-at]").wait_for(timeout=30000)
    return context, page, problems


def captured(page) -> str:
    return page.locator("time[data-captured-at]").first.get_attribute(
        "data-captured-at"
    )


def capture_advances(page, label: str) -> tuple[str, str]:
    first = captured(page)
    time.sleep(6)
    deadline = time.monotonic() + 15
    while (second := captured(page)) == first and time.monotonic() < deadline:
        time.sleep(0.5)
    assert second > first, f"{label}: capture time advances ({first} then {second})"
    return first, second


def image(page) -> dict:
    return page.evaluate(
        """() => {
          const img = document.querySelector('.thumb img');
          const canvas = document.createElement('canvas');
          canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
          const g = canvas.getContext('2d'); g.drawImage(img, 0, 0);
          const data = g.getImageData(0, 0, canvas.width, canvas.height).data;
          const colors = new Set();
          for (let i = 0; i < data.length && colors.size < 50; i += 4 * 97)
            colors.add(data[i] + ',' + data[i + 1] + ',' + data[i + 2]);
          return {width: img.naturalWidth, height: img.naturalHeight, colors: colors.size};
        }"""
    )


def check_page(page, label: str, problems: list[str]) -> None:
    check_layout(page, label)
    check_contrast(page, label)
    assert page.evaluate("window.__xss") is None, f"{label}: no markup ran"
    hrefs = page.eval_on_selector_all(
        "a.open, a.thumb", "els => els.map(e => e.getAttribute('href'))"
    )
    assert hrefs == ["/", "/"], f"{label}: desktop links point at / ({hrefs})"
    assert not problems, f"{label}: no console or CSP errors {problems}"


class Fake:
    def __init__(self):
        self.calls = 0
        self.broken = False
        self.slow = False
        self.usage = {"tokens": 1534200, "cost_usd": "4.12", "cost_complete": False}

    def capture(self) -> bytes:
        if self.broken:
            raise OSError("synthetic capture failure")
        self.calls += 1
        shade = (self.calls * 37) % 200
        row = bytes((shade, 120, 200 - shade)) * 320 + bytes((20, 20, 20)) * 320
        return mss.tools.to_png(row * 360, (640, 360))

    def wall(self):
        from romper.wall import Wall

        def broken():
            raise OSError("synthetic missing source")

        def health():
            if self.slow:
                time.sleep(2)
            return {
                "cpu_percent": 12.5,
                "memory_used_bytes": 6 * 2**30,
                "memory_total_bytes": 16 * 2**30,
            }

        return Wall(
            readers={
                "health": health,
                "agents": lambda: [
                    {"id": "claude-code", "name": "Claude Code"},
                    {"id": "proof", "name": UNTRUSTED},
                ],
                "usage": lambda: {
                    "day": datetime.now(UTC).strftime("%Y-%m-%d"),
                    **self.usage,
                },
                "backup": broken,
            },
            capture=self.capture,
        )


def serve_local(fake: Fake):
    import uvicorn

    from romper.web.server import create_app

    with tempfile.TemporaryDirectory(prefix="romper-wall-") as scratch:
        app = create_app(Path(scratch) / "usage.sqlite3", wall=fake.wall())
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert time.monotonic() < deadline, "local wall server started"
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, f"http://127.0.0.1:{port}"


VISIBILITY = """
let visibility = 'visible';
Object.defineProperty(document, 'visibilityState', {get: () => visibility});
Object.defineProperty(document, 'hidden', {get: () => visibility !== 'visible'});
window.setVisibility = value => {
  visibility = value;
  document.dispatchEvent(new Event('visibilitychange'));
};
"""


def hidden_tab_stops_thumbnails(browser, url: str) -> dict:
    # Playwright reports every tab as visible, so the page's own visibility
    # state is replaced and the real visibilitychange event is sent.
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_init_script(VISIBILITY)
    page = context.new_page()
    page.goto(url + "/romper/")
    page.locator("time[data-captured-at]").wait_for(timeout=30000)
    requests = []
    page.on("request", lambda r: THUMBNAIL in r.url and requests.append(r.url))
    page.evaluate("setVisibility('hidden')")
    time.sleep(12)
    hidden = len(requests)
    page.evaluate("setVisibility('visible')")
    time.sleep(3)
    resumed = len(requests) - hidden
    context.close()
    assert hidden == 0, f"no thumbnail requests while hidden ({hidden})"
    assert resumed > 0, "thumbnail requests resume when visible again"
    return {"hidden_requests": hidden, "resumed_requests": resumed, "emulated": True}


def hiding_during_first_load_captures_nothing(browser, url: str, fake: Fake) -> int:
    fake.slow = True
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_init_script(
        VISIBILITY + "setTimeout(() => setVisibility('hidden'), 400);"
    )
    page = context.new_page()
    requests = []
    page.on("request", lambda r: THUMBNAIL in r.url and requests.append(r.url))
    with page.expect_response(lambda r: r.url.endswith("/romper/api/wall")):
        page.goto(url + "/romper/")
    time.sleep(6)
    context.close()
    fake.slow = False
    assert not requests, (
        f"no capture when hidden before the first load ends ({requests})"
    )
    return len(requests)


def failed_thumbnail_shows_the_alert(browser, url: str, fake: Fake) -> dict:
    context, page, _ = open_wall(browser, url, SIZES["desktop"], "paper")
    alert = page.locator("#error")
    fake.broken = True
    alert.wait_for(state="visible", timeout=15000)
    text = alert.inner_text()
    kept = page.locator(".thumb img").is_visible()
    fake.broken = False
    alert.wait_for(state="hidden", timeout=15000)
    context.close()
    assert kept, "the last good thumbnail stays on screen"
    return {"alert": text, "image_kept": kept, "alert_cleared": True}


def sub_cent_cost_is_not_zero(browser, url: str, fake: Fake) -> str:
    fake.usage = {"tokens": 1200, "cost_usd": "0.004", "cost_complete": True}
    context, page, _ = open_wall(browser, url, SIZES["desktop"], "paper")
    today = page.locator(".tile", has_text="Today").inner_text()
    context.close()
    fake.usage = {"tokens": 1534200, "cost_usd": "4.12", "cost_complete": False}
    assert "<$0.01" in today and "$0.00" not in today, f"sub-cent cost ({today!r})"
    return "<$0.01"


def run_local(args) -> dict:
    out = Path(args.out)
    fake = Fake()
    server, thread, url = serve_local(fake)
    results = {"mode": "local", "cases": {}}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            for name, size in SIZES.items():
                for theme in THEMES:
                    label = f"{name}-{theme}"
                    context, page, problems = open_wall(browser, url, size, theme)
                    first, second = capture_advances(page, label)
                    backup = page.locator(".tile", has_text="Backup").inner_text()
                    assert "unknown" in backup, f"{label}: a null section shows unknown"
                    agents = page.locator(".tile", has_text="Agents").inner_text()
                    assert UNTRUSTED in agents, f"{label}: agent names render as text"
                    check_page(page, label, problems)
                    page.screenshot(path=out / f"wall-{label}.png", full_page=True)
                    results["cases"][label] = {"first": first, "second": second}
                    context.close()
            results["hidden_tab"] = hidden_tab_stops_thumbnails(browser, url)
            results["hidden_before_first_load"] = (
                hiding_during_first_load_captures_nothing(browser, url, fake)
            )
            results["failed_thumbnail"] = failed_thumbnail_shows_the_alert(
                browser, url, fake
            )
            results["sub_cent_cost"] = sub_cent_cost_is_not_zero(browser, url, fake)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(10)
    results["captures"] = fake.calls
    return results


class Tunnel:
    """A local port whose connections reach a host loopback port as romper."""

    def __init__(self, host: Host, port: int):
        self.host = host
        self.command = f"sudo -n -u romper python3 -c {shlex.quote(RELAY)} {port}"
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.processes: list[subprocess.Popen] = []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            process = subprocess.Popen(
                [*self.host.base(), self.command],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            self.processes.append(process)
            threading.Thread(target=self.up, args=(conn, process), daemon=True).start()
            threading.Thread(
                target=self.down, args=(conn, process), daemon=True
            ).start()

    @staticmethod
    def up(conn, process) -> None:
        try:
            while data := conn.recv(65536):
                process.stdin.write(data)
                process.stdin.flush()
        except OSError:
            pass
        finally:
            process.stdin.close()

    @staticmethod
    def down(conn, process) -> None:
        try:
            while data := process.stdout.read1(65536):
                conn.sendall(data)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self.listener.close()
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def read_systemd(host: Host) -> tuple[bool, dict, dict]:
    from romper.wall import SERVICE_PROPERTIES, TIMER_PROPERTIES, properties

    show = "systemctl show {} --timestamp=utc --property={}"
    configured = host.run(
        "sudo -n grep -cx ROMPER_BACKUP_CONFIGURED=true /etc/romper/romper.env || true"
    ).strip()
    service = properties(
        host.run(show.format("romper-backup.service", SERVICE_PROPERTIES))
    )
    timer = properties(host.run(show.format("romper-backup.timer", TIMER_PROPERTIES)))
    return configured == "1", service, timer


def check_backup(host: Host, url: str) -> dict:
    from romper.wall import backup_state

    for _ in range(3):
        before = read_systemd(host)
        backup = fetch(url + "/romper/api/wall")["machines"][0]["backup"]
        if read_systemd(host) == before:
            expected = backup_state(*before)
            assert backup == expected, f"backup {backup} matches systemd {expected}"
            return {"state": backup["state"], "matches_systemd": True}
    raise AssertionError("backup state stayed stable long enough to compare")


def check_usage(host: Host, url: str) -> dict:
    for _ in range(3):
        before = fetch(url + "/romper/api/wall")["machines"][0]["usage"]
        assert before is not None, "usage is readable"
        day = datetime.fromisoformat(before["day"]).replace(tzinfo=UTC)
        start = day.strftime("%Y-%m-%dT00:00:00Z")
        end = (day + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
        report = json.loads(
            host.as_romper(
                f"romper usage show --start {start} --end {end} --machine host --json"
            )
        )
        totals = report["totals"]
        tokens = sum(
            totals[k] for k in ("input", "output", "cache_read", "cache_write")
        )
        priced = Decimal(totals["priced_usd"])
        complete = totals["cost_usd"] is not None
        expected_cost = str(priced) if complete or priced > 0 else None
        after = fetch(url + "/romper/api/wall")["machines"][0]["usage"]
        if after == before:
            assert before["tokens"] == tokens, "today's tokens match romper usage show"
            assert before["cost_complete"] is complete, (
                "today's cost completeness matches romper usage show"
            )
            assert (before["cost_usd"] is None) == (expected_cost is None), (
                "today's cost matches romper usage show"
            )
            assert (
                before["cost_usd"] is None or Decimal(before["cost_usd"]) == priced
            ), "today's priced subtotal matches romper usage show"
            return {
                "day": before["day"],
                "tokens_match": True,
                "cost_match": True,
                "cost_complete_match": True,
            }
    raise AssertionError("usage stayed stable long enough to compare")


def romper_pids(host: Host) -> set[int]:
    return {int(p) for p in host.run("pgrep -u romper || true").split()}


def stop_run(host: Host, created: list[str], sessions: list[str]) -> None:
    for session in sessions:
        host.run(
            f"sudo -n -H -u romper tmux -L {TMUX} kill-session -t "
            f"{shlex.quote(session)} 2>/dev/null || true"
        )
    if created:
        host.run(f"sudo -n kill -TERM {' '.join(created)} 2>/dev/null || true")


def gui_pids(host: Host, before: set[int], binary: str) -> list[str]:
    target = host.run(f"readlink -f {shlex.quote(binary)}").strip()
    found = []
    for pid in sorted(romper_pids(host) - before):
        exe = host.run(f"sudo -n readlink /proc/{pid}/exe 2>/dev/null || true").strip()
        if exe == target:
            found.append(str(pid))
    return found


def check_agents(
    host: Host, url: str, scratch: str
) -> tuple[dict, list[str], list[str]]:
    from romper import catalog

    commands = {r.id: r.command for r in catalog.load().values() if r.command}
    apps = json.loads(host.as_romper("romper apps list --json"))
    agents = [a for a in apps if a["installed"] and a["id"] != "chrome"]
    listed = {a["id"] for a in fetch(url + "/romper/api/wall")["machines"][0]["agents"]}
    created: list[str] = []
    sessions: list[str] = []
    try:
        for app in agents:
            if app["id"] in listed:
                continue
            if app["kind"] == "gui":
                before = romper_pids(host)
                host.run(
                    f"sudo -n romper apps launch --wait 20 {shlex.quote(app['id'])}"
                )
                created.extend(gui_pids(host, before, app["binary"]))
            else:
                command = shlex.quote(f"bash -lc {shlex.quote(commands[app['id']])}")
                host.run(
                    f"sudo -n -H -u romper tmux -L {TMUX} new-session -d "
                    f"-s {shlex.quote(app['id'])} -x 160 -y 48 "
                    f"-c {shlex.quote(scratch)} {command}"
                )
                sessions.append(app["id"])
        deadline = time.monotonic() + 20
        while True:
            seen = {
                a["id"]
                for a in fetch(url + "/romper/api/wall")["machines"][0]["agents"]
            }
            if all(a["id"] in seen for a in agents) or time.monotonic() > deadline:
                break
            time.sleep(1)
    except BaseException:
        stop_run(host, created, sessions)
        raise
    results = {
        a["id"]: {"listed": a["id"] in seen, "started_by_run": a["id"] not in listed}
        for a in agents
    }
    return results, created, sessions


def run_host(args) -> dict:
    out = Path(args.out)
    results = {"mode": "host"}
    with tempfile.TemporaryDirectory(prefix="romper-wall-") as temp:
        host = Host(args.host, Path(temp) / "ssh")
        host.open()
        tunnel = None
        scratch = None
        created: list[str] = []
        sessions: list[str] = []
        try:
            tunnel = Tunnel(host, args.port)
            url = f"http://127.0.0.1:{tunnel.port}"
            machine = fetch(url + "/romper/api/wall")["machines"][0]
            health = machine["health"]
            mem_kib = host.run("awk '/^MemTotal:/ {print $2}' /proc/meminfo")
            assert health["memory_total_bytes"] == int(mem_kib) * 1024, (
                "memory total matches /proc/meminfo"
            )
            assert 0 <= health["cpu_percent"] <= 100, "cpu percent is from 0 to 100"
            results["health"] = {"memory_total_matches": True, "cpu_in_range": True}
            results["backup"] = check_backup(host, url)
            results["usage"] = check_usage(host, url)
            scratch = host.run("sudo -n -u romper mktemp -d").strip()
            results["agents"], created, sessions = check_agents(host, url, scratch)
            client = host.as_romper(
                f"curl -fsS --max-time 10 http://127.0.0.1:{args.stream_port}/"
            )
            results["stream_serves_client"] = "<html" in client.lower()
            assert results["stream_serves_client"], "the stream port serves the client"
            results["cases"] = {}
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chrome")
                for name, size in SIZES.items():
                    context, page, problems = open_wall(browser, url, size, "paper")
                    first, second = capture_advances(page, name)
                    picture = image(page)
                    assert 0 < picture["width"] <= 640, "thumbnail is at most 640 wide"
                    assert picture["colors"] > 1, "thumbnail has more than one color"
                    check_page(page, name, problems)
                    page.screenshot(path=out / f"wall-host-{name}.png", full_page=True)
                    results["cases"][name] = {
                        "first": first,
                        "second": second,
                        "image": picture,
                    }
                    context.close()
                browser.close()
        finally:
            stop_run(host, created, sessions)
            if scratch:
                host.run(f"sudo -n -u romper rm -rf {shlex.quote(scratch)}")
            if tunnel:
                tunnel.close()
            host.close()
    results["stopped_pids"] = len(created)
    missing = [k for k, v in results["agents"].items() if not v["listed"]]
    assert not missing, f"the wall lists every installed agent (missing {missing})"
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host", nargs="?", help="SSH destination of the host")
    parser.add_argument("--local", action="store_true", help="use a fake wall")
    parser.add_argument("--out", required=True, help="new folder for results")
    parser.add_argument("--port", type=int, default=8783, help="host web port")
    parser.add_argument("--stream-port", type=int, default=8780)
    args = parser.parse_args()
    if args.local == bool(args.host):
        parser.error("give either --local or HOST")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    try:
        results = run_local(args) if args.local else run_host(args)
    except AssertionError as error:
        print(f"FAIL: {error}")
        return 1
    (out / "wall-smoke.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"PASS: {results['mode']} wall smoke; results in wall-smoke.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())

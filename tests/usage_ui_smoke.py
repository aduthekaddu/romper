"""[mac] Drive the usage page on a synthetic ledger across sizes and themes."""

import argparse
import json
import random
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from romper.usage.model import (
    Batch,
    Counts,
    Coverage,
    Quota,
    QuotaWindow,
    Record,
    identity,
)
from romper.usage.store import Ledger

SIZES = {"desktop": (1440, 900), "tablet": (1024, 768), "phone": (390, 844)}
THEMES = ("paper", "night", "carbon")
UNTRUSTED = '<img src=x onerror="window.__xss=1">'
MIX = {
    "host": {
        "claude": (("claude-opus-5-5", 9), ("claude-sonnet-5-5", 4)),
        "codex": (("gpt-5.5", 6),),
        "grok": (("grok-4.6", 2),),
        "opencode": ((UNTRUSTED, 1),),
    },
    "sync-mac": {
        "claude": (("claude-opus-5-5", 5), ("claude-haiku-5-5", 2)),
        "codex": (("gpt-5.5", 3),),
    },
}
COVERAGE = {"claude": "complete", "grok": "complete", "opencode": "complete"}


def seed(database, now):
    rng = random.Random(6)
    ledger = Ledger(database)
    start = (now - timedelta(days=40)).replace(minute=0, second=0, microsecond=0)
    for machine, agents in MIX.items():
        records = []
        hour = start
        while hour < now:
            busy = 0.25 if hour.hour < 7 else 1.0
            for agent, models in agents.items():
                for model, weight in models:
                    if rng.random() > 0.08 * weight * busy:
                        continue
                    scale = rng.uniform(0.3, 2.2)
                    records.append(
                        Record(
                            agent,
                            identity(machine, agent, model, hour.isoformat()),
                            model,
                            hour + timedelta(minutes=rng.randrange(60)),
                            Counts(
                                int(18_000 * scale),
                                int(9_000 * scale),
                                int(420_000 * scale),
                                int(40_000 * scale) if agent == "claude" else 0,
                            ),
                            now,
                        )
                    )
            hour += timedelta(hours=1)
        coverage = tuple(
            Coverage(agent, COVERAGE.get(agent, "partial"), "proof", now)
            for agent in agents
        )
        quotas = ()
        if machine == "host":
            records.append(
                Record(
                    "hermes",
                    identity("hermes"),
                    "hermes-4-405b",
                    None,
                    Counts(812_000, 96_000),
                    now,
                )
            )
            coverage += (Coverage("hermes", "partial", "aggregate-only", now),)
            quotas = (
                Quota(
                    "claude",
                    "known",
                    "statusline",
                    now - timedelta(minutes=4),
                    (
                        QuotaWindow("5h", 62.0, now + timedelta(hours=2)),
                        QuotaWindow("7d", 31.0, now + timedelta(days=3)),
                    ),
                ),
                Quota(
                    "codex",
                    "known",
                    "session",
                    now - timedelta(minutes=20),
                    (QuotaWindow("primary", 91.0, now + timedelta(minutes=38)),),
                ),
            )
        ledger.ingest(machine, Batch(tuple(records), coverage, quotas, now))
    ledger.set_plan("claude", Decimal(200))
    ledger.set_plan("codex", Decimal(20))


def fetch(url):
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.loads(response.read())


def serve(database):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from romper.cli import main; raise SystemExit(main())",
            "usage",
            "serve",
            "--port",
            str(port),
            "--database",
            str(database),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    while True:
        try:
            fetch(url + "/romper/api/usage")
            return process, url
        except (urllib.error.URLError, ConnectionError):
            assert process.poll() is None, "usage server started"
            assert time.monotonic() < deadline, "usage server answered in time"
            time.sleep(0.1)


def money(value):
    return f"${Decimal(value):,.2f}"


def watch(page):
    problems = []
    page.on("pageerror", lambda error: problems.append(f"pageerror: {error}"))
    page.on(
        "console",
        lambda message: (
            message.type == "error" and problems.append(f"console: {message.text}")
        ),
    )
    return problems


def settle(page):
    page.locator("main[aria-busy='false']").wait_for()


def apply(page, action, *arguments):
    with page.expect_response(lambda r: "/romper/api/usage?" in r.url) as response:
        action(*arguments)
    settle(page)
    return response.value.json()


def check_layout(page, label):
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - window.innerWidth"
    )
    assert overflow <= 0, f"{label}: no horizontal page scroll ({overflow}px)"
    clipped = page.evaluate(
        """() => [...document.querySelectorAll('main *')].filter(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && (r.right > innerWidth + 1 || r.left < -1)
              && getComputedStyle(el).position !== 'fixed';
          }).map(el => el.tagName + '.' + el.className).slice(0, 5)"""
    )
    assert not clipped, f"{label}: nothing overflows the viewport {clipped}"


def check_contrast(page, label):
    poor = page.evaluate(
        """() => {
          const parse = c => (c.match(/[\\d.]+/g) || []).map(Number);
          const lum = ([r, g, b]) => {
            const f = v => (v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
            return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
          };
          const backdrop = el => {
            for (; el; el = el.parentElement) {
              const c = parse(getComputedStyle(el).backgroundColor);
              if (c.length === 3 || c[3] > 0.9) return c.slice(0, 3);
            }
            return parse(getComputedStyle(document.body).backgroundColor).slice(0, 3);
          };
          const out = [];
          const walker = document.createTreeWalker(document.querySelector('main'), NodeFilter.SHOW_TEXT);
          for (let node; (node = walker.nextNode());) {
            const el = node.parentElement;
            if (!node.textContent.trim() || !el.getClientRects().length) continue;
            if (el.closest('[aria-hidden="true"]')) continue;
            const a = lum(parse(getComputedStyle(el).color).slice(0, 3));
            const b = lum(backdrop(el));
            const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
            if (ratio < 4.5) out.push(`${node.textContent.trim().slice(0, 24)} ${ratio.toFixed(2)}`);
          }
          return out.slice(0, 6);
        }"""
    )
    assert not poor, f"{label}: text contrast at least 4.5:1 {poor}"


def check_report_regressions(browser, url, out):
    now = datetime(2026, 10, 28, 12, tzinfo=UTC)
    with tempfile.TemporaryDirectory(prefix="romper-ui-reports-") as scratch:
        ledger = Ledger(Path(scratch) / "usage.sqlite3")
        ledger.ingest(
            "host",
            Batch(
                (
                    Record(
                        "claude",
                        identity("coverage-proof"),
                        "claude-sonnet-4-6",
                        now,
                        Counts(100_000),
                        now,
                    ),
                ),
                (
                    Coverage("claude", "complete", "", now),
                    Coverage("codex", "partial", "source-unreadable", now),
                ),
                (),
                now,
            ),
        )
        cases = (
            ("incomplete-total", ledger.report(now=now), "≥$0.30"),
            ("empty-unknown", ledger.report(agent="codex", now=now), "?"),
            ("complete-total", ledger.report(agent="claude", now=now), "$0.30"),
            (
                "partial-month",
                ledger.report(
                    period="month",
                    start="2026-10-15",
                    end="2026-11-01",
                    agent="claude",
                    now=now,
                ),
                "$0.30",
            ),
        )
    failures = []
    for label, report, expected in cases:
        context = browser.new_context(
            viewport={"width": 1440, "height": 900}, reduced_motion="reduce"
        )
        try:
            page = context.new_page()
            problems = watch(page)
            page.route(
                "**/romper/api/usage?**",
                lambda route, _request, report=report: route.fulfill(json=report),
            )
            selection = {
                "period": report["period"],
                "start": report["start"][:10],
                "end": report["end"][:10],
            }
            agents = {item["agent"] for item in report["coverage"]}
            if len(agents) == 1:
                selection["agent"] = next(iter(agents))
            page.goto(url + "/romper/usage?" + urllib.parse.urlencode(selection))
            settle(page)
            hero = page.locator("#hero").inner_text()
            total = (
                page.get_by_role("region", name="Total")
                .locator(".grand .v")
                .inner_text()
            )
            passed = hero == total == expected
            if label == "partial-month":
                page.wait_for_function(
                    "document.querySelector('.strip svg').children.length > 0"
                )
                buckets = page.locator("[data-bucket]").count()
                readout = page.locator(".readout").inner_text()
                passed = passed and buckets == 1 and "$0.30" in readout
            else:
                buckets, readout = None, None
            page.screenshot(path=str(out / f"{label}.png"), full_page=True)
            assert not problems, f"{label}: {problems}"
            result = {
                "case": label,
                "hero": hero,
                "total": total,
                "expected": expected,
                "buckets": buckets,
                "readout": readout,
                "pass": passed,
            }
            print(json.dumps(result), flush=True)
            if not passed:
                failures.append(label)
        finally:
            context.close()
    assert not failures, f"report regressions: {failures}"


def drive(url, out):
    from playwright.sync_api import sync_playwright

    month = fetch(url + "/romper/api/usage")
    results = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            check_report_regressions(browser, url, out)
            for theme in THEMES:
                for size, (width, height) in SIZES.items():
                    label = f"{theme}-{size}"
                    context = browser.new_context(
                        viewport={"width": width, "height": height},
                        color_scheme="dark" if theme == "night" else "light",
                        reduced_motion="reduce",
                    )
                    page = context.new_page()
                    problems = watch(page)
                    page.goto(url + "/romper/usage")
                    settle(page)
                    page.get_by_role("radio", name=theme.title(), exact=True).check()
                    assert (
                        page.evaluate("document.documentElement.dataset.theme") == theme
                    ), f"{label}: theme applied"
                    total = page.get_by_role("region", name="Total")
                    assert money(month["totals"]["priced_usd"]) in total.inner_text(), (
                        f"{label}: total shows the priced subtotal"
                    )
                    assert month["totals"]["cost_usd"] is None
                    assert "$0.00" not in total.inner_text(), (
                        f"{label}: unknown cost is not zero"
                    )
                    check_layout(page, label)
                    check_contrast(page, label)
                    page.screenshot(path=str(out / f"{label}-first-screen.png"))
                    page.screenshot(path=str(out / f"{label}.png"), full_page=True)
                    page.reload()
                    settle(page)
                    assert (
                        page.evaluate("document.documentElement.dataset.theme") == theme
                    ), f"{label}: theme survives reload"
                    assert not page.evaluate("window.__xss"), "model names stay text"
                    assert not problems, f"{label}: {problems}"
                    context.close()
                    results.append(label)

            context = browser.new_context(
                viewport={"width": 1440, "height": 900}, reduced_motion="reduce"
            )
            page = context.new_page()
            problems = watch(page)
            page.goto(url + "/romper/usage")
            settle(page)
            for period in ("hour", "day", "month"):
                report = apply(
                    page,
                    page.get_by_role("radio", name=period.title(), exact=True).check,
                )
                assert report["period"] == period, f"{period}: period requested"
                assert report["buckets"], f"{period}: data returned"
                expected = len({b["period_start"] for b in report["buckets"]})
                page.wait_for_function(
                    "n => document.querySelectorAll('[data-bucket]').length === n",
                    arg=expected,
                    timeout=5000,
                )
            for name, value in (
                ("Machine", "sync-mac"),
                ("Agent", "claude"),
                ("Model", "claude-opus-5-5"),
            ):
                report = apply(
                    page,
                    page.get_by_role("combobox", name=name, exact=True).select_option,
                    value,
                )
                assert report["buckets"], f"{name}: filtered data returned"
                assert all(b[name.lower()] == value for b in report["buckets"])
                assert (
                    money(report["totals"]["priced_usd"])
                    in page.get_by_role("region", name="Total").inner_text()
                ), f"{name}: total follows the filter"
            assert "machine=sync-mac" in page.url, "filters are kept in the URL"
            page.reload()
            settle(page)
            assert (
                page.get_by_role("combobox", name="Model", exact=True).input_value()
                == "claude-opus-5-5"
            ), "filters survive reload"
            page.screenshot(path=str(out / "filtered.png"), full_page=True)
            page.route("**/romper/api/usage?**", lambda route: route.abort())
            page.get_by_role("radio", name="Day", exact=True).check()
            page.get_by_role("alert").wait_for()
            opacity = page.evaluate(
                "getComputedStyle(document.getElementById('slip')).opacity"
            )
            assert float(opacity) < 0.5, (
                f"a failed load fades the old receipt {opacity}"
            )
            page.screenshot(path=str(out / "unavailable.png"))
            assert not [p for p in problems if "ERR_FAILED" not in p], problems
            context.close()
            results.append("controls")
        finally:
            browser.close()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--hold", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="romper-ui-") as scratch:
        database = Path(scratch) / "usage.sqlite3"
        seed(database, datetime.now(UTC))
        process, url = serve(database)
        try:
            if args.hold:
                print(url + "/romper/usage", flush=True)
                process.wait()
                return 0
            results = drive(url, args.out)
        finally:
            process.terminate()
            process.wait(timeout=20)
    print(json.dumps({"passed": results}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

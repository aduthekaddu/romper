"""Drive every catalog app on a host's desktop and check it against its recipe.

Run it on the Mac after ./setup HOST:

    uv run --group smoke python tests/apps_smoke.py HOST --out DIR

For each installed app it runs `romper apps launch ID` on the host, reads the
window back with `xdotool search --name`, raises it and saves a screenshot of
the stream in Chrome. For each desktop app it reads the app's processes and
checks that Chromium's sandbox is on: no process runs with --no-sandbox, and
its sandboxed processes run under a seccomp filter. It opens chrome://sandbox
in the running Chrome and screenshots it. It compares `romper apps list --json --verify` with the
recipes in catalog/, and runs each CLI's --version as the romper user. It
writes everything it read to DIR/apps-smoke.json and exits 1 on any failure.
"""

import argparse
import asyncio
import json
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright
from stream_smoke import X_ENV, Host, relay_server, wait_for_frames

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from romper import catalog

# Prints, for each process of one binary: pid, Seccomp mode, whether its
# command line holds --no-sandbox, and whether it runs in a user namespace of
# its own. Electron does not rename the renderers it forks from its zygote,
# so the sandbox shows in their seccomp filter and namespace, not their name.
PROCESSES = r"""
binary=$1
init=$(readlink /proc/1/ns/user)
for proc in /proc/[0-9]*; do
  exe=$(readlink "$proc/exe" 2>/dev/null) || continue
  [ "$exe" = "$binary" ] || continue
  args=$(tr '\0' ' ' <"$proc/cmdline" 2>/dev/null)
  seccomp=$(awk '/^Seccomp:/ {print $2}' "$proc/status" 2>/dev/null)
  case "$args" in *--no-sandbox*) nosandbox=1 ;; *) nosandbox=0 ;; esac
  [ "$(readlink "$proc/ns/user")" = "$init" ] && userns=0 || userns=1
  echo "${proc#/proc/} $seccomp $nosandbox $userns"
done
"""


def sandbox_report(host: Host, binary: str) -> dict:
    output = host.run(
        f"sudo -n bash -c {shlex.quote(PROCESSES)} - {shlex.quote(binary)}"
    )
    # A process that exits between two /proc reads leaves a short row.
    rows = [line.split() for line in output.splitlines()]
    rows = [row for row in rows if len(row) == 4]
    return {
        "processes": len(rows),
        "no_sandbox_flag": sum(row[2] == "1" for row in rows),
        "seccomp_filtered": sum(row[1] == "2" for row in rows),
        "own_user_namespace": sum(row[3] == "1" for row in rows),
    }


def sandbox_on(report: dict) -> bool:
    """Chromium applies its seccomp-BPF filter only inside its sandbox, and
    --no-sandbox turns the sandbox off for every process."""
    return (
        report["processes"] > 0
        and report["no_sandbox_flag"] == 0
        and report["seccomp_filtered"] > 0
    )


async def screenshot_window(page, host: Host, window: str, path: Path) -> None:
    host.as_romper(f"{X_ENV} xdotool windowactivate --sync {window}")
    host.as_romper(f"{X_ENV} xdotool windowsize --sync {window} 1600 1000")
    host.as_romper(f"{X_ENV} xdotool windowmove --sync {window} 160 60")
    await asyncio.sleep(4)
    await page.screenshot(path=path)


def run_long(host: Host, command: str, seconds: int) -> str:
    """Host.run with room for a command that waits on the desktop."""
    result = subprocess.run(
        [*host.base(), command],
        capture_output=True,
        text=True,
        timeout=seconds,
        check=False,
    )
    if result.returncode:
        raise SystemExit(f"{command!r} failed on the host: {result.stderr.strip()}")
    return result.stdout


# The session's display and bus, for commands run as romper over SSH.
SESSION = (
    "env $(tr '\\0' '\\n' </proc/$(pgrep -u romper -x xfce4-session)/environ"
    " | grep -E '^(DISPLAY|XAUTHORITY|DBUS_SESSION_BUS_ADDRESS|XDG_RUNTIME_DIR)=')"
)


async def chrome_sandbox_page(page, host: Host, out: Path, results: dict) -> None:
    """Open chrome://sandbox in the running Chrome and screenshot it."""
    command = f"{SESSION} setsid -f google-chrome-stable --new-window chrome://sandbox"
    host.as_romper(f"sh -c {shlex.quote(command + ' >/dev/null 2>&1')}")
    window: list[str] = []
    for _ in range(30):
        window = host.as_romper(
            f"{X_ENV} xdotool search --onlyvisible --name 'Sandbox Status' || true"
        ).split()
        if window:
            break
        await asyncio.sleep(1)
    results["chrome_sandbox_window"] = window[0] if window else None
    if window:
        await screenshot_window(page, host, window[0], out / "chrome-sandbox.png")
    else:
        results["failures"].append("chrome: chrome://sandbox did not open")


def launch(host: Host, app_id: str, wait: int) -> tuple[str, str]:
    output = run_long(
        host,
        f"sudo -n romper apps launch --wait {wait} {shlex.quote(app_id)}",
        wait + 30,
    )
    match = re.search(r": window (\d+) '(.*)'$", output.strip())
    if not match:
        raise SystemExit(f"romper apps launch {app_id} printed {output!r}")
    return match[1], match[2]


def read_back(host: Host, recipe: catalog.Recipe, window: str) -> bool:
    pattern = shlex.quote(recipe.window)
    found = host.as_romper(f"{X_ENV} xdotool search --onlyvisible --name {pattern}")
    return window in found.split()


def compare_list(rows: list[dict], recipes: dict[str, catalog.Recipe]) -> dict:
    results = {}
    for row in rows:
        recipe = recipes[row["id"]]
        expected = recipe.source.download.binary_sha256 or recipe.source.download.sha256
        checks = {
            "installed": row["installed"],
            "pinned": recipe.version,
            "version_matches": row["installed"] == recipe.version,
            "status": row["status"],
            "signin": row["signin"],
            "sandbox": row["sandbox"],
        }
        if recipe.source.format == "script":
            checks["commit_matches"] = row.get("commit") == recipe.source.commit
        else:
            checks["binary_matches"] = row.get("binary_sha256") == expected
        results[row["id"]] = checks
    return results


async def main(args) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    recipes = catalog.load(ROOT / "catalog")
    results: dict = {"apps": {}, "failures": []}
    with tempfile.TemporaryDirectory(prefix="romper-apps-") as temp:
        host = Host(args.host, Path(temp) / "ssh")
        host.open()
        try:
            rows = json.loads(host.run("sudo -n romper apps list --json --verify"))
            results["list"] = compare_list(rows, recipes)
            installed = [row["id"] for row in rows if row["installed"]]
            server = await relay_server(host, args.port)
            port = server.sockets[0].getsockname()[1]
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(channel="chrome")
                context = await browser.new_context(
                    viewport={"width": 1920, "height": 1200}
                )
                page = await context.new_page()
                await page.goto(f"http://127.0.0.1:{port}/")
                await wait_for_frames(page)
                await asyncio.sleep(3)
                await page.screenshot(path=out / "dock.png")
                for app_id in installed:
                    if args.only and app_id not in args.only:
                        continue
                    recipe = recipes[app_id]
                    app = results["apps"].setdefault(app_id, {})
                    try:
                        window, title = launch(host, app_id, args.wait)
                    except SystemExit as error:
                        app["launch"] = str(error)
                        results["failures"].append(f"{app_id}: launch")
                        continue
                    app |= {"window": window, "title": title}
                    app["xdotool_search_name"] = read_back(host, recipe, window)
                    await screenshot_window(page, host, window, out / f"{app_id}.png")
                    if app_id == "chrome":
                        await chrome_sandbox_page(page, host, out, results)
                    if recipe.gui:
                        binary = next(r for r in rows if r["id"] == app_id)["binary"]
                        app["sandbox"] = sandbox_report(host, binary)
                        app["sandbox_on"] = sandbox_on(app["sandbox"])
                        if not app["sandbox_on"]:
                            results["failures"].append(f"{app_id}: sandbox")
                    if not app["xdotool_search_name"]:
                        results["failures"].append(f"{app_id}: window read-back")
                await browser.close()
            server.close()
            for app_id in installed:
                recipe = recipes[app_id]
                if recipe.kind == "cli":
                    version = host.run(
                        f"sudo -n -iu romper {shlex.quote(recipe.command)} --version"
                    )
                    results["apps"].setdefault(app_id, {})["version_output"] = (
                        version.strip()
                    )
        finally:
            host.close()
    for app_id, checks in results["list"].items():
        if checks["installed"] and not (
            checks["version_matches"]
            and checks.get("binary_matches", checks.get("commit_matches"))
        ):
            results["failures"].append(f"{app_id}: list does not match the recipe")
    (out / "apps-smoke.json").write_text(json.dumps(results, indent=2) + "\n")
    for failure in results["failures"]:
        print(f"FAIL {failure}")
    print(f"{len(results['apps'])} apps driven, {len(results['failures'])} failures")
    return 1 if results["failures"] else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host", help="SSH destination, as user@host")
    parser.add_argument("--out", required=True, help="folder for screenshots")
    parser.add_argument("--port", type=int, default=8780, help="stream port")
    parser.add_argument("--wait", type=int, default=120, help="seconds per window")
    parser.add_argument("--only", nargs="*", help="drive only these app ids")
    sys.exit(asyncio.run(main(parser.parse_args())))

"""[mac] Exercise usage CLI, HTTPS sync, browser controls, and schedule readback."""

import argparse
import hashlib
import json
import os
import pty
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import uvicorn

from romper.mcp.audit import Audit
from romper.mcp.server import create_app
from romper.mcp.tokens import Tokens
from romper.mcp.tools import DesktopTools
from romper.usage.store import Ledger

ROOT = Path(__file__).resolve().parent.parent
FIELDS = ("input", "output", "cache_read", "cache_write")


def cli(*arguments, env=None):
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from romper.cli import main; raise SystemExit(main())",
            *map(str, arguments),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


def seed(home, stamp):
    claude = home / ".claude/projects/example/session.jsonl"
    claude.parent.mkdir(parents=True)
    record = {
        "type": "assistant",
        "timestamp": stamp,
        "sessionId": "usage-proof-claude",
        "requestId": "usage-proof-request",
        "message": {
            "id": "usage-proof-message",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": "Synthetic usage proof."}],
            "usage": {
                "input_tokens": 100,
                "output_tokens": 20,
                "cache_read_input_tokens": 30,
                "cache_creation_input_tokens": 40,
            },
        },
    }
    claude.write_text((json.dumps(record) + "\n") * 2)
    codex = home / ".codex/sessions/2026/10/29/rollout-proof.jsonl"
    codex.parent.mkdir(parents=True)
    usage = {
        "input_tokens": 200,
        "cached_input_tokens": 50,
        "output_tokens": 60,
        "reasoning_output_tokens": 10,
        "total_tokens": 260,
    }
    records = [
        {"type": "session_meta", "payload": {"id": "usage-proof-codex"}},
        {"type": "turn_context", "payload": {"model": "gpt-5.2-codex"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": usage, "last_token_usage": usage},
            },
        },
    ]
    records.append(records[-1])
    codex.write_text(
        "".join(json.dumps({"timestamp": stamp, **row}) + "\n" for row in records)
    )


def schedule():
    if sys.platform != "darwin":
        return None
    launch = subprocess.run(
        ["launchctl", "list"], capture_output=True, text=True, check=True
    )
    labels = sorted(line.split()[-1] for line in launch.stdout.splitlines()[1:])
    directory = Path.home() / "Library/LaunchAgents"
    agents = {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }
    cron = subprocess.run(
        ["crontab", "-l"], capture_output=True, text=True, check=False
    )
    if cron.returncode == 0:
        crontab = cron.stdout
    elif cron.returncode == 1 and "no crontab" in cron.stderr.lower():
        crontab = None
    else:
        raise RuntimeError("crontab could not be inspected")
    return {"launchctl": labels, "agents": agents, "crontab": crontab}


@contextmanager
def private_server(app_for_port, key, cert):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app_for_port(port),
            log_level="error",
            access_log=False,
            ssl_keyfile=str(key),
            ssl_certfile=str(cert),
        )
    )
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("private proof server did not become ready")
            time.sleep(0.05)
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        listener.close()
        assert not thread.is_alive(), "private proof server stopped"


def sync_cli(endpoint, bearer, home, env):
    pid, master = pty.fork()
    if pid == 0:
        os.execve(
            sys.executable,
            [
                sys.executable,
                "-c",
                "from romper.cli import main; raise SystemExit(main())",
                "sync",
                endpoint,
                "--home",
                str(home),
            ],
            env,
        )
    output = b""
    supplied = False
    completed = False
    deadline = time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    _, status = os.waitpid(pid, 0)
                    completed = True
                    break
                if not chunk:
                    _, status = os.waitpid(pid, 0)
                    completed = True
                    break
                output += chunk
                if not supplied and output.rstrip().endswith(b":"):
                    import termios

                    assert not termios.tcgetattr(master)[3] & termios.ECHO
                    os.write(master, bearer.encode() + b"\n")
                    supplied = True
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                completed = True
                break
        if not completed:
            waited, status = os.waitpid(pid, os.WNOHANG)
            completed = bool(waited)
        assert completed, "sync process finished before timeout"
        assert os.waitstatus_to_exitcode(status) == 0, "manual sync succeeded"
        assert supplied and bearer.encode() not in output, "bearer stayed private"
    finally:
        os.close(master)
        if not completed:
            os.kill(pid, 15)
            os.waitpid(pid, 0)


def request(url, *, bearer=None, payload=None, context=None, host=None):
    headers = {}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    if host:
        headers["Host"] = host
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=payload, headers=headers)
    try:
        with urllib.request.urlopen(req, context=context, timeout=15) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def browser_proof(url, out):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url)
            page.get_by_role("heading", name="Usage", exact=True).wait_for()
            page.locator("#usage-table tbody").get_by_text(
                "claude-sonnet-4-6", exact=True
            ).first.wait_for()
            for period in ("hour", "day", "month"):
                page.get_by_role("combobox", name="Period", exact=True).select_option(
                    period
                )
                with page.expect_response(
                    lambda response: "/romper/api/usage?" in response.url
                ) as response:
                    page.get_by_role("button", name="Apply", exact=True).click()
                assert response.value.json()["period"] == period
            for name, value in (("Machine", "sync-proof"), ("Agent", "claude")):
                page.get_by_role("combobox", name=name, exact=True).select_option(value)
                with page.expect_response(
                    lambda response: "/romper/api/usage?" in response.url
                ) as response:
                    page.get_by_role("button", name="Apply", exact=True).click()
                buckets = response.value.json()["buckets"]
                assert buckets, "filtered usage must contain seeded records"
                assert all(bucket[name.lower()] == value for bucket in buckets)
            page.screenshot(path=str(out / "usage-desktop.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=str(out / "usage-mobile.png"), full_page=True)
            assert not errors, "browser has no JavaScript errors"
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    before = schedule()
    (out / "schedule-before.private.json").write_text(json.dumps(before))
    with tempfile.TemporaryDirectory(prefix="romper-usage-proof-") as temporary:
        scratch = Path(temporary)
        home, database = scratch / "home", scratch / "usage.sqlite3"
        now = datetime.now(UTC)
        seed(home, now.replace(hour=10, minute=5).isoformat())
        env = os.environ | {
            "PYTHONPATH": str(ROOT) + os.pathsep + str(ROOT / "scripts")
        }
        cli("usage", "refresh", "--home", home, "--database", database, env=env)
        report = json.loads(
            cli("usage", "show", "--json", "--database", database, env=env)
        )
        expected = dict(zip(FIELDS, (250, 80, 80, 40), strict=True))
        assert {key: report["totals"][key] for key in FIELDS} == expected
        cli("usage", "refresh", "--home", home, "--database", database, env=env)
        again = json.loads(
            cli("usage", "show", "--json", "--database", database, env=env)
        )
        assert again["totals"] == report["totals"], "refresh retries preserve totals"
        tokens = Tokens(scratch / "tokens")
        bearer = tokens.add("proof", scope="usage-sync")
        mcp_bearer = tokens.add("desktop")
        key, cert = scratch / "key.pem", scratch / "cert.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=proof.ts.net",
                "-addext",
                "subjectAltName=DNS:proof.ts.net",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            capture_output=True,
            check=True,
        )
        custom = scratch / "sitecustomize.py"
        custom.write_text(
            "import socket\n"
            "original = socket.getaddrinfo\n"
            "def resolve(host, *args, **kwargs):\n"
            "    return original('127.0.0.1' if host == 'proof.ts.net' else host, *args, **kwargs)\n"
            "socket.getaddrinfo = resolve\n"
        )
        child_env = env | {
            "SSL_CERT_FILE": str(cert),
            "PYTHONPATH": str(scratch) + os.pathsep + env["PYTHONPATH"],
            "NO_PROXY": "proof.ts.net,127.0.0.1,localhost",
        }

        def app_for_port(port):
            return create_app(
                tokens,
                Audit(scratch / "audit.jsonl"),
                DesktopTools(),
                tailnet_host="proof.ts.net",
                https_port=port,
                ledger=Ledger(database),
            )

        with private_server(app_for_port, key, cert) as port:
            endpoint = f"https://proof.ts.net:{port}"
            sync_cli(endpoint, bearer, home, child_env)
            synced = Ledger(database, read_only=True).report(machine="sync-proof")
            assert {key: synced["totals"][key] for key in FIELDS} == expected
            sync_cli(endpoint, bearer, home, child_env)
            assert (
                Ledger(database, read_only=True).report(machine="sync-proof")["totals"]
                == synced["totals"]
            )
            context = ssl.create_default_context(cafile=str(cert))
            context.check_hostname = False
            address = f"https://127.0.0.1:{port}"
            host = f"proof.ts.net:{port}"
            assert (
                request(address + "/mcp", bearer=bearer, context=context, host=host)[0]
                == 401
            )
            assert (
                request(
                    address + "/usage-sync",
                    bearer=mcp_bearer,
                    payload=b"{}",
                    context=context,
                    host=host,
                )[0]
                == 401
            )
            tokens.revoke("proof")
            assert (
                request(
                    address + "/usage-sync",
                    bearer=bearer,
                    payload=b"{}",
                    context=context,
                    host=host,
                )[0]
                == 401
            )
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        web_port = listener.getsockname()[1]
        listener.close()
        web = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from romper.cli import main; raise SystemExit(main())",
                "usage",
                "serve",
                "--port",
                str(web_port),
                "--database",
                str(database),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            url = f"http://127.0.0.1:{web_port}"
            deadline = time.monotonic() + 20
            while True:
                try:
                    status, body = request(url + "/romper/api/usage?machine=sync-proof")
                    assert status == 200
                    break
                except urllib.error.URLError:
                    assert web.poll() is None and time.monotonic() < deadline
                    time.sleep(0.1)
            assert {key: json.loads(body)["totals"][key] for key in FIELDS} == expected
            assert request(url + "/usage-sync", payload=b"{}")[0] == 404
            if args.browser:
                browser_proof(url + "/romper/usage", out)
        finally:
            web.terminate()
            web.wait(timeout=20)
    after = schedule()
    (out / "schedule-after.private.json").write_text(json.dumps(after))
    assert before == after, "Mac schedules unchanged"
    result = {
        "local_cli": "PASS",
        "local_https_sync": "PASS",
        "idempotency": "PASS",
        "scope_isolation": "PASS",
        "revocation": "PASS",
        "api_readback": "PASS",
        "browser": "PASS" if args.browser else "NOT RUN",
        "mac_schedules": "PASS" if before is not None else "NOT APPLICABLE",
        "live_host": "NOT RUN",
        "live_tailnet": "NOT RUN",
        "live_ccusage_parity": "NOT RUN",
    }
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

import pytest


@pytest.mark.parametrize(
    "outcome", ["complete", "stream_failure", "screenshot_failure"]
)
def test_browser_proof_closes_persistent_connections_on_every_exit(
    tmp_path, monkeypatch, outcome
):
    import asyncio
    import socket
    import sys
    from contextlib import asynccontextmanager
    from types import ModuleType, SimpleNamespace
    from urllib.parse import urlsplit

    from mcp_smoke import ProofError, browser_playback

    tmp_path = tmp_path / ("long-proof-directory-" * 6)
    tmp_path.mkdir()

    async def exercise():
        servers = []
        handlers = []

        class BrowserError(Exception):
            pass

        class Browser:
            def __init__(self):
                self.connections = []
                self.closed = False

            async def new_page(self, **options):
                return Page(self)

            async def close(self):
                self.closed = True
                for writer in self.connections:
                    writer.close()
                await asyncio.gather(
                    *(writer.wait_closed() for writer in self.connections)
                )

        class Locator:
            async def wait_for(self):
                pass

            async def evaluate(self, script):
                if "({start:" in script:
                    return {
                        "start": 0,
                        "time": 1,
                        "frames": 4,
                        "width": 1024,
                        "height": 768,
                    }

            async def screenshot(self, path):
                path.write_bytes(b"synthetic screenshot")

        class Page:
            def __init__(self, browser):
                self.browser = browser

            async def goto(self, url):
                _, writer = await asyncio.open_connection(
                    "127.0.0.1", urlsplit(url).port
                )
                self.browser.connections.append(writer)

            def locator(self, selector):
                return Locator()

            async def wait_for_function(self, *args, **kwargs):
                pass

            async def screenshot(self, path):
                if outcome == "screenshot_failure":
                    raise BrowserError("synthetic capture failure")
                path.write_bytes(b"synthetic stream screenshot")

            async def close(self):
                pass

        browser = Browser()

        async def launch(**options):
            return browser

        @asynccontextmanager
        async def playwright():
            yield SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        class RelayHost:
            def __init__(self, target, control):
                self.control = control
                self.socket = socket.socket(socket.AF_UNIX)

            def open(self):
                self.socket.bind(str(self.control))

            def close(self):
                self.socket.close()

        async def relay_server(host, port):
            async def accept(reader, writer):
                handlers.append(asyncio.current_task())
                try:
                    await reader.read()
                finally:
                    writer.close()
                    await writer.wait_closed()

            server = await asyncio.start_server(accept, "127.0.0.1", 0)
            servers.append(server)
            return server

        async def wait_for_frames(page):
            if outcome == "stream_failure":
                raise SystemExit("synthetic frame failure")
            return {"fps": 1, "canvas": [1024, 768], "waiting": False}

        module = ModuleType("playwright.async_api")
        module.async_playwright = playwright
        module.Error = BrowserError
        package = ModuleType("playwright")
        package.async_api = module
        monkeypatch.setitem(sys.modules, "playwright", package)
        monkeypatch.setitem(sys.modules, "playwright.async_api", module)
        stream = ModuleType("stream_smoke")
        stream.Host = RelayHost
        stream.relay_server = relay_server
        stream.wait_for_frames = wait_for_frames
        monkeypatch.setitem(sys.modules, "stream_smoke", stream)
        host = SimpleNamespace(remote=SimpleNamespace(host="HOST"))
        try:
            operation = browser_playback(
                host, 8783, "recording", tmp_path, stream_port=18880
            )
            if outcome == "complete":
                await asyncio.wait_for(operation, timeout=1)
                assert (
                    tmp_path / "stream.private.png"
                ).read_bytes() == b"synthetic stream screenshot"
            else:
                with pytest.raises(ProofError):
                    await asyncio.wait_for(operation, timeout=1)
            assert browser.closed
            assert all(not server.is_serving() for server in servers)
            await asyncio.wait_for(asyncio.gather(*handlers), timeout=1)
            if outcome == "screenshot_failure":
                assert (tmp_path / "stream-readback.json").is_file()
        finally:
            await browser.close()
            for server in servers:
                server.close()
            await asyncio.wait_for(
                asyncio.gather(*(server.wait_closed() for server in servers)), timeout=1
            )

    asyncio.run(exercise())


def test_failed_host_action_retains_stderr_and_never_records_stdout(
    tmp_path, monkeypatch
):
    import subprocess

    from mcp_smoke import Host, ProofError

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, b"unrecorded-stdout", b"synthetic fixture error"
        ),
    )
    host = Host("HOST", evidence=tmp_path)
    with pytest.raises(ProofError):
        host.command(["false"])
    logs = list(tmp_path.glob("*.private"))
    assert len(logs) == 1
    assert logs[0].read_bytes() == b"synthetic fixture error"
    assert logs[0].stat().st_mode & 0o777 == 0o600


def test_failure_diagnostics_expose_status_and_errno_without_private_messages():
    import httpx
    from mcp_smoke import failure_details

    request = httpx.Request("POST", "https://example.com/mcp")
    response = httpx.Response(403, request=request)
    error = ExceptionGroup(
        "private marker",
        [
            httpx.HTTPStatusError("private marker", request=request, response=response),
            OSError(65, "private marker"),
        ],
    )
    details = failure_details(error)
    assert any(item.get("http_status") == 403 for item in details)
    assert any(item.get("errno") == 65 for item in details)
    assert "private marker" not in str(details)
    assert "example.com" not in str(details)


@pytest.mark.parametrize(
    "state",
    [
        {"start": 0, "time": 0, "frames": 4, "width": 1024, "height": 768},
        {"start": 0, "time": 1, "frames": 0, "width": 1024, "height": 768},
        {"start": 0, "time": 1, "frames": 4, "width": 0, "height": 0},
    ],
)
def test_browser_playback_requires_decoded_frames_and_advancing_time(state):
    from mcp_smoke import ProofError, validate_playback

    with pytest.raises(ProofError):
        validate_playback(state)


def test_browser_playback_accepts_a_video_that_advanced_and_decoded_frames():
    from mcp_smoke import validate_playback

    validate_playback(
        {"start": 0, "time": 1, "frames": 4, "width": 1024, "height": 768}
    )


def test_recording_probe_rejects_a_video_that_captures_only_a_screen_corner():
    from mcp_smoke import ProofError, validate_video_probe

    probe = {
        "streams": [
            {"codec_type": "video", "width": 640, "height": 480, "nb_read_frames": "15"}
        ],
        "format": {"duration": "1", "size": "1000"},
    }
    with pytest.raises(ProofError):
        validate_video_probe(probe, expected_size=(1024, 768))


TAILNET_IPS = ["100.64.0.10", "fd7a:115c:a1e0::10"]


def test_host_python_accepts_indented_proof_snippets():
    import subprocess
    import sys

    from mcp_smoke import Host

    class LocalHost(Host):
        def __init__(self):
            pass

        def command(self, argv):
            return subprocess.check_output([sys.executable, "-c", argv[4], *argv[5:]])

    assert LocalHost().python("\n    print('proof-readback')\n") == b"proof-readback\n"


def test_serve_socket_filter_removes_only_owned_https_listeners():
    from mcp_smoke import without_serve_sockets

    before = (
        "unit-file romper-mcp.service enabled\n"
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service tailscaled\n"
        "socket tcp [fd7a:115c:a1e0::10]%tailscale0:8443 tailscaled.service tailscaled\n"
        "tailscale-serve {}\n"
    )

    assert without_serve_sockets(before, TAILNET_IPS, 8443) == (
        "unit-file romper-mcp.service enabled\ntailscale-serve {}\n"
    )


@pytest.mark.parametrize(
    "line",
    [
        "socket tcp 100.64.0.10%tailscale0:443 tailscaled.service tailscaled\n",
        "socket tcp [fd7a:115c:a1e0::10]%tailscale0:443 tailscaled.service tailscaled\n",
        "socket tcp 100.64.0.11%tailscale0:8443 tailscaled.service tailscaled\n",
        "socket tcp [fd7a:115c:a1e0::11]%tailscale0:8443 tailscaled.service tailscaled\n",
        "socket tcp 127.0.0.1:8443 tailscaled.service tailscaled\n",
        "socket tcp *:8443 tailscaled.service tailscaled\n",
        "socket tcp 100.64.0.10%tailscale0:8443 foreign.service tailscaled\n",
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service foreign\n",
        "socket udp 100.64.0.10%tailscale0:8443 tailscaled.service tailscaled\n",
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service tailscaled extra\n",
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service\n",
        " socket tcp 100.64.0.11:8443  tailscaled.service tailscaled\r\n",
        "\n",
        "unrecognized line without a final newline",
    ],
)
def test_serve_socket_filter_preserves_unrelated_lines_byte_for_byte(line):
    from mcp_smoke import without_serve_sockets

    assert without_serve_sockets(line, TAILNET_IPS, 8443) == line


@pytest.mark.parametrize(
    "address",
    [
        "100.64.0.10",
        "100.64.0.10%tailscale0",
        "[fd7a:115c:a1e0::10]",
        "[fd7a:115c:a1e0::10]%tailscale0",
        "[fd7a:115c:a1e0::10%tailscale0]",
    ],
)
def test_serve_socket_filter_accepts_snapshot_address_spellings(address):
    from mcp_smoke import without_serve_sockets

    assert (
        without_serve_sockets(
            f"socket tcp {address}:8443 tailscaled.service tailscaled",
            TAILNET_IPS,
            8443,
        )
        == ""
    )


def test_serve_socket_filter_uses_the_configured_port_and_preserves_newlines():
    from mcp_smoke import without_serve_sockets

    snapshot = (
        "unchanged first line\r\n"
        "socket tcp 100.64.0.10:9443 tailscaled.service tailscaled\r\n"
        "\r\n"
        "socket tcp 100.64.0.10:8443 tailscaled.service tailscaled"
    )
    assert without_serve_sockets(snapshot, TAILNET_IPS, 9443) == (
        "unchanged first line\r\n"
        "\r\n"
        "socket tcp 100.64.0.10:8443 tailscaled.service tailscaled"
    )


def test_serve_socket_filter_with_no_authoritative_ips_preserves_snapshot():
    from mcp_smoke import without_serve_sockets

    snapshot = "socket tcp 100.64.0.10:8443 tailscaled.service tailscaled\n"
    assert without_serve_sockets(snapshot, [], 8443) == snapshot


def test_display_readback_rejects_interference_in_each_observed_state():
    from mcp_smoke import ProofError, require_unchanged

    before = {
        "pointer": [100, 200],
        "focus": "1001",
        "clipboard": "clipboard-a",
        "text": "proof-a",
        "clicks": 0,
    }
    require_unchanged(before, dict(before))
    for field, changed in {
        "pointer": [101, 200],
        "focus": "1002",
        "clipboard": "clipboard-b",
        "text": "proof-b",
        "clicks": 1,
    }.items():
        with pytest.raises(ProofError, match="isolation"):
            require_unchanged(before, before | {field: changed})


def test_recording_probe_requires_real_video_frames_and_a_positive_duration():
    from mcp_smoke import ProofError, validate_video_probe

    valid = {
        "streams": [
            {"codec_type": "video", "width": 1024, "height": 768, "nb_read_frames": "2"}
        ],
        "format": {"duration": "1.2", "size": "12345"},
    }
    validate_video_probe(valid)
    for invalid in [
        valid | {"streams": []},
        valid | {"format": {"duration": "0", "size": "12345"}},
        valid | {"format": {"duration": "1.2", "size": "0"}},
        valid | {"streams": [{"codec_type": "audio"}]},
        valid | {"streams": [{"codec_type": "video", "width": 0, "height": 0}]},
        valid
        | {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1024,
                    "height": 768,
                    "nb_read_frames": "0",
                }
            ]
        },
    ]:
        with pytest.raises(ProofError, match="video"):
            validate_video_probe(invalid)


@pytest.mark.parametrize("failure", ["ssh failed", "ssh control socket timeout"])
def test_main_records_relay_open_failure_and_cleans_up(
    tmp_path, monkeypatch, capsys, failure
):
    import json
    import sys
    from types import ModuleType, SimpleNamespace

    import mcp_smoke

    relays = []
    private_message = f"{failure}: synthetic-private-value"

    class RelayHost:
        def __init__(self, target, control):
            self.control = control
            self.closed = False
            relays.append(self)

        def open(self):
            self.control.touch()
            raise SystemExit(private_message)

        def close(self):
            self.closed = True

    playwright = ModuleType("playwright.async_api")
    playwright.Error = RuntimeError
    playwright.async_playwright = lambda: pytest.fail(
        "browser launched after relay failure"
    )
    monkeypatch.setitem(sys.modules, "playwright.async_api", playwright)
    stream = ModuleType("stream_smoke")
    stream.Host = RelayHost
    stream.relay_server = lambda *args: pytest.fail("relay started after open failed")
    stream.wait_for_frames = lambda *args: pytest.fail(
        "frames requested after relay failure"
    )
    monkeypatch.setitem(sys.modules, "stream_smoke", stream)
    monkeypatch.setattr(
        mcp_smoke,
        "Host",
        lambda target, **options: SimpleNamespace(remote=SimpleNamespace(host=target)),
    )

    async def desktop_drive(host, out, report):
        await mcp_smoke.browser_playback(
            host, 8783, "recording", out, stream_port=18880
        )

    monkeypatch.setattr(mcp_smoke, "desktop_drive", desktop_drive)
    monkeypatch.setattr(
        sys, "argv", ["mcp_smoke.py", "HOST", "--desktop", "--out", str(tmp_path)]
    )

    assert mcp_smoke.main() == 1
    result = (tmp_path / "result.txt").read_text()
    details = json.loads((tmp_path / "failure-details.json").read_text())
    assert (
        result
        == "BLOCKED or FAIL Browser relay SSH connection failed; live MCP proof incomplete\n"
    )
    assert details == [{"type": "ProofError"}, {"type": "SystemExit"}]
    assert capsys.readouterr().out == result
    assert private_message not in result + json.dumps(details)
    assert len(relays) == 1
    assert relays[0].closed
    assert not relays[0].control.parent.exists()


def test_main_preserves_unrelated_system_exit(tmp_path, monkeypatch):
    import sys

    import mcp_smoke

    error = SystemExit("synthetic unrelated exit")

    async def desktop_drive(host, out, report):
        raise error

    monkeypatch.setattr(mcp_smoke, "Host", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_smoke, "desktop_drive", desktop_drive)
    monkeypatch.setattr(
        sys, "argv", ["mcp_smoke.py", "HOST", "--desktop", "--out", str(tmp_path)]
    )
    with pytest.raises(SystemExit) as caught:
        mcp_smoke.main()
    assert caught.value is error
    assert not (tmp_path / "result.txt").exists()
    assert not (tmp_path / "failure-details.json").exists()

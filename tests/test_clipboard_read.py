import os
import sys
import time
from pathlib import Path

import pytest

from romper import desktop
from romper.mcp.tools import DesktopTools


@pytest.fixture
def clipboard_reader(monkeypatch, tmp_path):
    monkeypatch.setattr(
        desktop,
        "current_env",
        lambda **kwargs: {
            "DISPLAY": kwargs["display"],
            "PATH": f"{tmp_path}{os.pathsep}{Path(sys.executable).parent}",
        },
    )
    monkeypatch.setattr(
        desktop,
        "as_desktop_user",
        lambda argv, env: ["env", "-i", *[f"{k}={v}" for k, v in env.items()], *argv],
    )

    def reader(returncode=0, stdout=b"", stderr=b"", stream=None):
        (tmp_path / "stdout").write_bytes(stdout)
        (tmp_path / "stderr").write_bytes(stderr)
        program = tmp_path / "xclip"
        program.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            f"root = Path({str(tmp_path)!r})\n"
            "(root / 'started').write_text(str(os.getpid()))\n"
            f"stream = {stream!r}\n"
            "if stream is not None:\n"
            "    output = getattr(sys, stream).buffer\n"
            "    for _ in range(2048):\n"
            "        output.write(b'x' * 8192)\n"
            "        output.flush()\n"
            "    (root / 'finished').touch()\n"
            "sys.stdout.buffer.write((root / 'stdout').read_bytes())\n"
            "sys.stderr.buffer.write((root / 'stderr').read_bytes())\n"
            f"raise SystemExit({returncode})\n"
        )
        program.chmod(0o755)
        return DesktopTools(), tmp_path / "started"

    return reader


@pytest.mark.parametrize("target", ["STRING", "UTF8_STRING"])
def test_clipboard_read_returns_empty_when_text_target_is_unavailable(
    clipboard_reader, target
):
    tools, _ = clipboard_reader(
        returncode=1, stderr=f"Error: target {target} not available\n".encode()
    )

    assert tools.clipboard(action="read", display=":78") == ""


@pytest.mark.parametrize("text", ["", "clipboard text\nsecond line", "café"])
def test_clipboard_read_returns_text(clipboard_reader, text):
    tools, _ = clipboard_reader(stdout=text.encode())

    assert tools.clipboard(action="read", display=":78") == text


@pytest.mark.parametrize(
    ("returncode", "stderr"),
    [
        (1, b"Error: Can't open display: :78\n"),
        (1, b"xclip: unrecognized option '-out'\n"),
        (1, b""),
        (2, b"Error: target STRING not available\n"),
    ],
)
def test_clipboard_read_raises_for_command_errors(clipboard_reader, returncode, stderr):
    tools, _ = clipboard_reader(returncode=returncode, stderr=stderr)

    with pytest.raises(ValueError):
        tools.clipboard(action="read", display=":78")


def test_clipboard_read_rejects_partial_text_on_a_failed_read(clipboard_reader):
    tools, _ = clipboard_reader(
        returncode=1,
        stdout=b"partial text",
        stderr=b"Error: target STRING not available\n",
    )

    with pytest.raises(ValueError):
        tools.clipboard(action="read", display=":78")


@pytest.mark.parametrize("display", [":0", ":200", "remote:78", ":78;id"])
def test_clipboard_read_rejects_invalid_display_before_running(
    clipboard_reader, display
):
    tools, started = clipboard_reader()

    with pytest.raises(ValueError):
        tools.clipboard(action="read", display=display)

    assert not started.exists()


def test_clipboard_read_accepts_text_at_the_byte_limit(clipboard_reader):
    text = "é" * 50000
    tools, _ = clipboard_reader(stdout=text.encode())

    assert tools.clipboard(action="read", display=":78") == text


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_clipboard_read_stops_an_oversized_producer(clipboard_reader, stream):
    tools, started = clipboard_reader(stream=stream)

    with pytest.raises(ValueError, match="read limit"):
        tools.clipboard(action="read", display=":78")

    assert not (started.parent / "finished").exists()
    producer = int(started.read_text())
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        try:
            os.kill(producer, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        pytest.fail("clipboard producer still runs after the read-limit error")

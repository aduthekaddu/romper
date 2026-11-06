import subprocess

import pytest

from romper import desktop
from romper.mcp.tools import DesktopTools


@pytest.fixture
def clipboard_reader(monkeypatch):
    monkeypatch.setattr(
        desktop, "current_env", lambda **kwargs: {"DISPLAY": kwargs["display"]}
    )
    monkeypatch.setattr(desktop, "as_desktop_user", lambda argv, env: argv)

    def reader(returncode=0, stdout=b"", stderr=b""):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

        return DesktopTools(runner=run), calls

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
    tools, calls = clipboard_reader()

    with pytest.raises(ValueError):
        tools.clipboard(action="read", display=display)

    assert calls == []

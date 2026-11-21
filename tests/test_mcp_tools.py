import subprocess

import pytest


def desktop_tools(monkeypatch):
    from romper import desktop
    from romper.mcp.tools import DesktopTools

    monkeypatch.setattr(
        desktop,
        "current_env",
        lambda **kwargs: {
            "DISPLAY": kwargs.get("display", ":77"),
            "HOME": "/home/romper",
        },
    )
    monkeypatch.setattr(desktop.os, "geteuid", lambda: 0)
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(
            argv, 0, b"1920 1080\n" if "getdisplaygeometry" in argv else b""
        )

    return DesktopTools(runner=run), calls


def test_typing_passes_literal_text_on_stdin_as_desktop_user(monkeypatch):
    tools, calls = desktop_tools(monkeypatch)
    text = "--clearmodifiers $(touch /tmp/unwanted)\nsecond line"
    tools.type(text)
    argv, kwargs = calls[-1]
    assert text not in argv
    assert kwargs["input"] == text.encode()
    assert "xdotool" in argv
    assert argv[-2:] == ["--file", "-"]
    assert argv[:4] == ["runuser", "-u", "romper", "--"]


def test_click_checks_display_bounds_and_scroll_uses_bounded_x_buttons(monkeypatch):
    tools, calls = desktop_tools(monkeypatch)
    with pytest.raises(ValueError):
        tools.click(1920, 10)
    assert not any("mousemove" in argv for argv, _ in calls)
    tools.click(40, 50, "right")
    assert calls[-1][0][-6:] == ["mousemove", "--sync", "40", "50", "click", "3"]
    tools.scroll("down", 3)
    assert calls[-1][0][-6:] == ["click", "--repeat", "3", "--delay", "20", "5"]


def test_click_uses_one_session_for_its_geometry_and_input(monkeypatch):
    from romper import desktop
    from romper.mcp.tools import DesktopTools

    authority = "/runtime/first"
    used = []

    def run(argv, **kwargs):
        nonlocal authority
        used.append(next(arg for arg in argv if arg.startswith("XAUTHORITY=")))
        if "getdisplaygeometry" in argv:
            authority = "/runtime/replacement"
            return subprocess.CompletedProcess(argv, 0, b"1920 1080\n")
        return subprocess.CompletedProcess(argv, 0, b"")

    monkeypatch.setattr(
        desktop,
        "current_env",
        lambda **kwargs: {"DISPLAY": ":78", "XAUTHORITY": authority},
    )
    DesktopTools(runner=run).click(40, 50, display=":78")
    assert used == ["XAUTHORITY=/runtime/first"] * 2


def test_launch_app_rejects_unlisted_or_uninstalled_catalog_ids(monkeypatch):
    from romper import apps

    tools, calls = desktop_tools(monkeypatch)
    monkeypatch.setattr(apps, "read_state", dict)
    with pytest.raises(ValueError):
        tools.launch_app("not-in-catalog")
    with pytest.raises(ValueError):
        tools.launch_app("chrome")
    assert calls == []


def test_type_refuses_nul_instead_of_silently_truncating_input(monkeypatch):
    tools, calls = desktop_tools(monkeypatch)
    with pytest.raises(ValueError):
        tools.type("before\0after")
    assert calls == []


def test_clipboard_write_returns_while_its_selection_owner_stays_available(
    tmp_path, monkeypatch
):
    import os
    import signal
    import sys
    from pathlib import Path

    from romper import desktop
    from romper.mcp.tools import DesktopTools

    program = tmp_path / "xclip"
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import os,sys,time
from pathlib import Path
root=Path(__file__).parent
if '-out' in sys.argv[1:]:
 sys.stdout.buffer.write((root/'selection').read_bytes())
 raise SystemExit(0)
(root/'selection').write_bytes(sys.stdin.buffer.read())
owner=os.fork()
if owner:
 (root/'owner.pid').write_text(str(owner))
 raise SystemExit(0)
time.sleep(10)
os._exit(0)
"""
    )
    program.chmod(0o755)
    monkeypatch.setattr(
        desktop,
        "current_env",
        lambda **kwargs: {
            "DISPLAY": ":78",
            "PATH": f"{tmp_path}{os.pathsep}{Path(sys.executable).parent}",
        },
    )
    monkeypatch.setattr(
        desktop,
        "as_desktop_user",
        lambda argv, env: ["env", "-i", *[f"{k}={v}" for k, v in env.items()], *argv],
    )

    tools = DesktopTools()
    text = "literal clipboard $(not-a-command)"
    try:
        tools.clipboard(action="write", text=text, display=":78")
        owner = int((tmp_path / "owner.pid").read_text())
        os.kill(owner, 0)
        assert tools.clipboard(action="read", display=":78") == text
    finally:
        pid = tmp_path / "owner.pid"
        if pid.exists():
            try:
                os.kill(int(pid.read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass

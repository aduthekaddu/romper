import subprocess

import pytest


def desktop_tools(monkeypatch):
    from romper import desktop
    from romper.mcp.tools import DesktopTools

    monkeypatch.setattr(
        desktop, "current_env", lambda: {"DISPLAY": ":77", "HOME": "/home/romper"}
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

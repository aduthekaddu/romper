import subprocess
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parent.parent / "setup"


def run_setup(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SETUP), *args], check=False, capture_output=True, text=True
    )


def test_help_prints_usage():
    result = run_setup("--help")
    assert result.returncode == 0
    assert result.stdout.startswith("Usage: ./setup HOST")
    assert "/etc/romper/secrets/" in result.stdout


def test_desktop_install_requests_gtk_accessibility_runtime(tmp_path, monkeypatch):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "lib.sh").write_text("apt_install() { printf '%s\\n' \"$@\"; exit 0; }\n")
    monkeypatch.setenv("ROMPER_REMOTE", str(remote))

    result = subprocess.run(
        ["bash", str(SETUP.parent / "remote" / "install.d" / "20-desktop.sh")],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert {
        "python3-gi",
        "gir1.2-gtk-3.0",
        "at-spi2-core",
        "libatk-adaptor",
        "xclip",
        "ffmpeg",
    } <= set(result.stdout.splitlines())


@pytest.mark.parametrize("args", [(), ("-v",), ("host", "extra")])
def test_bad_arguments_are_a_usage_error(args):
    result = run_setup(*args)
    assert result.returncode == 2
    assert result.stderr.startswith("Usage: ./setup HOST")

import subprocess
from pathlib import Path

SETUP = Path(__file__).resolve().parent.parent / "setup"


def run_setup(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SETUP), *args], check=False, capture_output=True, text=True
    )


def test_help_prints_usage():
    result = run_setup("--help")
    assert result.returncode == 0
    assert result.stdout.startswith("Usage: ./setup HOST")


def test_missing_host_is_a_usage_error():
    result = run_setup()
    assert result.returncode == 2
    assert result.stderr.startswith("Usage: ./setup HOST")


def test_installing_reports_that_it_is_not_built_yet():
    result = run_setup("HOST")
    assert result.returncode == 1
    assert "not built yet" in result.stderr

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


@pytest.mark.parametrize("args", [(), ("-v",), ("host", "extra")])
def test_bad_arguments_are_a_usage_error(args):
    result = run_setup(*args)
    assert result.returncode == 2
    assert result.stderr.startswith("Usage: ./setup HOST")

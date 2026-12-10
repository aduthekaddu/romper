"""Host mode: no --local-root means root, the host's own paths, and nothing else.

A run command without --local-root reads the host's runs. These tests run as
the ordinary test user, so every one of them must be refused before anything
is opened, created or written. The host paths themselves are only read back
here, never changed: the modes and owners under them are proven on a temporary
root in tests/test_runs_host_layout.py, and on the real host at B16.
"""

import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_runs_core_e2e import _cli_output, _romper_executable

CLI_TIMEOUT_SECONDS = 30
EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config/romper.example.toml"
# Every path a run command could reach in host mode. A refused command leaves
# each one exactly as it was, missing ones included.
HOST_PATHS = (
    Path("/var/lib/romper/runs"),
    Path("/var/log/romper"),
    Path("/var/log/romper/runs-audit.jsonl"),
    Path("/run/romper-runs"),
    Path("/etc/romper/romper.toml"),
)
HOST_COMMANDS = (
    ("list",),
    ("create", "--repo", "scratch", "--agent", "codex", "--prompt", "SYNTHETIC-HOST"),
    ("show", "abc123"),
    ("events", "abc123"),
    ("diff", "abc123"),
    ("stop", "abc123"),
    ("daemon",),
)


def _state(path: Path) -> object:
    """What a path looks like, including whether anything was added inside it:
    a directory's mtime moves when an entry appears."""
    try:
        info = path.lstat()
    except OSError as error:
        return f"absent ({error.errno})"
    return (info.st_mode, info.st_uid, info.st_gid, info.st_size, info.st_mtime_ns)


def _host_paths() -> dict[str, object]:
    return {str(path): _state(path) for path in HOST_PATHS}


def _tree(root: Path) -> dict[str, object]:
    return {
        str(path.relative_to(root)): _state(path) for path in sorted(root.rglob("*"))
    }


@pytest.fixture
def watched_home(tmp_path: Path) -> Iterator[Path]:
    """A temporary HOME and working directory, with nothing in either."""
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    yield home
    assert _tree(home) == {}, "a refused host command wrote inside HOME"


def _run_host_cli(
    *args: str, home: Path, timeout: float = CLI_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """A run command with no --local-root, as the ordinary test user."""
    return subprocess.run(
        [str(_romper_executable()), "run", *args, "--json"],
        cwd=home.parent,
        env={
            **{
                key: value
                for key, value in os.environ.items()
                if key not in ("HOME", "TMPDIR")
            },
            "HOME": str(home),
            "TMPDIR": str(home),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=timeout,
    )


def test_host_mode_requires_root_and_touches_nothing(watched_home: Path) -> None:
    before = _host_paths()
    outcomes = {}
    for command in HOST_COMMANDS:
        result = _run_host_cli(*command, home=watched_home)
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = {"error": f"not JSON: {_cli_output(result)}"}
        outcomes[command[0]] = {
            "returncode": result.returncode,
            "error": payload.get("error"),
        }

    assert outcomes == {
        command[0]: {"returncode": 1, "error": "requires_root"}
        for command in HOST_COMMANDS
    }
    assert _host_paths() == before, "a refused host command changed a host path"


def _settings(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / "romper.toml"
    path.write_text(
        EXAMPLE_CONFIG.read_text(encoding="utf-8") + extra, encoding="utf-8"
    )
    return path


def _run_node_env(config_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_romper_executable()), "node", "env", "--config", str(config_path)],
        cwd=config_path.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
    )


@pytest.mark.parametrize(
    ("extra", "key"),
    [
        (
            '\n[runs.repos.scratch]\npath = "repos/scratch"\n'
            'base_ref = "refs/heads/main"\n',
            "runs.repos.scratch.path",
        ),
        (
            '\n[runs.repos.scratch]\npath = "/srv/repos/scratch.git"\n'
            'base_ref = "main"\n',
            "runs.repos.scratch.base_ref",
        ),
        (
            '\n[runs.repos.scratch]\npath = "/srv/repos/scratch.git"\n'
            'base_ref = "refs/heads/main"\n[runs.sandbox]\nbwrap = "/usr/bin/bwrap"\n',
            "runs.repos",
        ),
    ],
)
def test_node_env_rejects_invalid_runs_section(
    tmp_path: Path, extra: str, key: str
) -> None:
    result = _run_node_env(_settings(tmp_path, extra))
    assert result.returncode == 1, _cli_output(result)
    assert key in result.stderr, _cli_output(result)
    assert result.stdout == "", _cli_output(result)


def test_node_env_accepts_valid_runs_section_with_host_only_paths(
    tmp_path: Path,
) -> None:
    # The path belongs to a host and does not exist here, so this proves the
    # check reads the shape alone and never the filesystem.
    host_only = Path("/srv/romper-repos/scratch.git")
    assert not host_only.exists()
    result = _run_node_env(
        _settings(
            tmp_path,
            f'\n[runs.repos.scratch]\npath = "{host_only}"\n'
            'base_ref = "refs/heads/main"\n',
        )
    )
    assert result.returncode == 0, _cli_output(result)
    values = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    assert values["ROMPER_HOSTNAME"] == "romper.example.com", _cli_output(result)

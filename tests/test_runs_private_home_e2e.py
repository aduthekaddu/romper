"""Each sandboxed worker gets a private Codex home that ends with its sandbox.

The fixture's codex-home mode is what these tests read. A marker in the
checkout makes each turn write what Codex keeps in its home: a credential file
and a copy renamed into place, an installation id, a session rollout and a
database. The first three hold a sentinel that must never reach a disk path.
The control test runs the same turn with no sandbox, so a sentinel that cannot
reach the disk at all cannot pass for a private home.
"""

import json
import os
from pathlib import Path

from test_runs_core_e2e import FIXTURE_TURNS_FILE, LocalRunsEnv
from test_runs_resume_thread_e2e import _seed_marker
from test_runs_sandbox_e2e import _completed_run

from romper.runs._codex_fixture import (
    CODEX_HOME_MARKER_FILE,
    CODEX_HOME_REPORT_FILE,
    CODEX_HOME_SENTINEL,
)

pytest_plugins = ["test_runs_core_e2e"]

P1 = "SYNTHETIC-PRIVATE-HOME-FIRST-PROMPT"


def _files_holding(root: Path, needle: bytes) -> set[str]:
    """Every regular file under this directory whose bytes hold the needle, by
    its path under the directory. No link is followed."""
    found = set()
    for current, dirs, files in os.walk(root):
        for name in files:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                continue
            if needle in path.read_bytes():
                found.add(str(path.relative_to(root)))
        dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
    return found


def _tree(root: Path) -> list[str]:
    """Every path under this directory, with no link followed."""
    paths = []
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            paths.append(str((Path(current) / name).relative_to(root)))
    return sorted(paths)


def _run_dir(runs_env: LocalRunsEnv, run_id: str) -> Path:
    return runs_env.state_dir / "runs" / run_id


def _codex_home_report(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    """What the worker of the last turn said about its Codex home."""
    path = _run_dir(runs_env, run_id) / "worktree" / CODEX_HOME_REPORT_FILE
    report: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    return report


def _thread_id(runs_env: LocalRunsEnv, run_id: str) -> str:
    """The thread the run's first worker opened, from the checkout's turn log."""
    path = _run_dir(runs_env, run_id) / "worktree" / FIXTURE_TURNS_FILE
    first = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    return str(first["thread_id"])


def test_codex_home_lands_in_the_run_home_without_the_sandbox(
    runs_env: LocalRunsEnv,
) -> None:
    """The control for the sandbox tests: with no sandbox the Codex home is
    `$HOME/.codex`, inside the run home on disk, so the credential, its copy
    and the installation id are all there after the turn."""
    _seed_marker(runs_env, CODEX_HOME_MARKER_FILE, "codex home\n")

    run_id = _completed_run(runs_env, P1)

    home = _run_dir(runs_env, run_id) / "home"
    thread = _thread_id(runs_env, run_id)
    assert _codex_home_report(runs_env, run_id) == {
        "codex_home": str(home / ".codex"),
        "sessions_read": [],
    }
    run_path = f"state/runs/{run_id}/home/.codex"
    assert _files_holding(runs_env.local_root, CODEX_HOME_SENTINEL) == {
        f"{run_path}/auth.json",
        f"{run_path}/x",
        f"{run_path}/installation_id",
    }
    assert _tree(home) == [
        ".codex",
        ".codex/auth.json",
        ".codex/installation_id",
        ".codex/sessions",
        f".codex/sessions/rollout-{thread}.jsonl",
        ".codex/state.sqlite",
        ".codex/x",
        ".fixture-thread.json",
    ]

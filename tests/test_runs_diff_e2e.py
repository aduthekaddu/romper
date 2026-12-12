"""`romper run diff` reads a settled run's patch from its trusted snapshot store."""

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    FIXTURE_PARTIAL_FILE,
    FIXTURE_TURNS_FILE,
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _create_scratch_run,
    _git_store,
    _kill_leftover_group,
    _read_table_rows,
    _run_git,
    _run_git_bytes,
    _run_id_args,
    _seed_hold_scratch_repo,
    _settle_for_cleanup,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_run_state,
)

from romper.runs import RunError, worktree

pytest_plugins = ["test_runs_core_e2e"]

MAX_PATCH_BYTES = 8 * 1024 * 1024
FIXTURE_PARTIAL_LINE = "+romper codex fixture partial output\n"
LARGE_FILE = "large.txt"
LARGE_LINE = "SYNTHETIC-LARGE-DIFF-LINE " + "x" * 37 + "\n"


def _diff(
    runs_env: LocalRunsEnv, run_id: str, *, as_json: bool = True
) -> subprocess.CompletedProcess[str]:
    args = ["run", "diff", run_id, "--local-root", str(runs_env.local_root)]
    return runs_env.run_cli(*args, *(["--json"] if as_json else []))


def _completed_run(runs_env: LocalRunsEnv, prompt: str) -> dict[str, object]:
    created = _create_scratch_run(runs_env, prompt)
    assert created.returncode == 0, _cli_output(created)
    run = json.loads(created.stdout)
    assert run["state"] == "completed", run
    return run


def _stop(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    stopped, payload = _cli_payload(runs_env, _run_id_args(runs_env, "stop", run_id))
    assert stopped.returncode == 0, _cli_output(stopped)
    assert payload["state"] == "stopped", payload
    return payload


def test_diff_reads_trusted_snapshot_not_worker_checkout(
    runs_env: LocalRunsEnv,
) -> None:
    run = _completed_run(runs_env, "SYNTHETIC-DIFF-TRUSTED")
    run_id = str(run["run_id"])
    run_dir = runs_env.state_dir / "runs" / run_id
    snapshots_git = run_dir / "snapshots.git"
    worktree = run_dir / "worktree"
    expected_patch = _git_store(
        runs_env, snapshots_git, "diff", str(run["base_sha"]), str(run["revision_sha"])
    )
    assert "+Updated by romper codex fixture.\n" in expected_patch

    # The worker owns its checkout: edit, add and move files and refs there.
    (worktree / "README.md").write_text("WORKTREE-TAMPER-EDIT\n", encoding="utf-8")
    (worktree / "tamper-added.txt").write_text("WORKTREE-TAMPER-ADD\n", "utf-8")
    (worktree / "fixture-output.txt").rename(worktree / "tamper-moved.txt")
    ceiling = runs_env.local_root
    _run_git(worktree, "add", "--all", ceiling=ceiling)
    _run_git(worktree, "commit", "--quiet", "-m", "WORKTREE-TAMPER", ceiling=ceiling)
    for ref in ("refs/romper/latest", "refs/romper/base"):
        _run_git(worktree, "update-ref", ref, "HEAD", ceiling=ceiling)

    db_path = runs_env.state_dir / "runs.sqlite3"
    audit_before = runs_env.audit_log.read_bytes()
    rows_before = {
        table: _read_table_rows(db_path, table) for table in ("runs", "events")
    }
    refs_before = _git_store(runs_env, snapshots_git, "show-ref")

    diffed = _diff(runs_env, run_id)
    assert diffed.returncode == 0, _cli_output(diffed)
    assert json.loads(diffed.stdout) == {
        "run_id": run_id,
        "base_sha": run["base_sha"],
        "revision_sha": run["revision_sha"],
        "tree_sha": run["tree_sha"],
        "files": [
            {"path": "README.md", "status": "modified"},
            {"path": "fixture-output.txt", "status": "added"},
            {"path": FIXTURE_TURNS_FILE, "status": "added"},
        ],
        "patch": expected_patch,
    }
    assert "TAMPER" not in diffed.stdout + diffed.stderr

    text = _diff(runs_env, run_id, as_json=False)
    assert text.returncode == 0, _cli_output(text)
    assert text.stdout == expected_patch
    assert text.stderr == ""

    assert runs_env.audit_log.read_bytes() == audit_before
    assert {
        table: _read_table_rows(db_path, table) for table in ("runs", "events")
    } == rows_before
    assert _git_store(runs_env, snapshots_git, "show-ref") == refs_before


def test_diff_refuses_failed_snapshot(runs_env: LocalRunsEnv) -> None:
    _seed_hold_scratch_repo(runs_env)
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DIFF-FAILED")
        pids = _wait_for_hold_ready(runs_env, run_id)
        os.mkfifo(runs_env.state_dir / "runs" / run_id / "worktree" / "unsafe.fifo")
        stopped, stop_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stopped.returncode == 1, _cli_output(stopped)
        assert stop_payload["error"] == "snapshot_unsafe", stop_payload
        assert stop_payload["state"] == "failed", stop_payload

        refused = _diff(runs_env, run_id)
        assert refused.returncode == 1, _cli_output(refused)
        payload = json.loads(refused.stdout)
        assert payload["error"] == "snapshot_unverified", payload
        assert payload["run_id"] == run_id, payload
        assert payload["state"] == "failed", payload
        assert "patch" not in payload and "files" not in payload, payload

        text = _diff(runs_env, run_id, as_json=False)
        assert text.returncode == 1, _cli_output(text)
        assert text.stdout == ""
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_diff_refuses_until_a_revision_exists(runs_env: LocalRunsEnv) -> None:
    base_sha = _seed_hold_scratch_repo(runs_env)
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DIFF-EARLY")
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))

        early = _diff(runs_env, run_id)
        assert early.returncode == 1, _cli_output(early)
        payload = json.loads(early.stdout)
        assert payload["error"] == "snapshot_unavailable", payload
        assert payload["state"] == "running", payload
        assert "patch" not in payload and "files" not in payload, payload

        worktree = runs_env.state_dir / "runs" / run_id / "worktree"
        (worktree / "README.md").rename(worktree / "README-moved.md")
        stopped = _stop(runs_env, run_id)
        diffed = _diff(runs_env, run_id)
        assert diffed.returncode == 0, _cli_output(diffed)
        result = json.loads(diffed.stdout)
        assert result["base_sha"] == base_sha
        assert result["revision_sha"] == stopped["revision_sha"]
        assert result["tree_sha"] == stopped["tree_sha"]
        for changed in (
            {"path": FIXTURE_PARTIAL_FILE, "status": "added"},
            {"path": "README-moved.md", "status": "added"},
            {"path": "README.md", "status": "deleted"},
        ):
            assert changed in result["files"], result["files"]
        assert FIXTURE_PARTIAL_LINE in result["patch"]
        assert "rename from" not in result["patch"]
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_diff_shows_an_empty_patch_when_the_revision_keeps_the_base_tree(
    runs_env: LocalRunsEnv,
) -> None:
    run = _completed_run(runs_env, "SYNTHETIC-DIFF-EMPTY")
    run_id = str(run["run_id"])
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    db_path = runs_env.state_dir / "runs.sqlite3"

    # Store the snapshot of a worker that changed nothing: the base tree.
    base_tree = _git_store(
        runs_env, snapshots_git, "rev-parse", f"{runs_env.base_sha}^{{tree}}"
    ).strip()
    unchanged = _git_store(
        runs_env,
        snapshots_git,
        "commit-tree",
        base_tree,
        "-p",
        runs_env.base_sha,
        "-m",
        "SYNTHETIC-DIFF-EMPTY",
    ).strip()
    _git_store(runs_env, snapshots_git, "update-ref", "refs/romper/latest", unchanged)
    _set_run_column(db_path, run_id, "revision_sha", unchanged)
    _set_run_column(db_path, run_id, "tree_sha", base_tree)

    diffed = _diff(runs_env, run_id)
    assert diffed.returncode == 0, _cli_output(diffed)
    assert json.loads(diffed.stdout) == {
        "run_id": run_id,
        "base_sha": runs_env.base_sha,
        "revision_sha": unchanged,
        "tree_sha": base_tree,
        "files": [],
        "patch": "",
    }
    text = _diff(runs_env, run_id, as_json=False)
    assert text.returncode == 0, _cli_output(text)
    assert text.stdout == ""


def test_diff_replaces_bytes_that_are_not_utf8(runs_env: LocalRunsEnv) -> None:
    _seed_hold_scratch_repo(runs_env)
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DIFF-LATIN1")
        pids = _wait_for_hold_ready(runs_env, run_id)
        run_dir = runs_env.state_dir / "runs" / run_id
        (run_dir / "worktree" / "latin1.txt").write_bytes(b"caf\xe9 au lait\n")
        stopped = _stop(runs_env, run_id)
        raw_patch = _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(run_dir / "snapshots.git"),
            "diff",
            str(stopped["base_sha"]),
            str(stopped["revision_sha"]),
            ceiling=runs_env.local_root,
        )
        assert b"+caf\xe9 au lait\n" in raw_patch
        expected_patch = raw_patch.decode("utf-8", errors="replace")

        diffed = _diff(runs_env, run_id)
        assert diffed.returncode == 0, _cli_output(diffed)
        result = json.loads(diffed.stdout)
        assert {"path": "latin1.txt", "status": "added"} in result["files"]
        assert result["patch"] == expected_patch
        assert "+caf\ufffd au lait\n" in result["patch"]

        text = _diff(runs_env, run_id, as_json=False)
        assert text.returncode == 0, _cli_output(text)
        assert text.stdout == expected_patch
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


@pytest.mark.parametrize(
    "file_lines",
    [
        pytest.param(9 * 1024 * 1024 // len(LARGE_LINE), id="over-limit"),
        pytest.param(
            (MAX_PATCH_BYTES - 4096) // (len(LARGE_LINE) + 1), id="under-limit-control"
        ),
    ],
)
def test_diff_refuses_patch_over_8_mib(runs_env: LocalRunsEnv, file_lines: int) -> None:
    # Each added line costs its bytes plus the "+" git puts in front.
    over_limit = file_lines * (len(LARGE_LINE) + 1) > MAX_PATCH_BYTES
    _seed_hold_scratch_repo(runs_env)
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-DIFF-LARGE")
        pids = _wait_for_hold_ready(runs_env, run_id)
        large = runs_env.state_dir / "runs" / run_id / "worktree" / LARGE_FILE
        large.write_text(LARGE_LINE * file_lines, encoding="utf-8")
        _stop(runs_env, run_id)

        diffed = _diff(runs_env, run_id)
        assert diffed.returncode == (1 if over_limit else 0), _cli_output(diffed)[:4096]
        payload = json.loads(diffed.stdout)
        files = payload.get("files", [])
        assert {"path": LARGE_FILE, "status": "added"} in files, sorted(payload)
        if over_limit:
            assert payload["error"] == "diff_too_large", payload
            assert payload["state"] == "stopped", payload
            assert "patch" not in payload, sorted(payload)
            assert len(diffed.stdout) < 64 * 1024
        else:
            patch = payload["patch"]
            assert MAX_PATCH_BYTES - 8192 < len(patch.encode()) <= MAX_PATCH_BYTES
            assert patch.count("\n+" + LARGE_LINE[:-1]) == file_lines
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


@pytest.mark.parametrize(
    ("tamper", "code"),
    [
        ("latest_moved", "snapshot_unverified"),
        ("latest_deleted", "snapshot_unverified"),
        ("base_moved", "snapshot_unverified"),
        ("base_deleted", "snapshot_unverified"),
        ("row_base_changed", "snapshot_unverified"),
        ("row_tree_changed", "snapshot_unverified"),
        ("row_revision_missing", "snapshot_unavailable"),
        ("revision_object_missing", "snapshot_unverified"),
        ("store_missing", "snapshot_unverified"),
        ("run_dir_missing", "snapshot_unverified"),
    ],
)
def test_diff_refuses_when_snapshot_store_disagrees_with_the_row(
    runs_env: LocalRunsEnv, tamper: str, code: str
) -> None:
    run = _completed_run(runs_env, "SYNTHETIC-DIFF-DISAGREE")
    run_id = str(run["run_id"])
    revision_sha = str(run["revision_sha"])
    run_dir = runs_env.state_dir / "runs" / run_id
    snapshots_git = run_dir / "snapshots.git"
    db_path = runs_env.state_dir / "runs.sqlite3"
    agreed = _diff(runs_env, run_id)
    assert agreed.returncode == 0, _cli_output(agreed)

    def store(*args: str) -> str:
        return _git_store(runs_env, snapshots_git, *args)

    if tamper == "latest_moved":
        store("update-ref", "refs/romper/latest", runs_env.base_sha)
    elif tamper == "latest_deleted":
        store("update-ref", "-d", "refs/romper/latest")
    elif tamper == "base_moved":
        store("update-ref", "refs/romper/base", revision_sha)
    elif tamper == "base_deleted":
        store("update-ref", "-d", "refs/romper/base")
    elif tamper == "row_base_changed":
        _set_run_column(db_path, run_id, "base_sha", revision_sha)
    elif tamper == "row_tree_changed":
        base_tree = store("rev-parse", f"{runs_env.base_sha}^{{tree}}").strip()
        _set_run_column(db_path, run_id, "tree_sha", base_tree)
    elif tamper == "row_revision_missing":
        _set_run_column(db_path, run_id, "revision_sha", None)
    elif tamper == "revision_object_missing":
        (snapshots_git / "objects" / revision_sha[:2] / revision_sha[2:]).unlink()
    elif tamper == "store_missing":
        shutil.rmtree(snapshots_git)
    else:
        assert tamper == "run_dir_missing", tamper
        shutil.rmtree(run_dir)

    refused = _diff(runs_env, run_id)
    assert refused.returncode == 1, _cli_output(refused)
    payload = json.loads(refused.stdout)
    assert payload["error"] == code, payload
    assert payload["run_id"] == run_id, payload
    assert payload["state"] == "completed", payload
    assert "patch" not in payload and "files" not in payload, payload


def _set_run_column(db_path: Path, run_id: str, column: str, value: object) -> None:
    assert column in {"base_sha", "tree_sha", "revision_sha"}, column
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                f"UPDATE runs SET {column} = ? WHERE run_id = ?", (value, run_id)
            )
    finally:
        conn.close()


def _fake_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Put a git on PATH that records its pid, then runs body."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "git.pid"
    git = bin_dir / "git"
    git.write_text(
        f"#!/bin/sh\necho $$ > {pid_file}.tmp\nmv {pid_file}.tmp {pid_file}\n{body}\n",
        encoding="utf-8",
    )
    git.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return pid_file


def _child_reaped(pid_file: Path) -> bool:
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        exited, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return True
    if exited == 0:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    return False


def _read_git(tmp_path: Path) -> bytes | None:
    return worktree._run_git_bytes_limited(
        "diff", cwd=tmp_path, ceiling=tmp_path, limit=1024
    )


def test_git_reader_never_signals_a_reaped_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(tmp_path, monkeypatch, "echo patch-bytes")
    monkeypatch.setattr(worktree, "GIT_TIMEOUT_SECONDS", 1.0)
    real_waitpid, real_kill = os.waitpid, os.kill
    reaped: set[int] = set()
    signalled_after_reap: list[tuple[int, int]] = []

    def slow_waitpid(pid: int, options: int) -> tuple[int, int]:
        result = real_waitpid(pid, options)
        if result[0] == pid:
            reaped.add(pid)
            # The kernel may hand the pid to a new process from here on.
            time.sleep(1.5)
        return result

    def recording_kill(pid: int, sig: int) -> None:
        if pid in reaped:
            signalled_after_reap.append((pid, sig))
            return
        real_kill(pid, sig)

    monkeypatch.setattr(os, "waitpid", slow_waitpid)
    monkeypatch.setattr(os, "kill", recording_kill)

    assert _read_git(tmp_path) == b"patch-bytes\n"
    assert signalled_after_reap == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("exec sleep 30", id="silent"),
        pytest.param("exec 1>&-\nexec sleep 30", id="closed-stdout"),
    ],
)
def test_git_reader_kills_and_reaps_git_past_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    pid_file = _fake_git(tmp_path, monkeypatch, body)
    monkeypatch.setattr(worktree, "GIT_TIMEOUT_SECONDS", 1.0)

    started = time.monotonic()
    with pytest.raises(RunError) as raised:
        _read_git(tmp_path)
    assert raised.value.code == "git_failed"
    assert time.monotonic() - started < 10.0
    assert _child_reaped(pid_file), "git outlived its deadline"


def test_git_reader_kills_and_reaps_git_when_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = _fake_git(tmp_path, monkeypatch, "exec sleep 30")

    def interrupt_once_git_runs(signum: int, frame: object) -> None:
        if not pid_file.exists():
            signal.setitimer(signal.ITIMER_REAL, 0.05)
            return
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGALRM, interrupt_once_git_runs)
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.2)
        with pytest.raises(KeyboardInterrupt):
            _read_git(tmp_path)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert _child_reaped(pid_file), "git kept running after the interrupt"

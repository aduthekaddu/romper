import fcntl
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

CLI_TIMEOUT_SECONDS = 30
SYNTHETIC_COMMITTER_NAME = "Romper Test"
SYNTHETIC_COMMITTER_EMAIL = "you@example.com"


def _romper_executable() -> Path:
    candidate = Path(sys.executable).with_name("romper")
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    found = shutil.which("romper")
    if found is not None:
        return Path(found)
    raise AssertionError("installed romper console executable not found")


def _git_env(ceiling: Path) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_CEILING_DIRECTORIES=str(ceiling),
    )
    return env


def _run_git(
    repo: Path,
    *args: str,
    ceiling: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.excludesFile=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"user.name={SYNTHETIC_COMMITTER_NAME}",
            "-c",
            f"user.email={SYNTHETIC_COMMITTER_EMAIL}",
            *args,
        ],
        cwd=repo,
        env=_git_env(ceiling),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=CLI_TIMEOUT_SECONDS,
        umask=0o022,
    )


def _seed_scratch_repo(repo_dir: Path, *, ceiling: Path) -> str:
    previous_umask = os.umask(0o022)
    try:
        repo_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    finally:
        os.umask(previous_umask)
    _run_git(
        repo_dir, "-c", "init.defaultBranch=main", "init", "--quiet", ceiling=ceiling
    )
    (repo_dir / "README.md").write_text(
        "synthetic scratch fixture\n",
        encoding="utf-8",
    )
    _run_git(repo_dir, "add", "README.md", ceiling=ceiling)
    _run_git(
        repo_dir,
        "commit",
        "--quiet",
        "-m",
        "Initial synthetic fixture",
        ceiling=ceiling,
    )
    return _run_git(repo_dir, "rev-parse", "HEAD", ceiling=ceiling).stdout.strip()


def _write_runs_config(config_path: Path, repos: dict[str, Path]) -> Path:
    lines: list[str] = []
    for slug, repo_path in repos.items():
        lines.append(f"[runs.repos.{slug}]")
        lines.append(f"path = {json.dumps(str(repo_path))}")
        lines.append('base_ref = "refs/heads/main"')
        lines.append("")
    config_path.write_text("\n".join(lines), encoding="utf-8")
    return config_path


def _run_romper_cli(
    *args: str,
    cwd: Path,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_romper_executable()), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=timeout,
    )


def _read_audit_records(audit_path: Path) -> tuple[str, list[dict[str, object]]]:
    assert not audit_path.is_symlink(), (
        f"audit path must not be a symlink: {audit_path}"
    )
    assert audit_path.is_file(), f"expected audit log at {audit_path}"
    info = audit_path.lstat()
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o600
    raw_text = audit_path.read_text(encoding="utf-8")
    lines = raw_text.splitlines()
    assert lines, f"expected at least one JSONL record in {audit_path}"
    records = [json.loads(line) for line in lines]
    assert all(isinstance(record, dict) for record in records)
    return raw_text, records


@dataclass(frozen=True)
class LocalRunsEnv:
    local_root: Path
    config_path: Path
    scratch_repo: Path
    base_sha: str

    @property
    def audit_log(self) -> Path:
        return self.local_root / "logs" / "runs-audit.jsonl"

    @property
    def state_dir(self) -> Path:
        return self.local_root / "state"

    def run_cli(
        self,
        *args: str,
        timeout: float = CLI_TIMEOUT_SECONDS,
    ) -> subprocess.CompletedProcess[str]:
        return _run_romper_cli(*args, cwd=self.local_root, timeout=timeout)


@pytest.fixture
def unserved_runs_env(tmp_path: Path) -> LocalRunsEnv:
    """A local root with one approved scratch repository and no run daemon.

    Used by a test that starts its own daemon, by a test whose contract is
    that a refusal leaves no run state at all, and by the tests of the 3A
    per-run owner that B8 rewrites.
    """
    local_root = tmp_path.resolve() / "local-root"
    local_root.mkdir(mode=0o700)
    local_root.chmod(0o700)
    scratch_repo = local_root / "repos" / "scratch"
    base_sha = _seed_scratch_repo(scratch_repo, ceiling=local_root)
    config_path = _write_runs_config(
        local_root / "romper.toml",
        {"scratch": scratch_repo},
    )
    return LocalRunsEnv(
        local_root=local_root,
        config_path=config_path,
        scratch_repo=scratch_repo,
        base_sha=base_sha,
    )


@pytest.fixture
def runs_env(unserved_runs_env: LocalRunsEnv, run_daemon) -> LocalRunsEnv:
    """The same root with a `romper run daemon` serving it, ready. Every run a
    test creates here is owned by that daemon, never by a per-run owner."""
    daemon = run_daemon(unserved_runs_env.local_root, unserved_runs_env.config_path)
    assert daemon.notify == "READY=1", daemon.output()
    return unserved_runs_env


def test_create_rejects_unapproved_repo(unserved_runs_env: LocalRunsEnv) -> None:
    # A run daemon serving this root would create the state this test
    # checks is absent, so no daemon runs here.
    runs_env = unserved_runs_env
    prompt_marker = "SYNTHETIC-UNAPPROVED-REPO-MARKER"
    prompt = f"{prompt_marker}-café"

    result = runs_env.run_cli(
        "run",
        "create",
        "--repo",
        "forbidden",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--wait",
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )

    assert result.returncode == 1, result.stderr or result.stdout

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload.get("error") == "repo_not_allowed"

    assert not (runs_env.state_dir / "runs.sqlite3").exists()
    assert not list(runs_env.local_root.rglob("*.sqlite3*"))
    assert not (runs_env.state_dir / "runs").exists()
    assert not list(runs_env.local_root.rglob("worktree"))
    assert not list(runs_env.local_root.rglob("snapshots.git"))

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    assert prompt_marker not in raw_audit
    assert len(records) == 1
    record = records[0]
    assert record.get("action") == "create"
    assert record.get("outcome") == "denied"
    prompt_bytes = prompt.encode("utf-8")
    assert record.get("prompt") == {
        "length": len(prompt_bytes),
        "sha256": hashlib.sha256(prompt_bytes).hexdigest(),
    }


def test_create_refuses_when_audit_unwritable(
    unserved_runs_env: LocalRunsEnv,
    tmp_path: Path,
) -> None:
    # A run daemon serving this root would create the state this test
    # checks is absent, so no daemon runs here.
    runs_env = unserved_runs_env
    sentinel_dir = tmp_path.resolve() / "sentinel"
    sentinel_dir.mkdir(mode=0o700)
    sentinel_dir.chmod(0o700)
    sentinel = sentinel_dir / "audit-sentinel.txt"
    sentinel_text = "SYNTHETIC-AUDIT-SENTINEL-UNCHANGED\n"
    sentinel.write_text(sentinel_text, encoding="utf-8")
    sentinel.chmod(0o600)
    sentinel_before = sentinel.lstat()

    logs_dir = runs_env.audit_log.parent
    logs_dir.mkdir(mode=0o700)
    logs_dir.chmod(0o700)
    runs_env.audit_log.symlink_to(sentinel)
    assert runs_env.audit_log.is_symlink()
    assert runs_env.audit_log.resolve(strict=True) == sentinel

    tmp_entries_before = sorted(path.name for path in tmp_path.resolve().iterdir())
    root_entries_before = sorted(path.name for path in runs_env.local_root.iterdir())
    config_before = runs_env.config_path.read_text(encoding="utf-8")

    prompt = "SYNTHETIC-AUDIT-PROBE"
    result = runs_env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--wait",
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )

    assert result.returncode == 1, result.stderr or result.stdout

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload.get("error") == "audit_unavailable"
    assert isinstance(payload.get("message"), str) and payload["message"]
    assert prompt not in result.stdout
    assert prompt not in result.stderr

    assert runs_env.audit_log.is_symlink()
    assert runs_env.audit_log.resolve(strict=True) == sentinel
    previous_audit = runs_env.audit_log.with_name("runs-audit.jsonl.1")
    assert not previous_audit.exists()
    assert not previous_audit.is_symlink()
    assert sentinel.is_file() and not sentinel.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == sentinel_text
    sentinel_after = sentinel.lstat()
    assert (sentinel_after.st_dev, sentinel_after.st_ino) == (
        sentinel_before.st_dev,
        sentinel_before.st_ino,
    )
    assert stat.S_IMODE(sentinel_after.st_mode) == 0o600
    assert sorted(path.name for path in sentinel_dir.iterdir()) == [sentinel.name]

    assert not runs_env.state_dir.exists()
    assert not (runs_env.state_dir / "runs.sqlite3").exists()
    assert not list(runs_env.local_root.rglob("*.sqlite*"))
    assert not (runs_env.state_dir / "runs").exists()
    assert not list(runs_env.local_root.rglob("worktree"))
    assert not list(runs_env.local_root.rglob("snapshots.git"))
    assert (
        sorted(path.name for path in tmp_path.resolve().iterdir()) == tmp_entries_before
    )
    assert (
        sorted(path.name for path in runs_env.local_root.iterdir())
        == root_entries_before
    )
    assert sorted(path.name for path in logs_dir.iterdir()) == [runs_env.audit_log.name]
    assert runs_env.config_path.read_text(encoding="utf-8") == config_before

    head_sha = _run_git(
        runs_env.scratch_repo,
        "rev-parse",
        "HEAD",
        ceiling=runs_env.local_root,
    ).stdout.strip()
    assert head_sha == runs_env.base_sha
    status = _run_git(
        runs_env.scratch_repo,
        "status",
        "--porcelain",
        ceiling=runs_env.local_root,
    ).stdout
    assert status == ""
    refs = _run_git(
        runs_env.scratch_repo,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        ceiling=runs_env.local_root,
    ).stdout.splitlines()
    assert refs == [f"refs/heads/main {runs_env.base_sha}"]
    assert (runs_env.scratch_repo / "README.md").read_text(
        encoding="utf-8"
    ) == "synthetic scratch fixture\n"


INITIAL_README_TEXT = "synthetic scratch fixture\n"
RUN_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
SHA40_RE = re.compile(r"[0-9a-f]{40}")
CANONICAL_EVENT_TYPES = frozenset(
    {
        "run.queued",
        "run.started",
        "message.user",
        "message.assistant",
        "tool.started",
        "tool.finished",
        "command.output",
        "file.changed",
        "approval.requested",
        "artifact.created",
        "usage.updated",
        "run.finished",
    }
)


def _prompt_digest(prompt: str) -> dict[str, int | str]:
    prompt_bytes = prompt.encode("utf-8")
    return {
        "length": len(prompt_bytes),
        "sha256": hashlib.sha256(prompt_bytes).hexdigest(),
    }


def _parse_utc(value: object) -> datetime:
    assert isinstance(value, str) and value, f"expected ISO timestamp, got {value!r}"
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None and parsed.utcoffset() is not None, (
        f"expected timezone-aware timestamp, got {value!r}"
    )
    return parsed.astimezone(UTC)


def _cli_output(result: subprocess.CompletedProcess[str]) -> str:
    return f"rc={result.returncode}\nstdout={result.stdout!r}\nstderr={result.stderr!r}"


def _create_scratch_run(
    runs_env: LocalRunsEnv,
    prompt: str,
) -> subprocess.CompletedProcess[str]:
    return runs_env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--wait",
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )


def _git_store(runs_env: LocalRunsEnv, snapshots_git: Path, *args: str) -> str:
    return _run_git(
        runs_env.local_root,
        "--git-dir",
        str(snapshots_git),
        *args,
        ceiling=runs_env.local_root,
    ).stdout


def _run_git_bytes(
    cwd: Path,
    *args: str,
    ceiling: Path,
) -> bytes:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.excludesFile=/dev/null",
            *args,
        ],
        cwd=cwd,
        env=_git_env(ceiling),
        capture_output=True,
        check=True,
        timeout=CLI_TIMEOUT_SECONDS,
    ).stdout


def _has_runs_table(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runs'"
        ).fetchone()
        return found is not None
    finally:
        conn.close()


def _read_runs_table(db_path: Path) -> list[dict[str, object]]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [dict(row) for row in conn.execute("SELECT * FROM runs").fetchall()]
    finally:
        conn.close()


def _row_run_id(row: dict[str, object]) -> object:
    return row["run_id"] if "run_id" in row else row["id"]


def _assert_source_repo_unchanged(
    runs_env: LocalRunsEnv,
    *,
    expected_head: str,
    expected_entries: list[str],
) -> None:
    head_sha = _run_git(
        runs_env.scratch_repo,
        "rev-parse",
        "HEAD",
        ceiling=runs_env.local_root,
    ).stdout.strip()
    assert head_sha == expected_head
    status = _run_git(
        runs_env.scratch_repo,
        "status",
        "--porcelain",
        ceiling=runs_env.local_root,
    ).stdout
    assert status == ""
    refs = _run_git(
        runs_env.scratch_repo,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        ceiling=runs_env.local_root,
    ).stdout.splitlines()
    assert refs == [f"refs/heads/main {expected_head}"]
    remotes = _run_git(
        runs_env.scratch_repo,
        "remote",
        "-v",
        ceiling=runs_env.local_root,
    ).stdout
    assert remotes == ""
    entries = sorted(
        path.name for path in runs_env.scratch_repo.iterdir() if path.name != ".git"
    )
    assert entries == expected_entries
    assert (runs_env.scratch_repo / "README.md").read_text(
        encoding="utf-8"
    ) == INITIAL_README_TEXT


def test_create_show_completes_with_trusted_snapshot(
    runs_env: LocalRunsEnv,
) -> None:
    prompt = "SYNTHETIC-FIXTURE-PROOF"
    result = _create_scratch_run(runs_env, prompt)
    assert result.returncode == 0, _cli_output(result)

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    run_id = payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), payload
    assert payload.get("state") == "completed"
    assert payload.get("snapshot_status") == "verified"
    assert payload.get("base_sha") == runs_env.base_sha
    revision_sha = payload.get("revision_sha")
    tree_sha = payload.get("tree_sha")
    assert isinstance(revision_sha, str) and SHA40_RE.fullmatch(revision_sha)
    assert isinstance(tree_sha, str) and SHA40_RE.fullmatch(tree_sha)
    assert revision_sha != runs_env.base_sha

    run_dir = runs_env.state_dir / "runs" / run_id
    expected_worktree = run_dir / "worktree"
    assert payload.get("worktree") == str(expected_worktree)
    assert expected_worktree.is_dir() and not expected_worktree.is_symlink()

    worktree_readme = expected_worktree / "README.md"
    worktree_output = expected_worktree / "fixture-output.txt"
    assert worktree_readme.is_file() and not worktree_readme.is_symlink()
    assert worktree_output.is_file() and not worktree_output.is_symlink()
    readme_after = worktree_readme.read_bytes()
    output_bytes = worktree_output.read_bytes()
    assert readme_after != INITIAL_README_TEXT.encode("utf-8") and readme_after.strip()
    assert output_bytes.strip()
    worktree_entries = sorted(
        path.name for path in expected_worktree.iterdir() if path.name != ".git"
    )
    assert worktree_entries == ["README.md", "fixture-output.txt"]
    worktree_status = _run_git(
        expected_worktree,
        "status",
        "--porcelain",
        ceiling=runs_env.local_root,
    ).stdout.splitlines()
    assert set(worktree_status) == {" M README.md", "?? fixture-output.txt"}
    assert (
        _run_git(
            expected_worktree,
            "rev-parse",
            "HEAD",
            ceiling=runs_env.local_root,
        ).stdout.strip()
        == runs_env.base_sha
    )

    snapshots_git = run_dir / "snapshots.git"
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert not snapshots_git.is_relative_to(expected_worktree)
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/base^{commit}",
        ).strip()
        == runs_env.base_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/latest^{commit}",
        ).strip()
        == revision_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^",
        ).strip()
        == runs_env.base_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^{{tree}}",
        ).strip()
        == tree_sha
    )
    assert _git_store(
        runs_env,
        snapshots_git,
        "ls-tree",
        "--name-only",
        "-r",
        tree_sha,
    ).splitlines() == ["README.md", "fixture-output.txt"]
    assert _git_store(
        runs_env,
        snapshots_git,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "--name-status",
        "-r",
        runs_env.base_sha,
        revision_sha,
    ).splitlines() == ["M\tREADME.md", "A\tfixture-output.txt"]
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:README.md",
            ceiling=runs_env.local_root,
        )
        == readme_after
    )
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:fixture-output.txt",
            ceiling=runs_env.local_root,
        )
        == output_bytes
    )

    show_result = runs_env.run_cli(
        "run",
        "show",
        run_id,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert show_result.returncode == 0, _cli_output(show_result)
    show_payload = json.loads(show_result.stdout)
    assert isinstance(show_payload, dict)
    assert show_payload.get("run_id") == run_id
    assert show_payload.get("state") == "completed"
    assert show_payload.get("snapshot_status") == "verified"
    assert show_payload.get("base_sha") == runs_env.base_sha
    assert show_payload.get("revision_sha") == revision_sha
    assert show_payload.get("tree_sha") == tree_sha
    assert show_payload.get("worktree") == str(expected_worktree)
    started_time = _parse_utc(show_payload.get("started_at"))

    events = show_payload.get("events")
    assert isinstance(events, list) and len(events) >= 6
    assert all(isinstance(event, dict) for event in events)
    assert [event.get("seq") for event in events] == list(range(1, len(events) + 1))
    event_types = [event.get("type") for event in events]
    assert set(event_types) <= CANONICAL_EVENT_TYPES
    assert event_types[:3] == ["run.queued", "run.started", "message.user"]
    assert event_types[-1] == "run.finished"
    middle_types = event_types[3:-1]
    assert "message.assistant" in middle_types
    assert "file.changed" in middle_types
    event_times = [_parse_utc(event.get("created_at")) for event in events]
    assert event_times == sorted(event_times)

    db_path = runs_env.state_dir / "runs.sqlite3"
    assert db_path.is_file() and not db_path.is_symlink()
    run_rows = _read_runs_table(db_path)
    assert len(run_rows) == 1
    run_row = run_rows[0]
    assert _row_run_id(run_row) == run_id
    assert run_row["state"] == "completed"
    assert run_row["snapshot_status"] == "verified"
    assert run_row["base_sha"] == runs_env.base_sha
    assert run_row["revision_sha"] == revision_sha
    assert run_row["tree_sha"] == tree_sha
    assert _parse_utc(run_row["started_at"]) == started_time

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=runs_env.base_sha,
        expected_entries=["README.md"],
    )

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    assert len(records) == 1
    record = records[0]
    assert record.get("action") == "create"
    assert record.get("outcome") == "requested"
    assert record.get("repo") == "scratch"
    assert record.get("agent") == "codex"
    assert record.get("prompt") == _prompt_digest(prompt)
    audit_time = _parse_utc(record.get("time"))
    assert audit_time <= event_times[0]
    assert audit_time <= started_time <= event_times[-1]


def test_create_refuses_unsafe_snapshot_inputs(
    runs_env: LocalRunsEnv,
    tmp_path: Path,
) -> None:
    outside_dir = tmp_path.resolve() / "outside-sentinel"
    outside_dir.mkdir(mode=0o700)
    outside_dir.chmod(0o700)
    outside_file = outside_dir / "inert-target.txt"
    outside_marker = "SYNTHETIC-OUTSIDE-CONTENT-SENTINEL"
    outside_text = f"{outside_marker}\n"
    outside_file.write_text(outside_text, encoding="utf-8")
    outside_file.chmod(0o600)
    outside_before = outside_file.lstat()

    escape_link = runs_env.scratch_repo / "escape-link.txt"
    escape_link.symlink_to(outside_file)
    assert escape_link.is_symlink()
    assert escape_link.resolve(strict=True) == outside_file
    _run_git(
        runs_env.scratch_repo,
        "add",
        "escape-link.txt",
        ceiling=runs_env.local_root,
    )
    _run_git(
        runs_env.scratch_repo,
        "commit",
        "--quiet",
        "-m",
        "Seed tracked escaping symlink",
        ceiling=runs_env.local_root,
    )
    seeded_head = _run_git(
        runs_env.scratch_repo,
        "rev-parse",
        "HEAD",
        ceiling=runs_env.local_root,
    ).stdout.strip()

    prompt = "SYNTHETIC-UNSAFE-SNAPSHOT-PROOF"
    result = _create_scratch_run(runs_env, prompt)
    assert result.returncode == 1, _cli_output(result)

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload.get("error") == "snapshot_unsafe", payload
    assert isinstance(payload.get("message"), str) and payload["message"]
    assert outside_marker not in result.stdout
    assert outside_marker not in result.stderr
    assert prompt not in result.stdout
    assert prompt not in result.stderr

    outside_bytes = outside_marker.encode("utf-8")
    for snapshots_git in runs_env.local_root.rglob("snapshots.git"):
        latest_ref = subprocess.run(
            [
                "git",
                "--git-dir",
                str(snapshots_git),
                "show-ref",
                "--verify",
                "--quiet",
                "refs/romper/latest",
            ],
            cwd=runs_env.local_root,
            env=_git_env(runs_env.local_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=CLI_TIMEOUT_SECONDS,
        )
        assert latest_ref.returncode != 0, (
            f"unsafe snapshot must not create refs/romper/latest in {snapshots_git}"
        )
        all_objects = _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "--batch-all-objects",
            "--batch",
            ceiling=runs_env.local_root,
        )
        assert outside_bytes not in all_objects

    if runs_env.state_dir.exists():
        for path in runs_env.state_dir.rglob("*"):
            if stat.S_ISREG(path.lstat().st_mode):
                assert outside_bytes not in path.read_bytes(), (
                    f"outside synthetic content leaked into {path}"
                )

    db_path = runs_env.state_dir / "runs.sqlite3"
    run_id = payload.get("run_id")
    run_rows: list[dict[str, object]] = []
    if db_path.exists():
        run_rows = _read_runs_table(db_path)
        for row in run_rows:
            assert row["state"] == "failed"
            assert row["snapshot_status"] == "failed"
            assert row.get("revision_sha") is None
            assert row.get("tree_sha") is None
    if isinstance(run_id, str) and run_id:
        assert len(run_rows) == 1
        assert _row_run_id(run_rows[0]) == run_id
    for row in run_rows:
        row_id = str(_row_run_id(row))
        show_result = runs_env.run_cli(
            "run",
            "show",
            row_id,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
        assert show_result.returncode == 0, _cli_output(show_result)
        assert outside_marker not in show_result.stdout
        assert outside_marker not in show_result.stderr
        show_payload = json.loads(show_result.stdout)
        assert show_payload.get("run_id") == row_id
        assert show_payload.get("state") == "failed"
        assert show_payload.get("snapshot_status") == "failed"
        assert show_payload.get("revision_sha") is None
        assert show_payload.get("tree_sha") is None

    assert outside_file.is_file() and not outside_file.is_symlink()
    assert outside_file.read_text(encoding="utf-8") == outside_text
    outside_after = outside_file.lstat()
    assert (outside_after.st_dev, outside_after.st_ino) == (
        outside_before.st_dev,
        outside_before.st_ino,
    )
    assert stat.S_IMODE(outside_after.st_mode) == 0o600
    assert sorted(path.name for path in outside_dir.iterdir()) == [outside_file.name]

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=seeded_head,
        expected_entries=["README.md", "escape-link.txt"],
    )
    assert escape_link.is_symlink()
    assert escape_link.resolve(strict=True) == outside_file

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    assert outside_marker not in raw_audit
    assert len(records) == 1
    record = records[0]
    assert record.get("action") == "create"
    assert record.get("outcome") in {"requested", "denied"}
    assert record.get("repo") == "scratch"
    assert record.get("agent") == "codex"
    assert record.get("prompt") == _prompt_digest(prompt)


def _assert_no_run_state(local_root: Path) -> None:
    state_dir = local_root / "state"
    assert not state_dir.exists()
    assert not (state_dir / "runs.sqlite3").exists()
    assert not list(local_root.rglob("*.sqlite*"))
    assert not (state_dir / "runs").exists()
    assert not list(local_root.rglob("worktree"))
    assert not list(local_root.rglob("snapshots.git"))
    assert not list(local_root.rglob("artifacts"))


def test_create_refuses_group_writable_scratch_ancestor(tmp_path: Path) -> None:
    test_root = tmp_path.resolve()
    test_root.chmod(0o700)
    assert stat.S_IMODE(test_root.lstat().st_mode) == 0o700

    group_parent = test_root / "group-writable-parent"
    group_parent.mkdir(mode=0o770)
    group_parent.chmod(0o770)
    parent_info = group_parent.lstat()
    assert stat.S_ISDIR(parent_info.st_mode)
    assert stat.S_IMODE(parent_info.st_mode) == 0o770

    local_root = group_parent / "local-root"
    local_root.mkdir(mode=0o700)
    local_root.chmod(0o700)
    local_root_info = local_root.lstat()
    assert stat.S_ISDIR(local_root_info.st_mode)
    assert local_root_info.st_uid == os.geteuid()
    assert stat.S_IMODE(local_root_info.st_mode) == 0o700

    scratch_repo = local_root / "repos" / "scratch"
    base_sha = _seed_scratch_repo(scratch_repo, ceiling=local_root)
    config_path = _write_runs_config(
        local_root / "romper.toml",
        {"scratch": scratch_repo},
    )
    env = LocalRunsEnv(
        local_root=local_root,
        config_path=config_path,
        scratch_repo=scratch_repo,
        base_sha=base_sha,
    )

    root_entries_before = sorted(path.name for path in env.local_root.iterdir())
    config_before = env.config_path.read_text(encoding="utf-8")

    prompt = "SYNTHETIC-GROUP-WRITABLE-ANCESTOR-PROBE"
    result = _create_scratch_run(env, prompt)
    assert result.returncode == 1, _cli_output(result)

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload.get("error") == "invalid_local_root", payload
    assert isinstance(payload.get("message"), str) and payload["message"]
    assert payload.get("run_id") is None
    assert prompt not in result.stdout
    assert prompt not in result.stderr

    _assert_no_run_state(env.local_root)
    assert not env.audit_log.exists()
    assert not env.audit_log.is_symlink()
    assert not env.audit_log.parent.exists()
    assert sorted(path.name for path in env.local_root.iterdir()) == root_entries_before
    assert sorted(path.name for path in group_parent.iterdir()) == [local_root.name]
    assert sorted(path.name for path in test_root.iterdir()) == [group_parent.name]
    assert env.config_path.read_text(encoding="utf-8") == config_before
    assert stat.S_IMODE(group_parent.lstat().st_mode) == 0o770
    assert stat.S_IMODE(local_root.lstat().st_mode) == 0o700
    _assert_source_repo_unchanged(
        env,
        expected_head=env.base_sha,
        expected_entries=["README.md"],
    )


def test_create_refuses_linked_scratch_checkout(
    unserved_runs_env: LocalRunsEnv,
    tmp_path: Path,
) -> None:
    # A run daemon serving this root would create the state this test
    # checks is absent, so no daemon runs here.
    runs_env = unserved_runs_env
    linked_checkout = runs_env.local_root / "repos" / "linked-scratch"
    _run_git(
        runs_env.scratch_repo,
        "worktree",
        "add",
        "--quiet",
        "--detach",
        str(linked_checkout),
        "HEAD",
        ceiling=runs_env.local_root,
    )
    assert linked_checkout.is_dir() and not linked_checkout.is_symlink()
    linked_git = linked_checkout / ".git"
    assert linked_git.is_file() and not linked_git.is_symlink()
    linked_git_text = linked_git.read_text(encoding="utf-8")
    assert linked_git_text.startswith("gitdir:")
    gitdir_target = Path(linked_git_text.removeprefix("gitdir:").strip())
    resolved_gitdir = (linked_checkout / gitdir_target).resolve(strict=True)
    assert resolved_gitdir.is_relative_to(runs_env.local_root)

    config_path = _write_runs_config(
        runs_env.config_path,
        {"scratch": linked_checkout},
    )
    linked_env = LocalRunsEnv(
        local_root=runs_env.local_root,
        config_path=config_path,
        scratch_repo=linked_checkout,
        base_sha=runs_env.base_sha,
    )

    tmp_entries_before = sorted(path.name for path in tmp_path.resolve().iterdir())
    root_entries_before = sorted(path.name for path in linked_env.local_root.iterdir())
    config_before = linked_env.config_path.read_text(encoding="utf-8")

    prompt = "SYNTHETIC-LINKED-CHECKOUT-PROBE"
    result = _create_scratch_run(linked_env, prompt)
    assert result.returncode == 1, _cli_output(result)

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload.get("error") == "invalid_repo", payload
    assert isinstance(payload.get("message"), str) and payload["message"]
    assert payload.get("run_id") is None
    assert prompt not in result.stdout
    assert prompt not in result.stderr

    _assert_no_run_state(linked_env.local_root)
    assert (
        sorted(path.name for path in tmp_path.resolve().iterdir()) == tmp_entries_before
    )
    assert {path.name for path in linked_env.local_root.iterdir()} <= {
        *root_entries_before,
        "logs",
    }
    assert linked_env.config_path.read_text(encoding="utf-8") == config_before
    if linked_env.audit_log.exists():
        raw_audit, records = _read_audit_records(linked_env.audit_log)
        assert prompt not in raw_audit
        assert len(records) == 1
        record = records[0]
        assert record.get("action") == "create"
        assert record.get("outcome") in {"requested", "denied"}
        assert record.get("repo") == "scratch"
        assert record.get("agent") == "codex"
        assert record.get("prompt") == _prompt_digest(prompt)
    else:
        assert not linked_env.audit_log.is_symlink()

    assert linked_git.is_file() and not linked_git.is_symlink()
    assert linked_git.read_text(encoding="utf-8") == linked_git_text
    assert (
        _run_git(
            linked_checkout,
            "rev-parse",
            "HEAD",
            ceiling=linked_env.local_root,
        ).stdout.strip()
        == linked_env.base_sha
    )
    assert (
        _run_git(
            linked_checkout,
            "status",
            "--porcelain",
            ceiling=linked_env.local_root,
        ).stdout
        == ""
    )
    assert sorted(
        path.name for path in linked_checkout.iterdir() if path.name != ".git"
    ) == ["README.md"]
    assert (linked_checkout / "README.md").read_text(
        encoding="utf-8"
    ) == INITIAL_README_TEXT
    _assert_source_repo_unchanged(
        runs_env,
        expected_head=runs_env.base_sha,
        expected_entries=["README.md"],
    )


FAULT_DRIVER_SCRIPT = Path(__file__).resolve().with_name("_runs_cli_fault_driver.py")
POST_WORKER_FIFO_NAME = "fixture-post-worker.fifo"


def _fault_launcher(
    fault: str, observer: Path, target: Path | None = None
) -> list[str]:
    """Run the romper entry point under the fault driver, which patches one
    function in the process it launches. Hand it to `run_daemon` to put the
    fault inside the daemon that drives the run."""
    assert FAULT_DRIVER_SCRIPT.is_file() and not FAULT_DRIVER_SCRIPT.is_symlink()
    return [
        sys.executable,
        "-P",
        str(FAULT_DRIVER_SCRIPT),
        "--fault",
        fault,
        "--observer",
        str(observer),
        "--romper-bin",
        str(_romper_executable()),
        *(["--target", str(target)] if target is not None else []),
        "--",
    ]


def _observer_lines(observer: Path) -> list[dict[str, object]]:
    """Every line a test driver has written and synced so far."""
    assert observer.is_file() and not observer.is_symlink(), (
        f"test driver wrote no observer line to {observer}"
    )
    return [json.loads(line) for line in observer.read_text("utf-8").splitlines()]


def _wait_for_observer_line(
    observer: Path, expected: dict[str, object], *, timeout: float = 30.0
) -> list[dict[str, object]]:
    """Wait until the observer holds a line with every expected field."""
    deadline = time.monotonic() + timeout
    while True:
        lines = _observer_lines(observer) if observer.exists() else []
        if any(expected.items() <= line.items() for line in lines):
            return lines
        assert time.monotonic() < deadline, (expected, lines)
        time.sleep(0.05)


def _read_turns_for_run(db_path: Path, run_id: str) -> list[dict[str, object]]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(
            "SELECT * FROM turns WHERE run_id = ? ORDER BY seq ASC",
            (run_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _read_events_for_run(db_path: Path, run_id: str) -> list[dict[str, object]]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(
            "SELECT * FROM events WHERE run_id = ? ORDER BY seq ASC",
            (run_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _ref_exists(
    runs_env: LocalRunsEnv,
    snapshots_git: Path,
    ref_name: str,
) -> bool:
    check = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.excludesFile=/dev/null",
            "--git-dir",
            str(snapshots_git),
            "show-ref",
            "--verify",
            "--quiet",
            ref_name,
        ],
        cwd=runs_env.local_root,
        env=_git_env(runs_env.local_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
    )
    if check.returncode == 0:
        return True
    if check.returncode == 1:
        return False
    raise AssertionError(
        f"git show-ref failed unexpectedly for {ref_name} in {snapshots_git}: "
        f"rc={check.returncode} stderr={check.stderr!r}"
    )


def _find_fifos(root: Path) -> list[Path]:
    found: list[Path] = []
    for current_dir, dir_names, file_names in os.walk(root, followlinks=False):
        current_path = Path(current_dir)
        for name in sorted((*dir_names, *file_names)):
            candidate = current_path / name
            if stat.S_ISFIFO(candidate.lstat().st_mode):
                found.append(candidate)
    return sorted(found)


def _assert_failed_run_readbacks(
    runs_env: LocalRunsEnv,
    *,
    run_id: str,
    expected_worktree: Path,
    expected_reason: str,
) -> list[datetime]:
    show_result = runs_env.run_cli(
        "run",
        "show",
        run_id,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert show_result.returncode == 0, _cli_output(show_result)
    show_payload = json.loads(show_result.stdout)
    assert isinstance(show_payload, dict)
    assert show_payload.get("run_id") == run_id
    assert show_payload.get("state") == "failed"
    assert show_payload.get("resumable") is False
    assert show_payload.get("snapshot_status") == "failed"
    assert show_payload.get("base_sha") == runs_env.base_sha
    assert show_payload.get("revision_sha") is None
    assert show_payload.get("tree_sha") is None
    assert show_payload.get("worktree") == str(expected_worktree)
    started_time = _parse_utc(show_payload.get("started_at"))
    finished_time = _parse_utc(show_payload.get("finished_at"))
    assert started_time <= finished_time

    events = show_payload.get("events")
    assert isinstance(events, list) and len(events) >= 7
    assert all(isinstance(event, dict) for event in events)
    assert [event.get("seq") for event in events] == list(range(1, len(events) + 1))
    event_types = [event.get("type") for event in events]
    assert set(event_types) <= CANONICAL_EVENT_TYPES
    assert event_types[:3] == ["run.queued", "run.started", "message.user"]
    assert event_types[-1] == "run.finished"
    middle_events = events[3:-1]
    file_changes = [
        event.get("payload")
        for event in middle_events
        if event.get("type") == "file.changed"
    ]
    assert {"path": "README.md", "status": "modified"} in file_changes
    assert {"path": "fixture-output.txt", "status": "added"} in file_changes
    assistant_events = [
        event for event in middle_events if event.get("type") == "message.assistant"
    ]
    assert assistant_events
    assert isinstance(assistant_events[0].get("payload"), dict)
    assert isinstance(assistant_events[0]["payload"].get("text"), str)
    assert assistant_events[0]["payload"]["text"]

    terminal_payload = events[-1].get("payload")
    assert isinstance(terminal_payload, dict)
    assert terminal_payload.get("status") == "failed"
    assert terminal_payload.get("reason") == expected_reason
    assert terminal_payload.get("snapshot_status") == "failed"
    assert "revision_sha" not in terminal_payload
    assert "tree_sha" not in terminal_payload

    event_times = [_parse_utc(event.get("created_at")) for event in events]
    assert event_times == sorted(event_times)

    db_path = runs_env.state_dir / "runs.sqlite3"
    assert db_path.is_file() and not db_path.is_symlink()
    run_rows = _read_runs_table(db_path)
    assert len(run_rows) == 1
    run_row = run_rows[0]
    assert _row_run_id(run_row) == run_id
    assert run_row["state"] == "failed"
    assert run_row["resumable"] == 0
    assert run_row["snapshot_status"] == "failed"
    assert run_row["base_sha"] == runs_env.base_sha
    assert run_row["revision_sha"] is None
    assert run_row["tree_sha"] is None
    assert run_row["worktree"] == str(expected_worktree)
    assert _parse_utc(run_row["started_at"]) == started_time
    assert _parse_utc(run_row["finished_at"]) == finished_time

    turn_rows = _read_turns_for_run(db_path, run_id)
    assert len(turn_rows) == 1
    assert turn_rows[0]["state"] == "failed"
    assert _parse_utc(turn_rows[0]["started_at"]) == started_time
    assert _parse_utc(turn_rows[0]["finished_at"]) == finished_time

    event_rows = _read_events_for_run(db_path, run_id)
    assert len(event_rows) == len(events)
    assert [row["seq"] for row in event_rows] == list(range(1, len(events) + 1))
    assert [row["type"] for row in event_rows] == event_types
    db_terminal_payload = json.loads(str(event_rows[-1]["payload_json"]))
    assert db_terminal_payload == terminal_payload

    return event_times


def test_failed_settlement_does_not_publish_snapshot(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    runs_env = unserved_runs_env
    observer_path = tmp_path.resolve() / "settlement-fault-observer.jsonl"
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("settle_store_error", observer_path),
    )
    assert daemon.notify == "READY=1", daemon.output()
    prompt = "SYNTHETIC-SETTLEMENT-FAILURE-PROOF"
    result = runs_env.run_cli(*_create_args(runs_env, prompt, "--wait"))
    assert result.returncode == 1, _cli_output(result)

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload.get("error") == "store_unavailable", payload
    assert isinstance(payload.get("message"), str) and payload["message"]
    run_id = payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), payload
    assert prompt not in result.stdout
    assert prompt not in result.stderr

    [observer] = _observer_lines(observer_path)
    assert observer.get("fault") == "settle_store_error"
    assert observer.get("run_id") == run_id
    captured_revision_sha = observer.get("revision_sha")
    captured_tree_sha = observer.get("tree_sha")
    assert isinstance(captured_revision_sha, str) and SHA40_RE.fullmatch(
        captured_revision_sha
    ), observer
    assert isinstance(captured_tree_sha, str) and SHA40_RE.fullmatch(
        captured_tree_sha
    ), observer
    assert captured_revision_sha != runs_env.base_sha

    run_dir = runs_env.state_dir / "runs" / run_id
    assert run_dir.is_dir() and not run_dir.is_symlink()
    expected_worktree = run_dir / "worktree"
    assert expected_worktree.is_dir() and not expected_worktree.is_symlink()
    worktree_readme = expected_worktree / "README.md"
    worktree_output = expected_worktree / "fixture-output.txt"
    assert worktree_readme.is_file() and not worktree_readme.is_symlink()
    assert worktree_output.is_file() and not worktree_output.is_symlink()
    readme_after = worktree_readme.read_bytes()
    output_bytes = worktree_output.read_bytes()
    assert readme_after.startswith(INITIAL_README_TEXT.encode("utf-8"))
    assert readme_after != INITIAL_README_TEXT.encode("utf-8")
    assert output_bytes.strip()
    worktree_entries = sorted(
        path.name for path in expected_worktree.iterdir() if path.name != ".git"
    )
    assert worktree_entries == ["README.md", "fixture-output.txt"]

    snapshots_git = run_dir / "snapshots.git"
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert not snapshots_git.is_relative_to(expected_worktree)
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/base^{commit}",
        ).strip()
        == runs_env.base_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "cat-file",
            "-t",
            captured_revision_sha,
        ).strip()
        == "commit"
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{captured_revision_sha}^",
        ).strip()
        == runs_env.base_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{captured_revision_sha}^{{tree}}",
        ).strip()
        == captured_tree_sha
    )
    assert _git_store(
        runs_env,
        snapshots_git,
        "ls-tree",
        "--name-only",
        "-r",
        captured_tree_sha,
    ).splitlines() == ["README.md", "fixture-output.txt"]
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{captured_revision_sha}:README.md",
            ceiling=runs_env.local_root,
        )
        == readme_after
    )
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{captured_revision_sha}:fixture-output.txt",
            ceiling=runs_env.local_root,
        )
        == output_bytes
    )

    event_times = _assert_failed_run_readbacks(
        runs_env,
        run_id=run_id,
        expected_worktree=expected_worktree,
        expected_reason="store_unavailable",
    )

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=runs_env.base_sha,
        expected_entries=["README.md"],
    )

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    assert len(records) == 1
    record = records[0]
    assert record.get("action") == "create"
    assert record.get("outcome") == "requested"
    assert record.get("repo") == "scratch"
    assert record.get("agent") == "codex"
    assert record.get("prompt") == _prompt_digest(prompt)
    audit_time = _parse_utc(record.get("time"))
    assert audit_time <= event_times[0]

    published_refs = [
        ref
        for ref in ("refs/romper/latest", "refs/romper/snapshots/1")
        if _ref_exists(runs_env, snapshots_git, ref)
    ]
    assert published_refs == [], (
        f"failed settlement must not publish snapshot refs in {snapshots_git}: "
        f"{published_refs}"
    )


def test_capture_refuses_fixture_fifo_after_worker(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    runs_env = unserved_runs_env
    observer_path = tmp_path.resolve() / "capture-fifo-observer.jsonl"
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("capture_create_fifo", observer_path),
    )
    assert daemon.notify == "READY=1", daemon.output()
    prompt = "SYNTHETIC-POST-WORKER-FIFO-PROOF"
    result = runs_env.run_cli(*_create_args(runs_env, prompt, "--wait"))
    assert result.returncode == 1, _cli_output(result)

    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload.get("error") == "snapshot_unsafe", payload
    assert isinstance(payload.get("message"), str) and payload["message"]
    run_id = payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), payload
    assert prompt not in result.stdout
    assert prompt not in result.stderr

    run_dir = runs_env.state_dir / "runs" / run_id
    assert run_dir.is_dir() and not run_dir.is_symlink()
    expected_worktree = run_dir / "worktree"
    assert expected_worktree.is_dir() and not expected_worktree.is_symlink()
    expected_fifo = expected_worktree / POST_WORKER_FIFO_NAME

    [observer] = _observer_lines(observer_path)
    assert observer.get("fault") == "capture_create_fifo"
    assert observer.get("run_dir") == str(run_dir)
    assert observer.get("worktree") == str(expected_worktree)
    assert observer.get("fifo_path") == str(expected_fifo)
    assert observer.get("fifo_is_fifo") is True
    assert observer.get("readme_exists_before_capture") is True
    assert observer.get("fixture_output_exists_before_capture") is True

    fifo_info = expected_fifo.lstat()
    assert stat.S_ISFIFO(fifo_info.st_mode)
    assert expected_fifo.parent == expected_worktree
    assert expected_fifo.is_relative_to(expected_worktree)
    assert _find_fifos(tmp_path.resolve()) == [expected_fifo]
    assert _find_fifos(runs_env.local_root) == [expected_fifo]

    worktree_readme = expected_worktree / "README.md"
    worktree_output = expected_worktree / "fixture-output.txt"
    assert worktree_readme.is_file() and not worktree_readme.is_symlink()
    assert worktree_output.is_file() and not worktree_output.is_symlink()
    readme_after = worktree_readme.read_bytes()
    output_bytes = worktree_output.read_bytes()
    assert readme_after.startswith(INITIAL_README_TEXT.encode("utf-8"))
    assert readme_after != INITIAL_README_TEXT.encode("utf-8")
    assert output_bytes.strip()
    worktree_entries = sorted(
        path.name for path in expected_worktree.iterdir() if path.name != ".git"
    )
    assert worktree_entries == [
        "README.md",
        "fixture-output.txt",
        POST_WORKER_FIFO_NAME,
    ]

    event_times = _assert_failed_run_readbacks(
        runs_env,
        run_id=run_id,
        expected_worktree=expected_worktree,
        expected_reason="snapshot_unsafe",
    )

    snapshots_git = run_dir / "snapshots.git"
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert not snapshots_git.is_relative_to(expected_worktree)
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/base^{commit}",
        ).strip()
        == runs_env.base_sha
    )
    published_refs = [
        ref
        for ref in ("refs/romper/latest", "refs/romper/snapshots/1")
        if _ref_exists(runs_env, snapshots_git, ref)
    ]
    assert published_refs == [], (
        f"unsafe FIFO capture must not publish snapshot refs in {snapshots_git}: "
        f"{published_refs}"
    )

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=runs_env.base_sha,
        expected_entries=["README.md"],
    )

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    assert len(records) == 1
    record = records[0]
    assert record.get("action") == "create"
    assert record.get("outcome") == "requested"
    assert record.get("repo") == "scratch"
    assert record.get("agent") == "codex"
    assert record.get("prompt") == _prompt_digest(prompt)
    audit_time = _parse_utc(record.get("time"))
    assert audit_time <= event_times[0]


SHOW_OBSERVER_SCRIPT = Path(__file__).resolve().with_name("_runs_cli_show_observer.py")
COHERENT_SHOW_READ_TRACE = {
    "events_queried": True,
    "events_queried_in_transaction": True,
    "explicit_begin_before_reads": True,
    "file_uri": True,
    "mode_ro": True,
    "no_immutable_param": True,
    "query_only_enabled": True,
    "runs_and_events_same_transaction": True,
    "runs_queried": True,
    "runs_queried_in_transaction": True,
    "single_connection": True,
    "used_uri": True,
}


def _read_pipe_line(fd: int, *, timeout: float, max_bytes: int = 256) -> str:
    deadline = time.monotonic() + timeout
    buf = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while b"\n" not in buf and len(buf) < max_bytes:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "timed out waiting for pre-settlement ready pipe"
            assert selector.select(timeout=remaining), (
                "timed out waiting for pre-settlement ready pipe"
            )
            chunk = os.read(fd, max_bytes - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
    finally:
        selector.unregister(fd)
        selector.close()
    return buf.decode("utf-8")


def _write_pipe_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        assert count > 0, "short write on pre-settlement release pipe"
        written += count


def _show_run_observed(
    runs_env: LocalRunsEnv,
    *,
    run_id: str,
    observer_path: Path,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> tuple[subprocess.CompletedProcess[str], dict[str, bool]]:
    assert SHOW_OBSERVER_SCRIPT.is_file() and not SHOW_OBSERVER_SCRIPT.is_symlink()
    result = subprocess.run(
        [
            sys.executable,
            "-P",
            str(SHOW_OBSERVER_SCRIPT),
            "--mode",
            "observe-show",
            "--observer",
            str(observer_path),
            "--romper-bin",
            str(_romper_executable()),
            "--",
            "run",
            "show",
            run_id,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=timeout,
    )
    [raw_trace] = _observer_lines(observer_path)
    assert all(
        isinstance(key, str) and isinstance(value, bool)
        for key, value in raw_trace.items()
    ), raw_trace
    return result, raw_trace


def _settle_pause_launcher(observer: Path, release: Path) -> list[str]:
    """Run the romper entry point under the show observer, which holds the
    first settle of a run until the release file exists. Hand it to
    `run_daemon`, whose run thread then pauses with the worker finished."""
    assert SHOW_OBSERVER_SCRIPT.is_file() and not SHOW_OBSERVER_SCRIPT.is_symlink()
    return [
        sys.executable,
        "-P",
        str(SHOW_OBSERVER_SCRIPT),
        "--mode",
        "pause-before-settlement",
        "--observer",
        str(observer),
        "--release",
        str(release),
        "--timeout",
        str(CLI_TIMEOUT_SECONDS),
        "--romper-bin",
        str(_romper_executable()),
        "--",
    ]


def test_show_uses_coherent_read_snapshot(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    runs_env = unserved_runs_env
    prompt = "SYNTHETIC-COHERENT-SHOW-PROOF"
    running_observer_path = tmp_path.resolve() / "show-running-trace.json"
    completed_observer_path = tmp_path.resolve() / "show-completed-trace.json"
    settle_observer_path = tmp_path.resolve() / "settle-pause.jsonl"
    release_path = tmp_path.resolve() / "release-settle"

    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_settle_pause_launcher(settle_observer_path, release_path),
    )
    assert daemon.notify == "READY=1", daemon.output()
    try:
        create_result, create_payload = _cli_payload(
            runs_env, _create_args(runs_env, prompt)
        )
        assert create_result.returncode == 0, _cli_output(create_result)
        assert prompt not in create_result.stdout
        assert prompt not in create_result.stderr
        run_id = create_payload.get("run_id")
        assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), create_payload
        assert create_payload.get("state") == "queued", create_payload

        run_dir = runs_env.state_dir / "runs" / run_id
        expected_worktree = run_dir / "worktree"

        # The daemon's run thread holds the settle, so the worker has finished
        # and the run is still running: show must read one coherent snapshot.
        assert _wait_for_observer_line(
            settle_observer_path,
            {"call": "settle_background_run", "run_id": run_id},
        ) == [{"call": "settle_background_run", "run_id": run_id}]

        running_show, running_trace = _show_run_observed(
            runs_env,
            run_id=run_id,
            observer_path=running_observer_path,
        )
    finally:
        release_path.touch()

    settled = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
    assert settled.get("state") == "completed", settled
    revision_sha = settled.get("revision_sha")
    tree_sha = settled.get("tree_sha")
    assert isinstance(revision_sha, str) and SHA40_RE.fullmatch(revision_sha)
    assert isinstance(tree_sha, str) and SHA40_RE.fullmatch(tree_sha)
    assert revision_sha != runs_env.base_sha

    completed_show, completed_trace = _show_run_observed(
        runs_env,
        run_id=run_id,
        observer_path=completed_observer_path,
    )

    assert running_show.returncode == 0, _cli_output(running_show)
    assert prompt not in running_show.stdout
    assert prompt not in running_show.stderr
    running_payload = json.loads(running_show.stdout)
    assert isinstance(running_payload, dict)
    assert running_payload.get("run_id") == run_id
    assert running_payload.get("repo") == "scratch"
    assert running_payload.get("agent") == "codex"
    assert running_payload.get("state") == "running"
    assert running_payload.get("snapshot_status") == "pending"
    assert running_payload.get("resumable") is False
    assert running_payload.get("base_sha") == runs_env.base_sha
    assert running_payload.get("revision_sha") is None
    assert running_payload.get("tree_sha") is None
    assert running_payload.get("worktree") == str(expected_worktree)
    running_created = _parse_utc(running_payload.get("created_at"))
    running_started = _parse_utc(running_payload.get("started_at"))
    assert running_created <= running_started
    assert running_payload.get("finished_at") is None

    running_events = running_payload.get("events")
    assert isinstance(running_events, list) and len(running_events) == 6
    assert all(isinstance(event, dict) for event in running_events)
    assert [event.get("seq") for event in running_events] == [1, 2, 3, 4, 5, 6]
    running_event_types = [event.get("type") for event in running_events]
    assert set(running_event_types) <= CANONICAL_EVENT_TYPES
    assert running_event_types == [
        "run.queued",
        "run.started",
        "message.user",
        "file.changed",
        "file.changed",
        "message.assistant",
    ]
    assert "run.finished" not in running_event_types
    assert running_events[2].get("payload") == {
        "delivery": "initial",
        "prompt": _prompt_digest(prompt),
    }
    assert [event.get("payload") for event in running_events[3:5]] == [
        {"path": "README.md", "status": "modified"},
        {"path": "fixture-output.txt", "status": "added"},
    ]
    assistant_payload = running_events[5].get("payload")
    assert isinstance(assistant_payload, dict)
    assert isinstance(assistant_payload.get("text"), str) and assistant_payload["text"]
    running_event_times = [
        _parse_utc(event.get("created_at")) for event in running_events
    ]
    assert running_event_times == sorted(running_event_times)

    assert completed_show.returncode == 0, _cli_output(completed_show)
    assert prompt not in completed_show.stdout
    assert prompt not in completed_show.stderr
    completed_payload = json.loads(completed_show.stdout)
    assert isinstance(completed_payload, dict)
    assert completed_payload.get("run_id") == run_id
    assert completed_payload.get("repo") == "scratch"
    assert completed_payload.get("agent") == "codex"
    assert completed_payload.get("state") == "completed"
    assert completed_payload.get("snapshot_status") == "verified"
    assert completed_payload.get("resumable") is True
    assert completed_payload.get("base_sha") == runs_env.base_sha
    assert completed_payload.get("revision_sha") == revision_sha
    assert completed_payload.get("tree_sha") == tree_sha
    assert completed_payload.get("worktree") == str(expected_worktree)
    assert completed_payload.get("created_at") == running_payload.get("created_at")
    assert completed_payload.get("started_at") == running_payload.get("started_at")
    finished_time = _parse_utc(completed_payload.get("finished_at"))
    assert running_started <= finished_time
    assert completed_payload == settled

    completed_events = completed_payload.get("events")
    assert isinstance(completed_events, list) and len(completed_events) == 7
    assert all(isinstance(event, dict) for event in completed_events)
    assert [event.get("seq") for event in completed_events] == [1, 2, 3, 4, 5, 6, 7]
    assert completed_events[:6] == running_events
    assert completed_events[-1].get("type") == "run.finished"
    assert completed_events[-1].get("payload") == {
        "status": "completed",
        "snapshot_status": "verified",
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
    }
    completed_event_times = [
        _parse_utc(event.get("created_at")) for event in completed_events
    ]
    assert completed_event_times == sorted(completed_event_times)
    assert completed_event_times[-1] == finished_time

    db_path = runs_env.state_dir / "runs.sqlite3"
    assert db_path.is_file() and not db_path.is_symlink()
    run_rows = _read_runs_table(db_path)
    assert len(run_rows) == 1
    run_row = run_rows[0]
    assert _row_run_id(run_row) == run_id
    assert run_row["repo"] == "scratch"
    assert run_row["agent"] == "codex"
    assert run_row["state"] == "completed"
    assert run_row["snapshot_status"] == "verified"
    assert run_row["resumable"] == 1
    assert run_row["worktree_ready"] == 1
    assert run_row["worktree"] == str(expected_worktree)
    assert run_row["base_sha"] == runs_env.base_sha
    assert run_row["revision_sha"] == revision_sha
    assert run_row["tree_sha"] == tree_sha
    assert _parse_utc(run_row["created_at"]) == running_created
    assert _parse_utc(run_row["started_at"]) == running_started
    assert _parse_utc(run_row["finished_at"]) == finished_time

    turn_rows = _read_turns_for_run(db_path, run_id)
    assert len(turn_rows) == 1
    assert turn_rows[0]["seq"] == 1
    assert turn_rows[0]["state"] == "completed"
    assert _parse_utc(turn_rows[0]["started_at"]) == running_started
    assert _parse_utc(turn_rows[0]["finished_at"]) == finished_time

    event_rows = _read_events_for_run(db_path, run_id)
    assert [
        {
            "seq": int(row["seq"]),
            "turn_id": row["turn_id"],
            "type": row["type"],
            "created_at": row["created_at"],
            "payload": json.loads(str(row["payload_json"])),
        }
        for row in event_rows
    ] == completed_events

    assert expected_worktree.is_dir() and not expected_worktree.is_symlink()
    worktree_readme = expected_worktree / "README.md"
    worktree_output = expected_worktree / "fixture-output.txt"
    assert worktree_readme.is_file() and not worktree_readme.is_symlink()
    assert worktree_output.is_file() and not worktree_output.is_symlink()
    readme_after = worktree_readme.read_bytes()
    output_bytes = worktree_output.read_bytes()
    assert readme_after.startswith(INITIAL_README_TEXT.encode("utf-8"))
    assert readme_after != INITIAL_README_TEXT.encode("utf-8")
    assert output_bytes.strip()
    assert sorted(
        path.name for path in expected_worktree.iterdir() if path.name != ".git"
    ) == ["README.md", "fixture-output.txt"]

    snapshots_git = run_dir / "snapshots.git"
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert not snapshots_git.is_relative_to(expected_worktree)
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/base^{commit}",
        ).strip()
        == runs_env.base_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/latest^{commit}",
        ).strip()
        == revision_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^{{tree}}",
        ).strip()
        == tree_sha
    )
    assert _git_store(
        runs_env,
        snapshots_git,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "--name-status",
        "-r",
        runs_env.base_sha,
        revision_sha,
    ).splitlines() == ["M\tREADME.md", "A\tfixture-output.txt"]
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:README.md",
            ceiling=runs_env.local_root,
        )
        == readme_after
    )
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:fixture-output.txt",
            ceiling=runs_env.local_root,
        )
        == output_bytes
    )

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=runs_env.base_sha,
        expected_entries=["README.md"],
    )

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    assert len(records) == 1
    record = records[0]
    assert record.get("action") == "create"
    assert record.get("outcome") == "requested"
    assert record.get("repo") == "scratch"
    assert record.get("agent") == "codex"
    assert record.get("prompt") == _prompt_digest(prompt)
    audit_time = _parse_utc(record.get("time"))
    assert audit_time <= completed_event_times[0]

    assert {
        "running_show": running_trace,
        "completed_show": completed_trace,
    } == {
        "running_show": COHERENT_SHOW_READ_TRACE,
        "completed_show": COHERENT_SHOW_READ_TRACE,
    }


FIXTURE_OBSERVER_SCRIPT = (
    Path(__file__).resolve().with_name("_runs_cli_fixture_observer.py")
)


def _fixture_observer_launcher(observer: Path) -> list[str]:
    """Run the romper entry point under the codex fixture observer, which
    records one line per worker launch. Hand it to `run_daemon`, which drives
    every worker of that root."""
    assert (
        FIXTURE_OBSERVER_SCRIPT.is_file() and not FIXTURE_OBSERVER_SCRIPT.is_symlink()
    )
    return [
        sys.executable,
        "-P",
        str(FIXTURE_OBSERVER_SCRIPT),
        "--observer",
        str(observer),
        "--romper-bin",
        str(_romper_executable()),
        "--",
    ]


def _create_scratch_run_idempotent(
    runs_env: LocalRunsEnv,
    *,
    prompt: str,
    idempotency_key: str,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return runs_env.run_cli(
        *_create_args(runs_env, prompt, "--idempotency-key", idempotency_key, "--wait"),
        timeout=timeout,
    )


def _assert_one_fixture_launch(observer_path: Path, *, run_dir: Path) -> None:
    """The observer holds exactly one worker launch, for this run's worktree
    and home. A replay or a refusal adds no line."""
    [launch] = _observer_lines(observer_path)
    assert launch.get("call") == "fixture.start", launch
    assert (launch.get("worktree"), launch.get("home")) == (
        str(run_dir / "worktree"),
        str(run_dir / "home"),
    ), launch
    argv = launch.get("argv")
    assert isinstance(argv, list) and argv[:3] == [sys.executable, "-I", "-B"], launch
    assert str(argv[3]).endswith("/_codex_fixture.py"), launch


def _read_table_count(db_path: Path, table: str) -> int:
    assert table in {"turns", "events"}
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def _capture_replay_state(
    runs_env: LocalRunsEnv,
    *,
    db_path: Path,
    run_id: str,
    expected_worktree: Path,
    snapshots_git: Path,
    revision_sha: str,
) -> dict[str, object]:
    worktree_stat = expected_worktree.lstat()
    return {
        "runs": _read_runs_table(db_path),
        "turns": _read_turns_for_run(db_path, run_id),
        "turns_count": _read_table_count(db_path, "turns"),
        "events": _read_events_for_run(db_path, run_id),
        "events_count": _read_table_count(db_path, "events"),
        "snapshot_refs": _git_store(
            runs_env,
            snapshots_git,
            "for-each-ref",
            "--format=%(refname) %(objectname)",
        ).splitlines(),
        "latest_sha": _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/latest^{commit}",
        ).strip(),
        "tree_sha": _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^{{tree}}",
        ).strip(),
        "run_dirs": sorted(
            path.name for path in (runs_env.state_dir / "runs").iterdir()
        ),
        "worktrees": sorted(runs_env.local_root.rglob("worktree")),
        "snapshots_stores": sorted(runs_env.local_root.rglob("snapshots.git")),
        "worktree_id": (worktree_stat.st_dev, worktree_stat.st_ino),
        "worktree_entries": sorted(
            path.name for path in expected_worktree.iterdir() if path.name != ".git"
        ),
        "readme_bytes": (expected_worktree / "README.md").read_bytes(),
        "output_bytes": (expected_worktree / "fixture-output.txt").read_bytes(),
    }


def test_create_idempotency_replay_and_conflict(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    runs_env = unserved_runs_env
    idempotency_key = "key-1"
    first_prompt = "idempotent-a"
    conflict_prompt = "different-b"
    first_digest = _prompt_digest(first_prompt)
    conflict_digest = _prompt_digest(conflict_prompt)
    observer_path = tmp_path.resolve() / "idempotent-launches.jsonl"
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fixture_observer_launcher(observer_path),
    )
    assert daemon.notify == "READY=1", daemon.output()

    first_result = _create_scratch_run_idempotent(
        runs_env,
        prompt=first_prompt,
        idempotency_key=idempotency_key,
    )
    assert first_result.returncode == 0, _cli_output(first_result)
    assert first_prompt not in first_result.stdout
    assert first_prompt not in first_result.stderr

    first_payload = json.loads(first_result.stdout)
    assert isinstance(first_payload, dict)
    run_id = first_payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), first_payload
    revision_sha = first_payload.get("revision_sha")
    tree_sha = first_payload.get("tree_sha")
    assert isinstance(revision_sha, str) and SHA40_RE.fullmatch(revision_sha)
    assert isinstance(tree_sha, str) and SHA40_RE.fullmatch(tree_sha)
    assert revision_sha != runs_env.base_sha
    created_at = _parse_utc(first_payload.get("created_at"))
    started_at = _parse_utc(first_payload.get("started_at"))
    finished_at = _parse_utc(first_payload.get("finished_at"))
    assert created_at <= started_at <= finished_at

    run_dir = runs_env.state_dir / "runs" / run_id
    expected_worktree = run_dir / "worktree"
    snapshots_git = run_dir / "snapshots.git"
    expected_run_fields = {
        "run_id": run_id,
        "repo": "scratch",
        "agent": "codex",
        "state": "completed",
        "snapshot_status": "verified",
        "resumable": True,
        "base_sha": runs_env.base_sha,
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
        "worktree": str(expected_worktree),
        "created_at": first_payload.get("created_at"),
        "started_at": first_payload.get("started_at"),
        "finished_at": first_payload.get("finished_at"),
    }
    assert {
        key: first_payload.get(key) for key in expected_run_fields
    } == expected_run_fields
    assert expected_worktree.is_dir() and not expected_worktree.is_symlink()
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert not snapshots_git.is_relative_to(expected_worktree)

    _assert_one_fixture_launch(observer_path, run_dir=run_dir)

    db_path = runs_env.state_dir / "runs.sqlite3"
    assert db_path.is_file() and not db_path.is_symlink()
    state_before = _capture_replay_state(
        runs_env,
        db_path=db_path,
        run_id=run_id,
        expected_worktree=expected_worktree,
        snapshots_git=snapshots_git,
        revision_sha=revision_sha,
    )

    run_rows = state_before["runs"]
    assert isinstance(run_rows, list) and len(run_rows) == 1
    run_row = run_rows[0]
    assert {
        "run_id": _row_run_id(run_row),
        "repo": run_row["repo"],
        "agent": run_row["agent"],
        "state": run_row["state"],
        "snapshot_status": run_row["snapshot_status"],
        "resumable": run_row["resumable"],
        "worktree_ready": run_row["worktree_ready"],
        "worktree": run_row["worktree"],
        "base_sha": run_row["base_sha"],
        "revision_sha": run_row["revision_sha"],
        "tree_sha": run_row["tree_sha"],
    } == {
        "run_id": run_id,
        "repo": "scratch",
        "agent": "codex",
        "state": "completed",
        "snapshot_status": "verified",
        "resumable": 1,
        "worktree_ready": 1,
        "worktree": str(expected_worktree),
        "base_sha": runs_env.base_sha,
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
    }
    assert _parse_utc(run_row["created_at"]) == created_at
    assert _parse_utc(run_row["started_at"]) == started_at
    assert _parse_utc(run_row["finished_at"]) == finished_at

    turn_rows = state_before["turns"]
    assert isinstance(turn_rows, list) and len(turn_rows) == 1
    assert state_before["turns_count"] == 1
    assert turn_rows[0]["seq"] == 1
    assert turn_rows[0]["state"] == "completed"
    assert _parse_utc(turn_rows[0]["started_at"]) == started_at
    assert _parse_utc(turn_rows[0]["finished_at"]) == finished_at

    event_rows = state_before["events"]
    assert isinstance(event_rows, list) and len(event_rows) >= 6
    assert state_before["events_count"] == len(event_rows)
    assert [int(row["seq"]) for row in event_rows] == list(
        range(1, len(event_rows) + 1)
    )
    event_types = [row["type"] for row in event_rows]
    assert set(event_types) <= CANONICAL_EVENT_TYPES
    assert event_types[:3] == ["run.queued", "run.started", "message.user"]
    assert event_types[-1] == "run.finished"
    assert "file.changed" in event_types[3:-1]
    assert "message.assistant" in event_types[3:-1]
    assert json.loads(str(event_rows[2]["payload_json"])) == {
        "delivery": "initial",
        "prompt": first_digest,
    }
    assert json.loads(str(event_rows[-1]["payload_json"])) == {
        "status": "completed",
        "snapshot_status": "verified",
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
    }
    event_times = [_parse_utc(row["created_at"]) for row in event_rows]
    assert event_times == sorted(event_times)

    assert state_before["snapshot_refs"] == [
        f"refs/romper/base {runs_env.base_sha}",
        f"refs/romper/latest {revision_sha}",
        f"refs/romper/snapshots/1 {revision_sha}",
    ]
    assert state_before["latest_sha"] == revision_sha
    assert state_before["tree_sha"] == tree_sha
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^",
        ).strip()
        == runs_env.base_sha
    )
    assert _git_store(
        runs_env,
        snapshots_git,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "--name-status",
        "-r",
        runs_env.base_sha,
        revision_sha,
    ).splitlines() == ["M\tREADME.md", "A\tfixture-output.txt"]
    assert state_before["run_dirs"] == [run_id]
    assert state_before["worktrees"] == [expected_worktree]
    assert state_before["snapshots_stores"] == [snapshots_git]
    assert state_before["worktree_entries"] == ["README.md", "fixture-output.txt"]
    readme_bytes = state_before["readme_bytes"]
    output_bytes = state_before["output_bytes"]
    assert isinstance(readme_bytes, bytes)
    assert isinstance(output_bytes, bytes)
    assert readme_bytes != INITIAL_README_TEXT.encode("utf-8") and readme_bytes.strip()
    assert output_bytes.strip()
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:README.md",
            ceiling=runs_env.local_root,
        )
        == readme_bytes
    )
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:fixture-output.txt",
            ceiling=runs_env.local_root,
        )
        == output_bytes
    )

    replay_result = _create_scratch_run_idempotent(
        runs_env,
        prompt=first_prompt,
        idempotency_key=idempotency_key,
    )
    assert replay_result.returncode == 0, _cli_output(replay_result)
    assert first_prompt not in replay_result.stdout
    assert first_prompt not in replay_result.stderr

    replay_payload = json.loads(replay_result.stdout)
    assert isinstance(replay_payload, dict)
    assert {
        key: replay_payload.get(key) for key in expected_run_fields
    } == expected_run_fields

    _assert_one_fixture_launch(observer_path, run_dir=run_dir)
    assert (
        _capture_replay_state(
            runs_env,
            db_path=db_path,
            run_id=run_id,
            expected_worktree=expected_worktree,
            snapshots_git=snapshots_git,
            revision_sha=revision_sha,
        )
        == state_before
    )
    assert [
        {key: run.get(key) for key in expected_run_fields}
        for run in _list_json(runs_env)["runs"]
    ] == [expected_run_fields]

    conflict_result = _create_scratch_run_idempotent(
        runs_env,
        prompt=conflict_prompt,
        idempotency_key=idempotency_key,
    )
    assert conflict_result.returncode == 1, _cli_output(conflict_result)
    assert first_prompt not in conflict_result.stdout
    assert first_prompt not in conflict_result.stderr
    assert conflict_prompt not in conflict_result.stdout
    assert conflict_prompt not in conflict_result.stderr

    conflict_payload = json.loads(conflict_result.stdout)
    assert isinstance(conflict_payload, dict)
    assert conflict_payload.get("error") == "idempotency_conflict", conflict_payload
    assert (
        isinstance(conflict_payload.get("message"), str) and conflict_payload["message"]
    )
    assert conflict_payload.get("run_id") in (None, run_id), conflict_payload

    _assert_one_fixture_launch(observer_path, run_dir=run_dir)

    assert (
        _capture_replay_state(
            runs_env,
            db_path=db_path,
            run_id=run_id,
            expected_worktree=expected_worktree,
            snapshots_git=snapshots_git,
            revision_sha=revision_sha,
        )
        == state_before
    )
    assert [
        {key: run.get(key) for key in expected_run_fields}
        for run in _list_json(runs_env)["runs"]
    ] == [expected_run_fields]

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=runs_env.base_sha,
        expected_entries=["README.md"],
    )

    raw_audit, audit_records = _read_audit_records(runs_env.audit_log)
    assert first_prompt not in raw_audit
    assert conflict_prompt not in raw_audit
    assert len(audit_records) >= 3
    for record in audit_records:
        assert record.get("action") == "create"
        assert record.get("repo") == "scratch"
        assert record.get("agent") == "codex"
        assert record.get("prompt") in (first_digest, conflict_digest)
    assert sum(record.get("prompt") == first_digest for record in audit_records) >= 2
    assert sum(record.get("prompt") == conflict_digest for record in audit_records) >= 1
    assert _parse_utc(audit_records[0].get("time")) <= event_times[0]


def test_create_replays_settled_claim_without_base_ref(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    runs_env = unserved_runs_env
    idempotency_key = "deleted-base-ref-replay-key"
    new_key = "deleted-base-ref-new-key"
    first_prompt = "idempotent-before-deleted-ref-a"
    conflict_prompt = "different-while-deleted-ref-b"
    new_prompt = "new-key-while-deleted-ref-c"
    first_digest = _prompt_digest(first_prompt)
    conflict_digest = _prompt_digest(conflict_prompt)
    new_digest = _prompt_digest(new_prompt)
    observer_path = tmp_path.resolve() / "deleted-ref-launches.jsonl"
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fixture_observer_launcher(observer_path),
    )
    assert daemon.notify == "READY=1", daemon.output()

    first_result = _create_scratch_run_idempotent(
        runs_env,
        prompt=first_prompt,
        idempotency_key=idempotency_key,
    )
    assert first_result.returncode == 0, _cli_output(first_result)
    assert first_prompt not in first_result.stdout
    assert first_prompt not in first_result.stderr

    first_payload = json.loads(first_result.stdout)
    assert isinstance(first_payload, dict)
    run_id = first_payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), first_payload
    revision_sha = first_payload.get("revision_sha")
    tree_sha = first_payload.get("tree_sha")
    assert isinstance(revision_sha, str) and SHA40_RE.fullmatch(revision_sha)
    assert isinstance(tree_sha, str) and SHA40_RE.fullmatch(tree_sha)
    assert revision_sha != runs_env.base_sha
    created_at = _parse_utc(first_payload.get("created_at"))
    started_at = _parse_utc(first_payload.get("started_at"))
    finished_at = _parse_utc(first_payload.get("finished_at"))
    assert created_at <= started_at <= finished_at

    run_dir = runs_env.state_dir / "runs" / run_id
    expected_worktree = run_dir / "worktree"
    snapshots_git = run_dir / "snapshots.git"
    expected_run_fields = {
        "run_id": run_id,
        "repo": "scratch",
        "agent": "codex",
        "state": "completed",
        "snapshot_status": "verified",
        "resumable": True,
        "base_sha": runs_env.base_sha,
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
        "worktree": str(expected_worktree),
        "created_at": first_payload.get("created_at"),
        "started_at": first_payload.get("started_at"),
        "finished_at": first_payload.get("finished_at"),
    }
    assert {
        key: first_payload.get(key) for key in expected_run_fields
    } == expected_run_fields
    _assert_one_fixture_launch(observer_path, run_dir=run_dir)

    db_path = runs_env.state_dir / "runs.sqlite3"
    assert db_path.is_file() and not db_path.is_symlink()
    state_before = _capture_replay_state(
        runs_env,
        db_path=db_path,
        run_id=run_id,
        expected_worktree=expected_worktree,
        snapshots_git=snapshots_git,
        revision_sha=revision_sha,
    )
    assert state_before["run_dirs"] == [run_id]
    assert state_before["worktrees"] == [expected_worktree]
    assert state_before["snapshots_stores"] == [snapshots_git]
    assert state_before["snapshot_refs"] == [
        f"refs/romper/base {runs_env.base_sha}",
        f"refs/romper/latest {revision_sha}",
        f"refs/romper/snapshots/1 {revision_sha}",
    ]

    # The configured base_ref goes away while HEAD still names the same
    # commit: replay needs neither, and a new create needs the base_ref.
    _run_git(
        runs_env.scratch_repo,
        "switch",
        "--quiet",
        "-c",
        "fixture-keep",
        ceiling=runs_env.local_root,
    )
    _run_git(
        runs_env.scratch_repo,
        "update-ref",
        "-d",
        "refs/heads/main",
        ceiling=runs_env.local_root,
    )
    assert (
        _run_git(
            runs_env.scratch_repo,
            "symbolic-ref",
            "HEAD",
            ceiling=runs_env.local_root,
        ).stdout.strip()
        == "refs/heads/fixture-keep"
    )
    assert (
        _run_git(
            runs_env.scratch_repo,
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
            ceiling=runs_env.local_root,
        ).stdout.strip()
        == runs_env.base_sha
    )
    assert _run_git(
        runs_env.scratch_repo,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        ceiling=runs_env.local_root,
    ).stdout.splitlines() == [f"refs/heads/fixture-keep {runs_env.base_sha}"]
    assert (
        _run_git(
            runs_env.scratch_repo,
            "status",
            "--porcelain",
            ceiling=runs_env.local_root,
        ).stdout
        == ""
    )

    replay_result = _create_scratch_run_idempotent(
        runs_env,
        prompt=first_prompt,
        idempotency_key=idempotency_key,
    )
    conflict_result = _create_scratch_run_idempotent(
        runs_env,
        prompt=conflict_prompt,
        idempotency_key=idempotency_key,
    )
    replay_payload = json.loads(replay_result.stdout)
    conflict_payload = json.loads(conflict_result.stdout)
    assert isinstance(replay_payload, dict), _cli_output(replay_result)
    assert isinstance(conflict_payload, dict), _cli_output(conflict_result)
    assert {
        "replay": {
            "returncode": replay_result.returncode,
            "error": replay_payload.get("error"),
            "run_id": replay_payload.get("run_id"),
            "state": replay_payload.get("state"),
            "snapshot_status": replay_payload.get("snapshot_status"),
            "base_sha": replay_payload.get("base_sha"),
            "revision_sha": replay_payload.get("revision_sha"),
            "tree_sha": replay_payload.get("tree_sha"),
        },
        "conflict": {
            "returncode": conflict_result.returncode,
            "error": conflict_payload.get("error"),
        },
    } == {
        "replay": {
            "returncode": 0,
            "error": None,
            "run_id": run_id,
            "state": "completed",
            "snapshot_status": "verified",
            "base_sha": runs_env.base_sha,
            "revision_sha": revision_sha,
            "tree_sha": tree_sha,
        },
        "conflict": {
            "returncode": 1,
            "error": "idempotency_conflict",
        },
    }, f"replay: {_cli_output(replay_result)}\nconflict: {_cli_output(conflict_result)}"

    assert {
        key: replay_payload.get(key) for key in expected_run_fields
    } == expected_run_fields
    assert first_prompt not in replay_result.stdout
    assert first_prompt not in replay_result.stderr
    assert first_prompt not in conflict_result.stdout
    assert first_prompt not in conflict_result.stderr
    assert conflict_prompt not in conflict_result.stdout
    assert conflict_prompt not in conflict_result.stderr
    assert (
        isinstance(conflict_payload.get("message"), str) and conflict_payload["message"]
    )
    assert conflict_payload.get("run_id") in (None, run_id), conflict_payload

    _assert_one_fixture_launch(observer_path, run_dir=run_dir)
    _assert_one_fixture_launch(observer_path, run_dir=run_dir)
    assert (
        _capture_replay_state(
            runs_env,
            db_path=db_path,
            run_id=run_id,
            expected_worktree=expected_worktree,
            snapshots_git=snapshots_git,
            revision_sha=revision_sha,
        )
        == state_before
    )

    new_key_result = _create_scratch_run_idempotent(
        runs_env,
        prompt=new_prompt,
        idempotency_key=new_key,
    )
    assert new_key_result.returncode == 1, _cli_output(new_key_result)
    assert new_prompt not in new_key_result.stdout
    assert new_prompt not in new_key_result.stderr
    new_key_payload = json.loads(new_key_result.stdout)
    assert isinstance(new_key_payload, dict)
    assert new_key_payload.get("error") == "invalid_repo", new_key_payload
    assert new_key_payload.get("run_id") is None, new_key_payload
    assert (
        isinstance(new_key_payload.get("message"), str) and new_key_payload["message"]
    )
    _assert_one_fixture_launch(observer_path, run_dir=run_dir)
    assert (
        _capture_replay_state(
            runs_env,
            db_path=db_path,
            run_id=run_id,
            expected_worktree=expected_worktree,
            snapshots_git=snapshots_git,
            revision_sha=revision_sha,
        )
        == state_before
    )

    assert (
        _run_git(
            runs_env.scratch_repo,
            "symbolic-ref",
            "HEAD",
            ceiling=runs_env.local_root,
        ).stdout.strip()
        == "refs/heads/fixture-keep"
    )
    assert _run_git(
        runs_env.scratch_repo,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        ceiling=runs_env.local_root,
    ).stdout.splitlines() == [f"refs/heads/fixture-keep {runs_env.base_sha}"]
    assert (
        _run_git(
            runs_env.scratch_repo,
            "status",
            "--porcelain",
            ceiling=runs_env.local_root,
        ).stdout
        == ""
    )

    raw_audit, audit_records = _read_audit_records(runs_env.audit_log)
    assert first_prompt not in raw_audit
    assert conflict_prompt not in raw_audit
    assert new_prompt not in raw_audit
    assert len(audit_records) >= 4
    for record in audit_records:
        assert record.get("action") == "create"
        assert record.get("repo") == "scratch"
        assert record.get("agent") == "codex"
        assert record.get("prompt") in (first_digest, conflict_digest, new_digest)
    assert sum(record.get("prompt") == first_digest for record in audit_records) >= 2
    assert sum(record.get("prompt") == conflict_digest for record in audit_records) >= 1
    assert sum(record.get("prompt") == new_digest for record in audit_records) >= 1


FIXTURE_HOLD_MARKER = "fixture-hold.txt"
FIXTURE_HOLD_READY_MARKER = "fixture-hold-ready.txt"
FIXTURE_PARTIAL_FILE = "fixture-partial.txt"


def test_stop_terminates_worker_tree_and_preserves_partial_snapshot(
    runs_env: LocalRunsEnv,
) -> None:
    hold_marker = runs_env.scratch_repo / FIXTURE_HOLD_MARKER
    hold_marker.write_text("hold\n", encoding="utf-8")
    _run_git(
        runs_env.scratch_repo,
        "add",
        FIXTURE_HOLD_MARKER,
        ceiling=runs_env.local_root,
    )
    _run_git(
        runs_env.scratch_repo,
        "commit",
        "--quiet",
        "-m",
        "Seed fixture hold marker",
        ceiling=runs_env.local_root,
    )
    seeded_head = _run_git(
        runs_env.scratch_repo,
        "rev-parse",
        "HEAD",
        ceiling=runs_env.local_root,
    ).stdout.strip()

    prompt = "SYNTHETIC-STOP-HOLD-PROOF"
    create_result = runs_env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert create_result.returncode == 0, _cli_output(create_result)
    assert prompt not in create_result.stdout
    assert prompt not in create_result.stderr

    create_payload = json.loads(create_result.stdout)
    assert isinstance(create_payload, dict), create_payload
    run_id = create_payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), create_payload

    stopped = False
    try:
        run_dir = runs_env.state_dir / "runs" / run_id
        expected_worktree = run_dir / "worktree"
        assert create_payload.get("repo") == "scratch"
        assert create_payload.get("agent") == "codex"
        assert create_payload.get("state") in {"queued", "starting", "running"}
        assert create_payload.get("snapshot_status") == "pending"
        assert create_payload.get("base_sha") == seeded_head
        assert create_payload.get("revision_sha") is None
        assert create_payload.get("tree_sha") is None
        assert create_payload.get("finished_at") is None
        assert create_payload.get("worktree") == str(expected_worktree)

        ready_marker = expected_worktree / FIXTURE_HOLD_READY_MARKER
        partial_file = expected_worktree / FIXTURE_PARTIAL_FILE
        deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        running_payload: dict[str, object] | None = None
        while time.monotonic() < deadline:
            show_running = runs_env.run_cli(
                "run",
                "show",
                run_id,
                "--local-root",
                str(runs_env.local_root),
                "--json",
            )
            assert show_running.returncode == 0, _cli_output(show_running)
            assert prompt not in show_running.stdout
            assert prompt not in show_running.stderr
            candidate = json.loads(show_running.stdout)
            assert isinstance(candidate, dict), candidate
            state = candidate.get("state")
            assert state in {"queued", "starting", "running"}, (
                f"expected busy hold run before stop, got state={state!r}: {candidate}"
            )
            ready_ok = ready_marker.is_file() and not ready_marker.is_symlink()
            partial_ok = (
                ready_ok
                and partial_file.is_file()
                and not partial_file.is_symlink()
                and partial_file.lstat().st_size > 0
            )
            if state == "running" and partial_ok:
                running_payload = candidate
                break
            time.sleep(0.05)

        assert running_payload is not None, (
            "timed out waiting for held fixture run to reach running state with "
            f"{FIXTURE_HOLD_READY_MARKER} and {FIXTURE_PARTIAL_FILE}"
        )
        assert expected_worktree.is_dir() and not expected_worktree.is_symlink()
        assert running_payload.get("snapshot_status") == "pending"
        assert running_payload.get("revision_sha") is None
        assert running_payload.get("tree_sha") is None
        assert running_payload.get("finished_at") is None
        assert not (expected_worktree / "fixture-output.txt").exists()
        partial_bytes = partial_file.read_bytes()
        assert partial_bytes.strip()

        stop_result = runs_env.run_cli(
            "run",
            "stop",
            run_id,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)
        assert prompt not in stop_result.stdout
        assert prompt not in stop_result.stderr
        stopped = True
    finally:
        if not stopped:
            try:
                runs_env.run_cli(
                    "run",
                    "stop",
                    run_id,
                    "--local-root",
                    str(runs_env.local_root),
                    "--json",
                )
            except subprocess.SubprocessError:
                pass

    stop_payload = json.loads(stop_result.stdout)
    assert isinstance(stop_payload, dict), stop_payload
    assert stop_payload.get("run_id") == run_id
    assert stop_payload.get("repo") == "scratch"
    assert stop_payload.get("agent") == "codex"
    assert stop_payload.get("state") == "stopped"
    assert stop_payload.get("snapshot_status") == "verified"
    assert stop_payload.get("base_sha") == seeded_head
    revision_sha = stop_payload.get("revision_sha")
    tree_sha = stop_payload.get("tree_sha")
    assert isinstance(revision_sha, str) and SHA40_RE.fullmatch(revision_sha)
    assert isinstance(tree_sha, str) and SHA40_RE.fullmatch(tree_sha)
    assert revision_sha != seeded_head
    assert stop_payload.get("worktree") == str(expected_worktree)
    started_time = _parse_utc(stop_payload.get("started_at"))
    finished_time = _parse_utc(stop_payload.get("finished_at"))
    assert started_time <= finished_time

    assert partial_file.is_file() and not partial_file.is_symlink()
    assert partial_file.read_bytes() == partial_bytes
    assert not (expected_worktree / "fixture-output.txt").exists()

    snapshots_git = run_dir / "snapshots.git"
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert not snapshots_git.is_relative_to(expected_worktree)
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/base^{commit}",
        ).strip()
        == seeded_head
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/latest^{commit}",
        ).strip()
        == revision_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^",
        ).strip()
        == seeded_head
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^{{tree}}",
        ).strip()
        == tree_sha
    )
    snapshot_files = _git_store(
        runs_env,
        snapshots_git,
        "ls-tree",
        "--name-only",
        "-r",
        tree_sha,
    ).splitlines()
    assert "README.md" in snapshot_files
    assert FIXTURE_HOLD_MARKER in snapshot_files
    assert FIXTURE_PARTIAL_FILE in snapshot_files
    assert "fixture-output.txt" not in snapshot_files
    diff_status = _git_store(
        runs_env,
        snapshots_git,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "--name-status",
        "-r",
        seeded_head,
        revision_sha,
    ).splitlines()
    assert f"A\t{FIXTURE_PARTIAL_FILE}" in diff_status
    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:{FIXTURE_PARTIAL_FILE}",
            ceiling=runs_env.local_root,
        )
        == partial_bytes
    )

    repeat_stop = runs_env.run_cli(
        "run",
        "stop",
        run_id,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert repeat_stop.returncode == 0, _cli_output(repeat_stop)
    assert prompt not in repeat_stop.stdout
    assert prompt not in repeat_stop.stderr
    repeat_payload = json.loads(repeat_stop.stdout)
    assert isinstance(repeat_payload, dict), repeat_payload
    assert repeat_payload.get("run_id") == run_id
    assert repeat_payload.get("state") == "stopped"
    assert repeat_payload.get("snapshot_status") == "verified"
    assert repeat_payload.get("revision_sha") == revision_sha
    assert repeat_payload.get("tree_sha") == tree_sha

    show_result = runs_env.run_cli(
        "run",
        "show",
        run_id,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert show_result.returncode == 0, _cli_output(show_result)
    assert prompt not in show_result.stdout
    assert prompt not in show_result.stderr
    show_payload = json.loads(show_result.stdout)
    assert isinstance(show_payload, dict), show_payload
    assert show_payload.get("run_id") == run_id
    assert show_payload.get("state") == "stopped"
    assert show_payload.get("snapshot_status") == "verified"
    assert show_payload.get("base_sha") == seeded_head
    assert show_payload.get("revision_sha") == revision_sha
    assert show_payload.get("tree_sha") == tree_sha
    assert show_payload.get("worktree") == str(expected_worktree)

    events = show_payload.get("events")
    assert isinstance(events, list) and len(events) >= 4
    assert all(isinstance(event, dict) for event in events)
    assert [event.get("seq") for event in events] == list(range(1, len(events) + 1))
    event_types = [event.get("type") for event in events]
    assert set(event_types) <= CANONICAL_EVENT_TYPES
    assert event_types[:3] == ["run.queued", "run.started", "message.user"]
    assert event_types[-1] == "run.finished"
    terminal_payload = events[-1].get("payload")
    assert isinstance(terminal_payload, dict)
    assert terminal_payload.get("status") == "stopped"
    assert terminal_payload.get("snapshot_status") == "verified"
    assert terminal_payload.get("revision_sha") == revision_sha
    assert terminal_payload.get("tree_sha") == tree_sha
    event_times = [_parse_utc(event.get("created_at")) for event in events]
    assert event_times == sorted(event_times)

    db_path = runs_env.state_dir / "runs.sqlite3"
    assert db_path.is_file() and not db_path.is_symlink()
    run_rows = _read_runs_table(db_path)
    assert len(run_rows) == 1
    run_row = run_rows[0]
    assert _row_run_id(run_row) == run_id
    assert run_row["state"] == "stopped"
    assert run_row["snapshot_status"] == "verified"
    assert run_row["base_sha"] == seeded_head
    assert run_row["revision_sha"] == revision_sha
    assert run_row["tree_sha"] == tree_sha

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=seeded_head,
        expected_entries=["README.md", FIXTURE_HOLD_MARKER],
    )

    raw_audit, audit_records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    create_records = [
        record for record in audit_records if record.get("action") == "create"
    ]
    stop_records = [
        record for record in audit_records if record.get("action") == "stop"
    ]
    assert len(create_records) == 1
    assert create_records[0].get("outcome") == "requested"
    assert create_records[0].get("repo") == "scratch"
    assert create_records[0].get("agent") == "codex"
    assert create_records[0].get("prompt") == _prompt_digest(prompt)
    assert _parse_utc(create_records[0].get("time")) <= event_times[0]
    assert stop_records
    assert all(record.get("run_id") == run_id for record in stop_records)


FIXTURE_HOLD_CHILD_EXITED_MARKER = "fixture-hold-child-exited.txt"
FIXTURE_HOLD_EXITED_MARKER = "fixture-hold-exited.txt"
LAUNCH_GATE_SCRIPT = Path(__file__).resolve().with_name("_runs_cli_launch_gate.py")


def _seed_hold_scratch_repo(runs_env: LocalRunsEnv, content: str = "hold\n") -> str:
    hold_marker = runs_env.scratch_repo / FIXTURE_HOLD_MARKER
    hold_marker.write_text(content, encoding="utf-8")
    _run_git(
        runs_env.scratch_repo,
        "add",
        FIXTURE_HOLD_MARKER,
        ceiling=runs_env.local_root,
    )
    _run_git(
        runs_env.scratch_repo,
        "commit",
        "--quiet",
        "-m",
        "Seed fixture hold marker",
        ceiling=runs_env.local_root,
    )
    return _run_git(
        runs_env.scratch_repo,
        "rev-parse",
        "HEAD",
        ceiling=runs_env.local_root,
    ).stdout.strip()


def _parse_positive_pid(value: object, *, label: str) -> int:
    assert isinstance(value, int) and not isinstance(value, bool) and value > 0, (
        f"expected positive integer {label}, got {value!r}"
    )
    return value


def _assert_process_in_group(pid: int, expected_pgid: int, *, label: str) -> None:
    try:
        observed_pgid = os.getpgid(pid)
    except ProcessLookupError as exc:
        raise AssertionError(
            f"expected live {label} PID {pid} in process group {expected_pgid}"
        ) from exc
    assert observed_pgid == expected_pgid, (
        f"expected {label} PID {pid} in process group {expected_pgid}, "
        f"got pgid {observed_pgid}"
    )


def _assert_process_exited(pid: int, *, label: str) -> None:
    try:
        surviving_pgid = os.getpgid(pid)
    except ProcessLookupError:
        return
    raise AssertionError(
        f"expected {label} PID {pid} to have exited and been reaped before "
        f"stop returned, but os.getpgid({pid}) reported pgid {surviving_pgid}"
    )


def _cleanup_test_popen(proc: subprocess.Popen[str]) -> tuple[str, str]:
    if proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
    try:
        return proc.communicate(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.communicate(timeout=5.0)


def test_local_lifecycle_review_stop_drains_fixture_and_child_before_snapshot(
    runs_env: LocalRunsEnv,
) -> None:
    seeded_head = _seed_hold_scratch_repo(runs_env)
    prompt = "SYNTHETIC-REVIEW-DRAIN-PROOF"

    create_result = runs_env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert create_result.returncode == 0, _cli_output(create_result)
    assert prompt not in create_result.stdout
    assert prompt not in create_result.stderr

    create_payload = json.loads(create_result.stdout)
    assert isinstance(create_payload, dict), create_payload
    run_id = create_payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), create_payload

    stopped = False
    try:
        run_dir = runs_env.state_dir / "runs" / run_id
        expected_worktree = run_dir / "worktree"
        assert create_payload.get("repo") == "scratch"
        assert create_payload.get("agent") == "codex"
        assert create_payload.get("state") in {"queued", "starting", "running"}
        assert create_payload.get("snapshot_status") == "pending"
        assert create_payload.get("base_sha") == seeded_head
        assert create_payload.get("revision_sha") is None
        assert create_payload.get("tree_sha") is None
        assert create_payload.get("finished_at") is None
        assert create_payload.get("worktree") == str(expected_worktree)

        ready_marker = expected_worktree / FIXTURE_HOLD_READY_MARKER
        partial_file = expected_worktree / FIXTURE_PARTIAL_FILE
        child_exit_marker = expected_worktree / FIXTURE_HOLD_CHILD_EXITED_MARKER
        parent_exit_marker = expected_worktree / FIXTURE_HOLD_EXITED_MARKER

        deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        running_payload: dict[str, object] | None = None
        raw_ready = ""
        while time.monotonic() < deadline:
            show_running = runs_env.run_cli(
                "run",
                "show",
                run_id,
                "--local-root",
                str(runs_env.local_root),
                "--json",
            )
            assert show_running.returncode == 0, _cli_output(show_running)
            assert prompt not in show_running.stdout
            assert prompt not in show_running.stderr
            candidate = json.loads(show_running.stdout)
            assert isinstance(candidate, dict), candidate
            state = candidate.get("state")
            assert state in {"queued", "starting", "running"}, (
                f"expected active hold run before stop, got state={state!r}: {candidate}"
            )
            ready_ok = (
                ready_marker.is_file()
                and not ready_marker.is_symlink()
                and ready_marker.lstat().st_size > 0
            )
            partial_ok = (
                ready_ok
                and partial_file.is_file()
                and not partial_file.is_symlink()
                and partial_file.lstat().st_size > 0
            )
            if state == "running" and partial_ok:
                candidate_ready = ready_marker.read_text(encoding="utf-8")
                if not candidate_ready.lstrip().startswith("{"):
                    raw_ready = candidate_ready
                    running_payload = candidate
                    break
                try:
                    json.loads(candidate_ready)
                except json.JSONDecodeError:
                    pass
                else:
                    raw_ready = candidate_ready
                    running_payload = candidate
                    break
            time.sleep(0.05)

        assert running_payload is not None, (
            "timed out waiting for held fixture run to reach running state with "
            f"{FIXTURE_HOLD_READY_MARKER} and {FIXTURE_PARTIAL_FILE}"
        )

        try:
            ready_meta = json.loads(raw_ready)
        except json.JSONDecodeError as exc:
            raise AssertionError(
                f"bundled hold fixture readiness marker {FIXTURE_HOLD_READY_MARKER} "
                "must record JSON worker_pid, child_pid, and pgid for the fixture "
                "parent and its harmless child to prove both exist before stop and "
                f"drain before snapshot publication; got {raw_ready!r}"
            ) from exc
        assert isinstance(ready_meta, dict), (
            f"expected JSON object in {FIXTURE_HOLD_READY_MARKER}, got {ready_meta!r}"
        )
        assert ready_meta.get("status") == "ready", ready_meta
        worker_pid = _parse_positive_pid(
            ready_meta.get("worker_pid"), label="worker_pid"
        )
        child_pid = _parse_positive_pid(ready_meta.get("child_pid"), label="child_pid")
        pgid = _parse_positive_pid(ready_meta.get("pgid"), label="pgid")
        assert child_pid != worker_pid, (
            f"expected harmless child PID distinct from fixture parent: {ready_meta}"
        )
        assert pgid == worker_pid, (
            f"expected fixture parent and harmless child to share pgid: {ready_meta}"
        )

        _assert_process_in_group(worker_pid, pgid, label="fixture parent")
        _assert_process_in_group(child_pid, pgid, label="fixture child")
        assert not child_exit_marker.exists()
        assert not parent_exit_marker.exists()
        assert not (expected_worktree / "fixture-output.txt").exists()
        partial_bytes = partial_file.read_bytes()
        assert partial_bytes.strip()

        stop_result = runs_env.run_cli(
            "run",
            "stop",
            run_id,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)
        assert prompt not in stop_result.stdout
        assert prompt not in stop_result.stderr
        stopped = True
    finally:
        if not stopped:
            try:
                runs_env.run_cli(
                    "run",
                    "stop",
                    run_id,
                    "--local-root",
                    str(runs_env.local_root),
                    "--json",
                )
            except subprocess.SubprocessError:
                pass

    _assert_process_exited(worker_pid, label="fixture parent")
    _assert_process_exited(child_pid, label="fixture child")

    stop_payload = json.loads(stop_result.stdout)
    assert isinstance(stop_payload, dict), stop_payload
    assert stop_payload.get("run_id") == run_id
    assert stop_payload.get("repo") == "scratch"
    assert stop_payload.get("agent") == "codex"
    assert stop_payload.get("state") == "stopped"
    assert stop_payload.get("snapshot_status") == "verified"
    assert stop_payload.get("resumable") is True
    assert stop_payload.get("base_sha") == seeded_head
    revision_sha = stop_payload.get("revision_sha")
    tree_sha = stop_payload.get("tree_sha")
    assert isinstance(revision_sha, str) and SHA40_RE.fullmatch(revision_sha)
    assert isinstance(tree_sha, str) and SHA40_RE.fullmatch(tree_sha)
    assert revision_sha != seeded_head
    assert _parse_utc(stop_payload.get("started_at")) <= _parse_utc(
        stop_payload.get("finished_at")
    )

    snapshots_git = run_dir / "snapshots.git"
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert not snapshots_git.is_relative_to(expected_worktree)
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/base^{commit}",
        ).strip()
        == seeded_head
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/latest^{commit}",
        ).strip()
        == revision_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^",
        ).strip()
        == seeded_head
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^{{tree}}",
        ).strip()
        == tree_sha
    )
    snapshot_files = _git_store(
        runs_env,
        snapshots_git,
        "ls-tree",
        "--name-only",
        "-r",
        tree_sha,
    ).splitlines()
    assert "README.md" in snapshot_files
    assert FIXTURE_HOLD_MARKER in snapshot_files
    assert FIXTURE_PARTIAL_FILE in snapshot_files
    assert FIXTURE_HOLD_READY_MARKER in snapshot_files
    assert FIXTURE_HOLD_CHILD_EXITED_MARKER in snapshot_files, (
        "expected harmless child exit marker inside published partial snapshot "
        f"to prove child exited before capture: {snapshot_files}"
    )
    assert FIXTURE_HOLD_EXITED_MARKER in snapshot_files, (
        "expected fixture parent drain marker inside published partial snapshot "
        f"to prove parent reaped child before capture: {snapshot_files}"
    )
    assert "fixture-output.txt" not in snapshot_files

    assert (
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:{FIXTURE_PARTIAL_FILE}",
            ceiling=runs_env.local_root,
        )
        == partial_bytes
    )
    snapshot_ready = json.loads(
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:{FIXTURE_HOLD_READY_MARKER}",
            ceiling=runs_env.local_root,
        ).decode("utf-8")
    )
    assert snapshot_ready == ready_meta

    snapshot_child_exit = json.loads(
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:{FIXTURE_HOLD_CHILD_EXITED_MARKER}",
            ceiling=runs_env.local_root,
        ).decode("utf-8")
    )
    assert isinstance(snapshot_child_exit, dict), snapshot_child_exit
    assert snapshot_child_exit.get("status") == "exited"
    assert snapshot_child_exit.get("child_pid") == child_pid
    assert snapshot_child_exit.get("pgid") == pgid

    snapshot_parent_exit = json.loads(
        _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "blob",
            f"{revision_sha}:{FIXTURE_HOLD_EXITED_MARKER}",
            ceiling=runs_env.local_root,
        ).decode("utf-8")
    )
    assert isinstance(snapshot_parent_exit, dict), snapshot_parent_exit
    assert snapshot_parent_exit.get("status") == "drained"
    assert snapshot_parent_exit.get("worker_pid") == worker_pid
    assert snapshot_parent_exit.get("child_pid") == child_pid
    assert snapshot_parent_exit.get("pgid") == pgid
    child_rc = snapshot_parent_exit.get("child_returncode")
    assert isinstance(child_rc, int) and not isinstance(child_rc, bool), (
        snapshot_parent_exit
    )

    show_result = runs_env.run_cli(
        "run",
        "show",
        run_id,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert show_result.returncode == 0, _cli_output(show_result)
    show_payload = json.loads(show_result.stdout)
    assert show_payload.get("state") == "stopped"
    assert show_payload.get("snapshot_status") == "verified"
    assert show_payload.get("revision_sha") == revision_sha
    assert show_payload.get("tree_sha") == tree_sha
    events = show_payload.get("events")
    assert isinstance(events, list) and len(events) >= 4
    assert [event.get("seq") for event in events] == list(range(1, len(events) + 1))
    assert events[-1].get("type") == "run.finished"
    assert events[-1].get("payload") == {
        "status": "stopped",
        "snapshot_status": "verified",
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
    }

    db_path = runs_env.state_dir / "runs.sqlite3"
    run_rows = _read_runs_table(db_path)
    assert len(run_rows) == 1
    assert _row_run_id(run_rows[0]) == run_id
    assert run_rows[0]["state"] == "stopped"
    assert run_rows[0]["snapshot_status"] == "verified"
    assert run_rows[0]["revision_sha"] == revision_sha
    assert run_rows[0]["tree_sha"] == tree_sha
    turn_rows = _read_turns_for_run(db_path, run_id)
    assert len(turn_rows) == 1
    assert turn_rows[0]["state"] == "stopped"

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=seeded_head,
        expected_entries=["README.md", FIXTURE_HOLD_MARKER],
    )
    raw_audit, audit_records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    assert any(
        record.get("action") == "create"
        and record.get("outcome") == "requested"
        and record.get("prompt") == _prompt_digest(prompt)
        for record in audit_records
    )
    assert any(
        record.get("action") == "stop"
        and record.get("outcome") == "requested"
        and record.get("run_id") == run_id
        for record in audit_records
    )


def test_local_lifecycle_review_stop_rejects_active_foreground_wait_without_mutation(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    seeded_head = _seed_hold_scratch_repo(runs_env)
    prompt = "SYNTHETIC-REVIEW-FOREGROUND-STOP-PROOF"
    db_path = runs_env.state_dir / "runs.sqlite3"

    creator = subprocess.Popen(
        [
            str(_romper_executable()),
            "run",
            "create",
            "--repo",
            "scratch",
            "--agent",
            "codex",
            "--prompt",
            prompt,
            "--wait",
            "--config",
            str(runs_env.config_path),
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        discover_deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        run_id: str | None = None
        while time.monotonic() < discover_deadline:
            if creator.poll() is not None:
                stdout, stderr = creator.communicate(timeout=5.0)
                early = subprocess.CompletedProcess(
                    creator.args, creator.returncode, stdout, stderr
                )
                raise AssertionError(
                    "foreground create --wait exited before creating run row:\n"
                    f"{_cli_output(early)}"
                )
            if db_path.is_file():
                try:
                    rows = _read_runs_table(db_path)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    assert len(rows) == 1, rows
                    candidate_id = _row_run_id(rows[0])
                    assert isinstance(candidate_id, str) and RUN_ID_RE.fullmatch(
                        candidate_id
                    ), rows[0]
                    run_id = candidate_id
                    break
            time.sleep(0.02)

        assert run_id is not None, (
            "timed out waiting for foreground create --wait to persist a run row"
        )
        run_dir = runs_env.state_dir / "runs" / run_id
        expected_worktree = run_dir / "worktree"
        snapshots_git = run_dir / "snapshots.git"
        ready_marker = expected_worktree / FIXTURE_HOLD_READY_MARKER
        partial_file = expected_worktree / FIXTURE_PARTIAL_FILE

        ready_deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        show_before: dict[str, object] | None = None
        while time.monotonic() < ready_deadline:
            if creator.poll() is not None:
                stdout, stderr = creator.communicate(timeout=5.0)
                early = subprocess.CompletedProcess(
                    creator.args, creator.returncode, stdout, stderr
                )
                raise AssertionError(
                    "foreground create --wait exited before reaching held ready state:\n"
                    f"{_cli_output(early)}"
                )
            show_running = runs_env.run_cli(
                "run",
                "show",
                run_id,
                "--local-root",
                str(runs_env.local_root),
                "--json",
            )
            assert show_running.returncode == 0, _cli_output(show_running)
            assert prompt not in show_running.stdout
            assert prompt not in show_running.stderr
            candidate = json.loads(show_running.stdout)
            assert isinstance(candidate, dict), candidate
            events = candidate.get("events")
            has_partial_event = isinstance(events, list) and any(
                isinstance(event, dict)
                and event.get("type") == "file.changed"
                and isinstance(event.get("payload"), dict)
                and event["payload"].get("path") == FIXTURE_PARTIAL_FILE
                for event in events
            )
            ready_ok = (
                ready_marker.is_file()
                and not ready_marker.is_symlink()
                and ready_marker.lstat().st_size > 0
                and partial_file.is_file()
                and not partial_file.is_symlink()
                and partial_file.lstat().st_size > 0
            )
            if candidate.get("state") == "running" and ready_ok and has_partial_event:
                show_before = candidate
                break
            time.sleep(0.02)

        assert show_before is not None, (
            "timed out waiting for active foreground create --wait run to become ready"
        )
        assert creator.poll() is None

        runs_before = _read_runs_table(db_path)
        turns_before = _read_turns_for_run(db_path, run_id)
        events_before = _read_events_for_run(db_path, run_id)
        refs_before = _git_store(
            runs_env,
            snapshots_git,
            "for-each-ref",
            "--format=%(refname) %(objectname)",
        ).splitlines()

        assert len(runs_before) == 1
        assert runs_before[0]["state"] == "running"
        assert runs_before[0]["snapshot_status"] == "pending"
        assert runs_before[0]["resumable"] == 0
        assert runs_before[0]["worktree_ready"] == 1
        assert runs_before[0]["base_sha"] == seeded_head
        assert runs_before[0]["revision_sha"] is None
        assert runs_before[0]["tree_sha"] is None
        assert runs_before[0]["finished_at"] is None
        assert len(turns_before) == 1
        assert turns_before[0]["state"] == "running"
        assert turns_before[0]["finished_at"] is None
        assert all(event["type"] != "run.finished" for event in events_before)
        assert refs_before == [f"refs/romper/base {seeded_head}"]
        assert not _ref_exists(runs_env, snapshots_git, "refs/romper/latest")
        assert not _ref_exists(runs_env, snapshots_git, "refs/romper/snapshots/1")

        stop_result = runs_env.run_cli(
            "run",
            "stop",
            run_id,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
        assert creator.poll() is None, (
            "unsupported stop unexpectedly terminated active foreground create --wait"
        )

        show_after_result = runs_env.run_cli(
            "run",
            "show",
            run_id,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
        runs_after = _read_runs_table(db_path)
        turns_after = _read_turns_for_run(db_path, run_id)
        events_after = _read_events_for_run(db_path, run_id)
        refs_after = _git_store(
            runs_env,
            snapshots_git,
            "for-each-ref",
            "--format=%(refname) %(objectname)",
        ).splitlines()
        has_latest_after = _ref_exists(runs_env, snapshots_git, "refs/romper/latest")
        has_snap1_after = _ref_exists(
            runs_env, snapshots_git, "refs/romper/snapshots/1"
        )
        raw_audit, audit_records = _read_audit_records(runs_env.audit_log)
        assert creator.poll() is None, (
            "foreground create --wait exited before post-stop readbacks completed"
        )
    finally:
        _cleanup_test_popen(creator)

    assert stop_result.returncode == 1, _cli_output(stop_result)
    assert prompt not in stop_result.stdout
    assert prompt not in stop_result.stderr
    stop_payload = json.loads(stop_result.stdout)
    assert isinstance(stop_payload, dict), stop_payload
    assert isinstance(stop_payload.get("error"), str) and stop_payload["error"]
    assert isinstance(stop_payload.get("message"), str) and stop_payload["message"]
    assert stop_payload.get("run_id") in (None, run_id), stop_payload

    assert runs_after == runs_before, (
        "unsupported stop of active foreground create --wait mutated SQLite runs "
        f"row: before={runs_before!r} after={runs_after!r} "
        f"(stop_payload={stop_payload!r})"
    )
    assert stop_payload.get("state") in (None, "running"), (
        "unsupported stop of active foreground create --wait must not report a "
        f"mutated state: {stop_payload}"
    )

    assert show_after_result.returncode == 0, _cli_output(show_after_result)
    assert prompt not in show_after_result.stdout
    assert prompt not in show_after_result.stderr
    show_after = json.loads(show_after_result.stdout)
    assert show_after == show_before, (
        "unsupported stop of active foreground create --wait mutated run show "
        f"state: before={show_before!r} after={show_after!r}"
    )
    assert turns_after == turns_before, (
        "unsupported stop of active foreground create --wait mutated SQLite turns "
        f"row: before={turns_before!r} after={turns_after!r}"
    )
    assert events_after == events_before
    assert refs_after == refs_before
    assert not has_latest_after
    assert not has_snap1_after

    assert prompt not in raw_audit
    create_records = [
        record for record in audit_records if record.get("action") == "create"
    ]
    stop_records = [
        record for record in audit_records if record.get("action") == "stop"
    ]
    assert len(create_records) == 1
    assert create_records[0].get("outcome") == "requested"
    assert create_records[0].get("prompt") == _prompt_digest(prompt)
    assert len(stop_records) == 1
    assert stop_records[0].get("outcome") == "requested"
    assert stop_records[0].get("run_id") == run_id

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=seeded_head,
        expected_entries=["README.md", FIXTURE_HOLD_MARKER],
    )


def test_local_lifecycle_review_stop_during_background_launch_settles_consistently(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    assert LAUNCH_GATE_SCRIPT.is_file() and not LAUNCH_GATE_SCRIPT.is_symlink()
    seeded_head = _seed_hold_scratch_repo(runs_env)
    prompt = "SYNTHETIC-REVIEW-LAUNCH-STOP-PROOF"
    db_path = runs_env.state_dir / "runs.sqlite3"

    ready_r, ready_w = os.pipe()
    release_r, release_w = os.pipe()
    creator: subprocess.Popen[str] | None = None
    stopper: subprocess.Popen[str] | None = None
    run_id: str | None = None
    stop_result: subprocess.CompletedProcess[str] | None = None
    create_result: subprocess.CompletedProcess[str] | None = None

    try:
        creator = subprocess.Popen(
            [
                sys.executable,
                "-P",
                str(LAUNCH_GATE_SCRIPT),
                "--ready-fd",
                str(ready_w),
                "--release-fd",
                str(release_r),
                "--timeout",
                str(CLI_TIMEOUT_SECONDS),
                "--romper-bin",
                str(_romper_executable()),
                "--",
                "run",
                "create",
                "--repo",
                "scratch",
                "--agent",
                "codex",
                "--prompt",
                prompt,
                "--config",
                str(runs_env.config_path),
                "--local-root",
                str(runs_env.local_root),
                "--json",
            ],
            cwd=runs_env.local_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            pass_fds=(ready_w, release_r),
        )
        os.close(ready_w)
        ready_w = -1
        os.close(release_r)
        release_r = -1

        ready_line = _read_pipe_line(ready_r, timeout=CLI_TIMEOUT_SECONDS)
        os.close(ready_r)
        ready_r = -1

        if not ready_line.endswith("\n"):
            stdout, stderr = creator.communicate(timeout=CLI_TIMEOUT_SECONDS)
            early = subprocess.CompletedProcess(
                creator.args, creator.returncode, stdout, stderr
            )
            raise AssertionError(
                f"creator exited before background owner launch gate:\n{_cli_output(early)}"
            )

        candidate_id = ready_line.strip()
        assert RUN_ID_RE.fullmatch(candidate_id), (
            f"unexpected paused run_id: {candidate_id!r}"
        )
        run_id = candidate_id

        queued_show = runs_env.run_cli(
            "run",
            "show",
            run_id,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
        assert queued_show.returncode == 0, _cli_output(queued_show)
        assert prompt not in queued_show.stdout
        assert prompt not in queued_show.stderr
        queued_payload = json.loads(queued_show.stdout)
        assert isinstance(queued_payload, dict), queued_payload
        assert queued_payload.get("run_id") == run_id
        assert queued_payload.get("state") == "queued"
        assert queued_payload.get("snapshot_status") == "pending"
        assert queued_payload.get("base_sha") == seeded_head
        assert queued_payload.get("revision_sha") is None
        assert queued_payload.get("tree_sha") is None
        assert queued_payload.get("started_at") is None
        assert queued_payload.get("finished_at") is None
        queued_events = queued_payload.get("events")
        assert isinstance(queued_events, list) and len(queued_events) == 1
        assert queued_events[0].get("type") == "run.queued"

        stopper = subprocess.Popen(
            [
                str(_romper_executable()),
                "run",
                "stop",
                run_id,
                "--local-root",
                str(runs_env.local_root),
                "--json",
            ],
            cwd=runs_env.local_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

        stop_observed = False
        observe_deadline = time.monotonic() + 10.0
        stopping_seen_at: float | None = None
        audit_seen_at: float | None = None
        while time.monotonic() < observe_deadline:
            if stopper.poll() is not None:
                stop_observed = True
                break
            run_rows = _read_runs_table(db_path)
            matching = [row for row in run_rows if _row_run_id(row) == run_id]
            if matching and matching[0]["state"] == "stopping":
                if stopping_seen_at is None:
                    stopping_seen_at = time.monotonic()
                elif time.monotonic() - stopping_seen_at >= 0.2:
                    stop_observed = True
                    break
            if runs_env.audit_log.is_file():
                _, audit_records = _read_audit_records(runs_env.audit_log)
                if any(
                    record.get("action") == "stop" and record.get("run_id") == run_id
                    for record in audit_records
                ):
                    if audit_seen_at is None:
                        audit_seen_at = time.monotonic()
                    elif (
                        stopping_seen_at is None
                        and time.monotonic() - audit_seen_at >= 0.5
                    ):
                        stop_observed = True
                        break
            time.sleep(0.02)

        assert stop_observed, (
            "timed out waiting for stop CLI to observe the queued background launch"
        )

        _write_pipe_all(release_w, b"go\n")
        os.close(release_w)
        release_w = -1

        create_stdout, create_stderr = creator.communicate(timeout=CLI_TIMEOUT_SECONDS)
        create_result = subprocess.CompletedProcess(
            creator.args, creator.returncode, create_stdout, create_stderr
        )
        stop_stdout, stop_stderr = stopper.communicate(timeout=CLI_TIMEOUT_SECONDS)
        stop_result = subprocess.CompletedProcess(
            stopper.args, stopper.returncode, stop_stdout, stop_stderr
        )
    finally:
        for fd in (ready_r, ready_w, release_r, release_w):
            if fd >= 0:
                os.close(fd)
        if creator is not None and creator.poll() is None:
            _cleanup_test_popen(creator)
        if stopper is not None and stopper.poll() is None:
            _cleanup_test_popen(stopper)
        if run_id is not None and (stop_result is None or stop_result.returncode != 0):
            settle_deadline = time.monotonic() + 5.0
            settled = False
            while time.monotonic() < settle_deadline:
                try:
                    rows = _read_runs_table(db_path)
                except (FileNotFoundError, sqlite3.OperationalError):
                    break
                matching = [row for row in rows if _row_run_id(row) == run_id]
                if matching and matching[0]["state"] in {
                    "stopped",
                    "completed",
                    "interrupted",
                    "failed",
                }:
                    settled = True
                    break
                time.sleep(0.05)
            if not settled:
                try:
                    runs_env.run_cli(
                        "run",
                        "stop",
                        run_id,
                        "--local-root",
                        str(runs_env.local_root),
                        "--json",
                    )
                except subprocess.SubprocessError:
                    pass

    assert create_result is not None and stop_result is not None and run_id is not None
    assert create_result.returncode == 0, _cli_output(create_result)
    assert prompt not in create_result.stdout
    assert prompt not in create_result.stderr
    create_payload = json.loads(create_result.stdout)
    assert isinstance(create_payload, dict), create_payload
    assert create_payload.get("run_id") == run_id
    assert create_payload.get("repo") == "scratch"
    assert create_payload.get("agent") == "codex"
    assert create_payload.get("base_sha") == seeded_head
    assert create_payload.get("state") in {
        "queued",
        "starting",
        "running",
        "stopping",
        "stopped",
    }

    show_result = runs_env.run_cli(
        "run",
        "show",
        run_id,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert show_result.returncode == 0, _cli_output(show_result)
    assert prompt not in show_result.stdout
    assert prompt not in show_result.stderr
    show_payload = json.loads(show_result.stdout)
    assert isinstance(show_payload, dict), show_payload

    assert stop_result.returncode == 0, (
        "expected stop during ordinary background launch to wait for owner handoff "
        "and settle consistently rather than failing and contradicting final state "
        f"{show_payload.get('state')!r} "
        f"(snapshot={show_payload.get('snapshot_status')!r}):\n"
        f"stop: {_cli_output(stop_result)}\n"
        f"create: {_cli_output(create_result)}"
    )
    assert prompt not in stop_result.stdout
    assert prompt not in stop_result.stderr

    stop_payload = json.loads(stop_result.stdout)
    assert isinstance(stop_payload, dict), stop_payload
    assert stop_payload.get("run_id") == run_id
    assert stop_payload.get("repo") == "scratch"
    assert stop_payload.get("agent") == "codex"
    assert stop_payload.get("state") == "stopped"
    assert stop_payload.get("snapshot_status") == "verified"
    assert stop_payload.get("resumable") is True
    assert stop_payload.get("base_sha") == seeded_head
    revision_sha = stop_payload.get("revision_sha")
    tree_sha = stop_payload.get("tree_sha")
    assert isinstance(revision_sha, str) and SHA40_RE.fullmatch(revision_sha)
    assert isinstance(tree_sha, str) and SHA40_RE.fullmatch(tree_sha)
    assert revision_sha != seeded_head
    assert _parse_utc(stop_payload.get("created_at")) <= _parse_utc(
        stop_payload.get("finished_at")
    )

    assert show_payload.get("run_id") == run_id
    assert show_payload.get("state") == "stopped"
    assert show_payload.get("snapshot_status") == "verified"
    assert show_payload.get("base_sha") == seeded_head
    assert show_payload.get("revision_sha") == revision_sha
    assert show_payload.get("tree_sha") == tree_sha
    events = show_payload.get("events")
    assert isinstance(events, list) and len(events) >= 2
    assert [event.get("seq") for event in events] == list(range(1, len(events) + 1))
    event_types = [event.get("type") for event in events]
    assert set(event_types) <= CANONICAL_EVENT_TYPES
    assert event_types[0] == "run.queued"
    assert event_types[-1] == "run.finished"
    assert events[-1].get("payload") == {
        "status": "stopped",
        "snapshot_status": "verified",
        "revision_sha": revision_sha,
        "tree_sha": tree_sha,
    }
    event_times = [_parse_utc(event.get("created_at")) for event in events]
    assert event_times == sorted(event_times)

    run_rows = _read_runs_table(db_path)
    assert len(run_rows) == 1
    assert _row_run_id(run_rows[0]) == run_id
    assert run_rows[0]["state"] == "stopped"
    assert run_rows[0]["snapshot_status"] == "verified"
    assert run_rows[0]["base_sha"] == seeded_head
    assert run_rows[0]["revision_sha"] == revision_sha
    assert run_rows[0]["tree_sha"] == tree_sha
    turn_rows = _read_turns_for_run(db_path, run_id)
    assert len(turn_rows) == 1
    assert turn_rows[0]["state"] == "stopped"
    assert turn_rows[0]["finished_at"] is not None

    run_dir = runs_env.state_dir / "runs" / run_id
    snapshots_git = run_dir / "snapshots.git"
    assert snapshots_git.is_dir() and not snapshots_git.is_symlink()
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/base^{commit}",
        ).strip()
        == seeded_head
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            "refs/romper/latest^{commit}",
        ).strip()
        == revision_sha
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^",
        ).strip()
        == seeded_head
    )
    assert (
        _git_store(
            runs_env,
            snapshots_git,
            "rev-parse",
            "--verify",
            f"{revision_sha}^{{tree}}",
        ).strip()
        == tree_sha
    )

    repeat_stop = runs_env.run_cli(
        "run",
        "stop",
        run_id,
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    assert repeat_stop.returncode == 0, _cli_output(repeat_stop)
    repeat_payload = json.loads(repeat_stop.stdout)
    assert repeat_payload.get("run_id") == run_id
    assert repeat_payload.get("state") == "stopped"
    assert repeat_payload.get("snapshot_status") == "verified"
    assert repeat_payload.get("revision_sha") == revision_sha
    assert repeat_payload.get("tree_sha") == tree_sha

    raw_audit, audit_records = _read_audit_records(runs_env.audit_log)
    assert prompt not in raw_audit
    create_records = [
        record for record in audit_records if record.get("action") == "create"
    ]
    stop_records = [
        record for record in audit_records if record.get("action") == "stop"
    ]
    assert len(create_records) == 1
    assert create_records[0].get("outcome") == "requested"
    assert create_records[0].get("prompt") == _prompt_digest(prompt)
    assert len(stop_records) >= 2
    assert all(record.get("run_id") == run_id for record in stop_records)

    _assert_source_repo_unchanged(
        runs_env,
        expected_head=seeded_head,
        expected_entries=["README.md", FIXTURE_HOLD_MARKER],
    )


def _file_tree_state(root: Path) -> dict[str, tuple[object, ...]]:
    state: dict[str, tuple[object, ...]] = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        entry: tuple[object, ...] = (
            stat.S_IFMT(info.st_mode),
            stat.S_IMODE(info.st_mode),
            info.st_size,
            info.st_mtime_ns,
        )
        if stat.S_ISREG(info.st_mode):
            entry += (hashlib.sha256(path.read_bytes()).hexdigest(),)
        state[str(path.relative_to(root))] = entry
    return state


def _list_runs(runs_env: LocalRunsEnv, *args: str) -> subprocess.CompletedProcess[str]:
    return runs_env.run_cli(
        "run", "list", *args, "--local-root", str(runs_env.local_root)
    )


def _list_json(runs_env: LocalRunsEnv, *args: str) -> dict[str, object]:
    listed = _list_runs(runs_env, *args, "--json")
    assert listed.returncode == 0, _cli_output(listed)
    return json.loads(listed.stdout)


def _shown_without_events(runs_env: LocalRunsEnv, run_id: str) -> dict[str, object]:
    shown = runs_env.run_cli(
        "run", "show", run_id, "--local-root", str(runs_env.local_root), "--json"
    )
    assert shown.returncode == 0, _cli_output(shown)
    payload = json.loads(shown.stdout)
    del payload["events"]
    return payload


def test_list_reports_runs_newest_first_with_filters_and_writes_nothing(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
) -> None:
    runs_env = unserved_runs_env
    # Contract: `list --json` prints {"runs": [...]}, newest created_at first
    # (run_id breaks ties). Each entry has show's fields without "events".
    # --state and --repo filter exactly. Like show, list reads one read-only
    # SQLite snapshot. That may leave SQLite's -shm index and an empty -wal
    # beside the database, but list changes no other file, including the
    # database and the audit log.
    daemon = run_daemon(runs_env.local_root, runs_env.config_path)
    assert daemon.notify == "READY=1", daemon.output()
    run_ids: list[str] = []
    for prompt in ("SYNTHETIC-LIST-FIRST", "SYNTHETIC-LIST-SECOND"):
        created = _create_scratch_run(runs_env, prompt)
        assert created.returncode == 0, _cli_output(created)
        run_ids.append(json.loads(created.stdout)["run_id"])
    first_id, second_id = run_ids
    # The daemon polls the database, so stop it before reading the file tree.
    # One read after that lets SQLite drain the WAL the kill left behind.
    daemon.stop()
    assert _list_runs(runs_env, "--json").returncode == 0
    before = _file_tree_state(runs_env.local_root)

    listed = _list_runs(runs_env, "--json")
    by_state = _list_runs(runs_env, "--state", "completed", "--json")
    other_state = _list_runs(runs_env, "--state", "failed", "--json")
    by_repo = _list_runs(
        runs_env, "--repo", "scratch", "--config", str(runs_env.config_path), "--json"
    )
    as_text = _list_runs(runs_env)

    after = _file_tree_state(runs_env.local_root)
    wal = runs_env.state_dir / "runs.sqlite3-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    sqlite_index = {"state", "state/runs.sqlite3-shm", "state/runs.sqlite3-wal"}
    assert {k: v for k, v in after.items() if k not in sqlite_index} == {
        k: v for k, v in before.items() if k not in sqlite_index
    }
    for result in (listed, by_state, other_state, by_repo, as_text):
        assert result.returncode == 0, _cli_output(result)

    expected = [
        _shown_without_events(runs_env, run_id) for run_id in (second_id, first_id)
    ]
    assert expected[0]["created_at"] > expected[1]["created_at"]

    assert json.loads(listed.stdout) == {"runs": expected}
    assert json.loads(by_state.stdout) == {"runs": expected}
    assert json.loads(other_state.stdout) == {"runs": []}
    assert json.loads(by_repo.stdout) == {"runs": expected}
    assert as_text.stdout.splitlines() == [
        f"{second_id} completed (snapshot=verified)",
        f"{first_id} completed (snapshot=verified)",
    ]


def test_list_on_empty_root_and_refusals_create_no_state(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # A run daemon serving this root would create the state this test
    # checks is absent, so no daemon runs here.
    runs_env = unserved_runs_env
    # Contract: with no database yet, list prints {"runs": []} and creates no
    # state, database, or audit log. An unknown --state is an argparse usage
    # error (exit 2). --repo needs --config, and a slug the config does not
    # approve is refused with repo_not_allowed. None of these write a file.
    before = _file_tree_state(runs_env.local_root)

    empty = _list_runs(runs_env, "--json")
    bad_state = _list_runs(runs_env, "--state", "bogus", "--json")
    forbidden = _list_runs(
        runs_env,
        "--repo",
        "forbidden",
        "--config",
        str(runs_env.config_path),
        "--json",
    )
    no_config = _list_runs(runs_env, "--repo", "scratch", "--json")

    assert empty.returncode == 0, _cli_output(empty)
    assert json.loads(empty.stdout) == {"runs": []}

    assert bad_state.returncode == 2, _cli_output(bad_state)
    assert bad_state.stdout == ""
    assert "invalid choice: 'bogus'" in bad_state.stderr

    assert forbidden.returncode == 1, _cli_output(forbidden)
    assert json.loads(forbidden.stdout).get("error") == "repo_not_allowed"

    assert no_config.returncode == 1, _cli_output(no_config)
    assert json.loads(no_config.stdout).get("error") == "config_required"

    assert _file_tree_state(runs_env.local_root) == before
    _assert_no_run_state(runs_env.local_root)
    assert not (runs_env.local_root / "logs").exists()


def test_list_filters_by_repo_and_state_together(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    runs_env = unserved_runs_env
    # Contract: --repo keeps only that repository's runs, --state keeps only
    # runs in that state, and both together keep only runs that match both.
    # Two configs, each approving one repository, share the local root.
    other_repo = runs_env.local_root / "repos" / "other"
    _seed_scratch_repo(other_repo, ceiling=runs_env.local_root)
    other_config = _write_runs_config(
        runs_env.local_root / "other.toml", {"other": other_repo}
    )
    scratch_args = ("--repo", "scratch", "--config", str(runs_env.config_path))
    other_args = ("--repo", "other", "--config", str(other_config))
    # One daemon serves the root, so its own config approves both
    # repositories, while each create names the config that approves one.
    daemon = run_daemon(
        runs_env.local_root,
        _write_runs_config(
            runs_env.local_root / "daemon.toml",
            {"scratch": runs_env.scratch_repo, "other": other_repo},
        ),
    )
    assert daemon.notify == "READY=1", daemon.output()

    scratch_completed = _create_scratch_run(runs_env, "SYNTHETIC-LIST-SCRATCH")
    other_completed = runs_env.run_cli(
        "run",
        "create",
        *other_args,
        "--agent",
        "codex",
        "--prompt",
        "SYNTHETIC-LIST-OTHER",
        "--wait",
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )
    outside_file = tmp_path.resolve() / "list-outside.txt"
    outside_file.write_text("synthetic outside target\n", encoding="utf-8")
    (runs_env.scratch_repo / "escape-link.txt").symlink_to(outside_file)
    _run_git(
        runs_env.scratch_repo, "add", "escape-link.txt", ceiling=runs_env.local_root
    )
    _run_git(
        runs_env.scratch_repo,
        "commit",
        "--quiet",
        "-m",
        "Seed tracked escaping symlink",
        ceiling=runs_env.local_root,
    )
    scratch_failed = _create_scratch_run(runs_env, "SYNTHETIC-LIST-SCRATCH-FAILED")

    assert scratch_completed.returncode == 0, _cli_output(scratch_completed)
    assert other_completed.returncode == 0, _cli_output(other_completed)
    assert scratch_failed.returncode == 1, _cli_output(scratch_failed)
    s_done, o_done, s_failed = (
        json.loads(result.stdout)["run_id"]
        for result in (scratch_completed, other_completed, scratch_failed)
    )
    entries = {
        run_id: _shown_without_events(runs_env, run_id)
        for run_id in (s_done, o_done, s_failed)
    }
    assert [
        (entries[run_id]["repo"], entries[run_id]["state"])
        for run_id in (s_done, o_done, s_failed)
    ] == [("scratch", "completed"), ("other", "completed"), ("scratch", "failed")]
    assert (
        entries[s_done]["created_at"]
        < entries[o_done]["created_at"]
        < entries[s_failed]["created_at"]
    )

    expected_run_ids = {
        (): [s_failed, o_done, s_done],
        scratch_args: [s_failed, s_done],
        other_args: [o_done],
        ("--state", "completed"): [o_done, s_done],
        ("--state", "failed"): [s_failed],
        (*scratch_args, "--state", "completed"): [s_done],
        (*scratch_args, "--state", "failed"): [s_failed],
        (*other_args, "--state", "completed"): [o_done],
        (*other_args, "--state", "failed"): [],
    }
    for args, run_ids in expected_run_ids.items():
        assert _list_json(runs_env, *args) == {
            "runs": [entries[run_id] for run_id in run_ids]
        }, args


def test_list_on_database_without_tables_lists_nothing(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # A run daemon serving this root would create the state this test
    # checks is absent, so no daemon runs here.
    runs_env = unserved_runs_env
    # Contract: a writer creates the database file before its first schema
    # transaction. If it stops in between, list on that empty file prints no
    # runs, exits 0, and changes no file.
    runs_env.state_dir.mkdir(mode=0o700)
    runs_env.state_dir.chmod(0o700)
    db_path = runs_env.state_dir / "runs.sqlite3"
    db_path.touch(mode=0o600)
    db_path.chmod(0o600)
    before = _file_tree_state(runs_env.local_root)

    as_json = _list_runs(runs_env, "--json")
    as_text = _list_runs(runs_env)

    assert as_json.returncode == 0, _cli_output(as_json)
    assert json.loads(as_json.stdout) == {"runs": []}
    assert as_text.returncode == 0, _cli_output(as_text)
    assert (as_text.stdout, as_text.stderr) == ("", "")
    assert _file_tree_state(runs_env.local_root) == before


@pytest.mark.parametrize(
    ("name", "unsafe"),
    [
        ("runs.sqlite3", "group-readable"),
        ("runs.sqlite3", "symlink"),
        ("runs.sqlite3", "hard-link"),
        ("runs.sqlite3-wal", "group-readable"),
        ("runs.sqlite3-shm", "hard-link"),
        ("runs.sqlite3-journal", "symlink"),
    ],
)
def test_list_refuses_unsafe_database_files_without_printing_runs(
    unserved_runs_env: LocalRunsEnv,
    name: str,
    unsafe: str,
) -> None:
    # A run daemon serving this root would create the state this test
    # checks is absent, so no daemon runs here.
    runs_env = unserved_runs_env
    # Contract: list refuses a database or SQLite sidecar that is not a private
    # single-link regular file. It exits 1, prints no run, and changes no file.
    created = _create_scratch_run(runs_env, "SYNTHETIC-LIST-UNSAFE-STORE")
    assert created.returncode == 0, _cli_output(created)
    run_id = json.loads(created.stdout)["run_id"]
    path = runs_env.state_dir / name
    if not path.exists():
        path.touch(mode=0o600)
        path.chmod(0o600)
    if unsafe == "group-readable":
        path.chmod(0o640)
    elif unsafe == "symlink":
        target = path.with_name(f"{name}-target")
        path.rename(target)
        path.symlink_to(target.name)
    else:
        os.link(path, path.with_name(f"{name}-link"))
    before = _file_tree_state(runs_env.local_root)

    as_json = _list_runs(runs_env, "--json")
    as_text = _list_runs(runs_env)

    assert _file_tree_state(runs_env.local_root) == before
    assert as_json.returncode == 1, _cli_output(as_json)
    payload = json.loads(as_json.stdout)
    # Accepts run_failed until https://github.com/aduthekaddu/romper/issues/44
    # maps these refusals to store_unavailable.
    assert payload.get("error") in {"run_failed", "store_unavailable"}, payload
    assert "runs" not in payload
    assert as_text.returncode == 1, _cli_output(as_text)
    assert as_text.stdout == ""
    for result in (as_json, as_text):
        assert run_id not in result.stdout + result.stderr


TERMINAL_RUN_STATES = frozenset({"completed", "interrupted", "stopped", "failed"})
ACTIVE_RUN_STATES = frozenset({"queued", "starting", "running", "stopping"})


def _is_sha40(value: object) -> bool:
    return isinstance(value, str) and SHA40_RE.fullmatch(value) is not None


def _read_table_rows(db_path: Path, table: str) -> list[dict[str, object]]:
    assert table in {"runs", "turns", "events"}, table
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
    finally:
        conn.close()


def _create_args(runs_env: LocalRunsEnv, prompt: str, *extra: str) -> list[str]:
    return [
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        *extra,
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    ]


def _run_id_args(runs_env: LocalRunsEnv, action: str, run_id: str) -> list[str]:
    return ["run", action, run_id, "--local-root", str(runs_env.local_root), "--json"]


def _cli_payload(
    runs_env: LocalRunsEnv,
    args: list[str],
    *,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    result = runs_env.run_cli(*args, timeout=timeout)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise AssertionError(_cli_output(result)) from None
    assert isinstance(payload, dict), _cli_output(result)
    return result, payload


def _start_background_run(runs_env: LocalRunsEnv, prompt: str, *extra: str) -> str:
    result, payload = _cli_payload(runs_env, _create_args(runs_env, prompt, *extra))
    assert result.returncode == 0, _cli_output(result)
    run_id = payload.get("run_id")
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), payload
    return run_id


def _wait_for_run_state(
    runs_env: LocalRunsEnv,
    run_id: str,
    states: frozenset[str],
    *,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while True:
        result, payload = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
        assert result.returncode == 0, _cli_output(result)
        if payload.get("state") in states:
            return payload
        assert time.monotonic() < deadline, (
            f"run {run_id} stayed {payload.get('state')!r}, expected one of "
            f"{sorted(states)}"
        )
        time.sleep(0.1)


def _wait_for_hold_ready(
    runs_env: LocalRunsEnv,
    run_id: str,
    *,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> dict[str, int]:
    marker = runs_env.state_dir / "runs" / run_id / "worktree"
    marker = marker / FIXTURE_HOLD_READY_MARKER
    deadline = time.monotonic() + timeout
    while True:
        try:
            ready = json.loads(marker.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            ready = None
        if isinstance(ready, dict):
            return {
                "worker_pid": _parse_positive_pid(
                    ready.get("worker_pid"), label="worker"
                ),
                "child_pid": _parse_positive_pid(ready.get("child_pid"), label="child"),
                "pgid": _parse_positive_pid(ready.get("pgid"), label="pgid"),
                "parent_pid": _parse_positive_pid(
                    ready.get("parent_pid"), label="parent"
                ),
            }
        assert time.monotonic() < deadline, f"fixture for {run_id} never held"
        time.sleep(0.05)


def _in_group(pid: int, pgid: int) -> bool:
    try:
        return os.getpgid(pid) == pgid
    except ProcessLookupError:
        return False


def _wait_group_gone(pids: dict[str, int], *, timeout: float = 5.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while True:
        alive = [
            label
            for label in ("worker_pid", "child_pid")
            if _in_group(pids[label], pids["pgid"])
        ]
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(0.05)


def _kill_leftover_group(pids: dict[str, int] | None) -> None:
    if pids is None:
        return
    for label in ("worker_pid", "child_pid"):
        if _in_group(pids[label], pids["pgid"]):
            os.kill(pids[label], signal.SIGKILL)


def _settle_for_cleanup(runs_env: LocalRunsEnv, run_id: str | None) -> None:
    if run_id is None:
        return
    try:
        runs_env.run_cli(*_run_id_args(runs_env, "stop", run_id))
    except subprocess.SubprocessError:
        pass


def test_background_create_completes_and_stop_reports_completed(
    runs_env: LocalRunsEnv,
) -> None:
    run_id = _start_background_run(runs_env, "SYNTHETIC-NATURAL-COMPLETION")

    completed = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
    assert completed.get("state") == "completed", completed
    assert completed.get("snapshot_status") == "verified", completed
    assert _is_sha40(completed.get("revision_sha")), completed
    assert _is_sha40(completed.get("tree_sha")), completed

    stop_result, stop_payload = _cli_payload(
        runs_env, _run_id_args(runs_env, "stop", run_id)
    )
    assert stop_result.returncode == 1, _cli_output(stop_result)
    assert stop_payload.get("error") == "run_already_completed", stop_payload
    assert stop_payload.get("state") == "completed", stop_payload

    _, after = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
    assert after == completed
    _assert_source_repo_unchanged(
        runs_env, expected_head=runs_env.base_sha, expected_entries=["README.md"]
    )


def test_stop_refuses_without_mutation_when_audit_unwritable(
    runs_env: LocalRunsEnv,
) -> None:
    _seed_hold_scratch_repo(runs_env)
    db_path = runs_env.state_dir / "runs.sqlite3"
    run_id: str | None = None
    pids: dict[str, int] | None = None
    real_audit = runs_env.audit_log.with_name("runs-audit.real")
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-AUDIT-REFUSAL")
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))
        before = {
            table: _read_table_rows(db_path, table)
            for table in ("runs", "turns", "events")
        }

        runs_env.audit_log.rename(real_audit)
        runs_env.audit_log.symlink_to(real_audit)
        refused, refused_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        runs_env.audit_log.unlink()
        real_audit.rename(runs_env.audit_log)

        assert refused.returncode == 1, _cli_output(refused)
        assert refused_payload.get("error") == "audit_unavailable", refused_payload
        after = {
            table: _read_table_rows(db_path, table)
            for table in ("runs", "turns", "events")
        }
        assert after == before
        assert _in_group(pids["worker_pid"], pids["pgid"])
        assert _in_group(pids["child_pid"], pids["pgid"])
        _, audit_records = _read_audit_records(runs_env.audit_log)
        assert not any(record.get("action") == "stop" for record in audit_records)

        stopped, stopped_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stopped.returncode == 0, _cli_output(stopped)
        assert stopped_payload.get("state") == "stopped", stopped_payload
    finally:
        if real_audit.exists() and not runs_env.audit_log.exists():
            real_audit.rename(runs_env.audit_log)
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_stop_fails_closed_on_unsafe_worktree_entry(
    runs_env: LocalRunsEnv,
) -> None:
    _seed_hold_scratch_repo(runs_env)
    sentinel = runs_env.local_root / "outside-sentinel.txt"
    sentinel.write_text("OUTSIDE-SENTINEL\n", encoding="utf-8")
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-UNSAFE-AT-STOP")
        pids = _wait_for_hold_ready(runs_env, run_id)
        run_dir = runs_env.state_dir / "runs" / run_id
        (run_dir / "worktree" / "escape-link").symlink_to(sentinel)

        stop_result, stop_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 1, _cli_output(stop_result)
        assert stop_payload.get("error") == "snapshot_unsafe", stop_payload
        assert stop_payload.get("state") == "failed", stop_payload

        _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
        assert shown.get("state") == "failed", shown
        assert shown.get("snapshot_status") == "failed", shown
        assert shown.get("resumable") is False, shown
        assert shown.get("revision_sha") is None, shown
        assert shown.get("tree_sha") is None, shown
        snapshots_git = run_dir / "snapshots.git"
        assert not _ref_exists(runs_env, snapshots_git, "refs/romper/latest")
        objects = _run_git_bytes(
            runs_env.local_root,
            "--git-dir",
            str(snapshots_git),
            "cat-file",
            "--batch-all-objects",
            "--batch",
            ceiling=runs_env.local_root,
        )
        assert b"OUTSIDE-SENTINEL" not in objects
        assert _wait_group_gone(pids) == []
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_stop_unknown_or_invalid_run_id_creates_no_database(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # A run daemon serving this root would create the state this test
    # checks is absent, so no daemon runs here.
    runs_env = unserved_runs_env
    unknown, unknown_payload = _cli_payload(
        runs_env, _run_id_args(runs_env, "stop", "0123456789abcdef")
    )
    assert unknown.returncode == 1, _cli_output(unknown)
    assert unknown_payload.get("error") == "run_not_found", unknown_payload

    invalid, invalid_payload = _cli_payload(
        runs_env, _run_id_args(runs_env, "stop", "../escape")
    )
    assert invalid.returncode == 1, _cli_output(invalid)
    assert invalid_payload.get("error") == "invalid_run_id", invalid_payload

    assert not (runs_env.state_dir / "runs.sqlite3").exists()
    assert not (runs_env.state_dir / "runs").exists()


STUBBORN_HOLD = "stubborn\n"


def test_stop_kills_held_fixture_group_that_ignores_cancel(
    runs_env: LocalRunsEnv,
) -> None:
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-STUBBORN-STOP")
        pids = _wait_for_hold_ready(runs_env, run_id)

        stop_result, stop_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 1, _cli_output(stop_result)
        assert stop_payload.get("error") == "worker_timeout", stop_payload
        assert stop_payload.get("state") == "failed", stop_payload
        assert _wait_group_gone(pids) == [], (
            f"fixture group {pids} survived stop of run {run_id}"
        )
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_wait_timeout_kills_held_fixture_group_that_ignores_cancel(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A in-process --wait path, which B8 deletes: its fixture timeout is
    # 10 s, where the daemon's background timeout is 50 s.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    pids: dict[str, int] | None = None
    try:
        result, payload = _cli_payload(
            runs_env, _create_args(runs_env, "SYNTHETIC-STUBBORN-WAIT", "--wait")
        )
        assert result.returncode == 1, _cli_output(result)
        assert payload.get("error") == "worker_timeout", payload
        run_id = payload.get("run_id")
        assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), payload
        pids = _wait_for_hold_ready(runs_env, run_id, timeout=0.0)
        assert _wait_group_gone(pids) == [], (
            f"fixture group {pids} survived the --wait timeout of run {run_id}"
        )
        _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
        assert shown.get("state") == "failed", shown
    finally:
        _kill_leftover_group(pids)


class _GatePipes:
    def __init__(self) -> None:
        self.ready_r, self.ready_w = os.pipe()
        self.release_r, self.release_w = os.pipe()

    def close_child_ends(self) -> None:
        os.close(self.ready_w)
        os.close(self.release_r)
        self.ready_w = self.release_r = -1

    def wait(self, *, timeout: float = CLI_TIMEOUT_SECONDS) -> str:
        line = _read_pipe_line(self.ready_r, timeout=timeout)
        assert line.endswith("\n"), "gated process exited before its pause point"
        return line.strip()

    def release(self) -> None:
        if self.release_w >= 0:
            _write_pipe_all(self.release_w, b"go\n")
            os.close(self.release_w)
            self.release_w = -1

    def close(self) -> None:
        for name in ("ready_r", "ready_w", "release_r", "release_w"):
            fd = getattr(self, name)
            if fd >= 0:
                os.close(fd)
                setattr(self, name, -1)


def _spawn_gated_cli(
    runs_env: LocalRunsEnv,
    cli_args: list[str],
    *,
    gate: _GatePipes | None = None,
    pause_at: str | None = None,
    owner_gate: _GatePipes | None = None,
    owner_pause_at: str | None = None,
    owner_raise_at: str | None = None,
) -> subprocess.Popen[str]:
    driver = [
        sys.executable,
        "-P",
        str(LAUNCH_GATE_SCRIPT),
        "--romper-bin",
        str(_romper_executable()),
        "--timeout",
        str(CLI_TIMEOUT_SECONDS),
    ]
    pass_fds: list[int] = []
    if gate is not None:
        driver += ["--ready-fd", str(gate.ready_w), "--release-fd", str(gate.release_r)]
        pass_fds += [gate.ready_w, gate.release_r]
    if pause_at is not None:
        driver += ["--pause-at", pause_at]
    if owner_gate is not None:
        driver += [
            "--owner-ready-fd",
            str(owner_gate.ready_w),
            "--owner-release-fd",
            str(owner_gate.release_r),
        ]
        pass_fds += [owner_gate.ready_w, owner_gate.release_r]
    if owner_pause_at is not None:
        driver += ["--owner-pause-at", owner_pause_at]
    if owner_raise_at is not None:
        driver += ["--owner-raise-at", owner_raise_at]
    proc = subprocess.Popen(
        [*driver, "--", *cli_args],
        cwd=runs_env.local_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        pass_fds=tuple(pass_fds),
    )
    for pipes in (gate, owner_gate):
        if pipes is not None:
            pipes.close_child_ends()
    return proc


def _finish_cli(proc: subprocess.Popen[str]) -> subprocess.CompletedProcess[str]:
    stdout, stderr = proc.communicate(timeout=CLI_TIMEOUT_SECONDS)
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _json_payload(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise AssertionError(_cli_output(result)) from None
    assert isinstance(payload, dict), _cli_output(result)
    return payload


def test_owner_sigterm_kills_fixture_group_and_fails_run(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env, STUBBORN_HOLD)
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-OWNER-SIGTERM")
        pids = _wait_for_hold_ready(runs_env, run_id)
        owner_pid = pids["parent_pid"]
        assert os.getpgid(owner_pid) == owner_pid, "owner is not a session leader"
        os.kill(owner_pid, signal.SIGTERM)

        failed = _wait_for_run_state(
            runs_env, run_id, TERMINAL_RUN_STATES, timeout=15.0
        )
        assert failed.get("state") == "failed", failed
        assert failed.get("snapshot_status") == "failed", failed
        assert _wait_group_gone(pids) == [], (
            f"fixture group {pids} survived SIGTERM of owner {owner_pid}"
        )
        stop_result, stop_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 1, _cli_output(stop_result)
        assert stop_payload.get("error") == "owner_terminated", stop_payload
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_owner_unexpected_error_fails_run_and_kills_fixture_group(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    creator = _spawn_gated_cli(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-OWNER-FAULT"),
        owner_raise_at="append-event",
    )
    run_id: str | None = None
    try:
        create_result = _finish_cli(creator)
        assert create_result.returncode == 0, _cli_output(create_result)
        run_id = str(_json_payload(create_result)["run_id"])

        failed = _wait_for_run_state(
            runs_env, run_id, TERMINAL_RUN_STATES, timeout=15.0
        )
        assert failed.get("state") == "failed", failed
        assert failed.get("snapshot_status") == "failed", failed
        stop_result, stop_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 1, _cli_output(stop_result)
        assert stop_payload.get("error") == "run_failed", stop_payload
        ready_marker = (
            runs_env.state_dir
            / "runs"
            / run_id
            / "worktree"
            / FIXTURE_HOLD_READY_MARKER
        )
        if ready_marker.exists():
            pids = _wait_for_hold_ready(runs_env, run_id)
            assert _wait_group_gone(pids) == []
    finally:
        if creator.poll() is None:
            _cleanup_test_popen(creator)
        _settle_for_cleanup(runs_env, run_id)


def test_owner_sigterm_after_settle_keeps_the_verified_snapshot(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    creator = _spawn_gated_cli(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-SIGTERM-AFTER-SETTLE"),
        owner_raise_at="sigterm-after-settle",
    )
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        create_result = _finish_cli(creator)
        assert create_result.returncode == 0, _cli_output(create_result)
        run_id = str(_json_payload(create_result)["run_id"])
        pids = _wait_for_hold_ready(runs_env, run_id)

        stop_result, stopped = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)
        assert stopped.get("state") == "stopped", stopped
        _wait_owner_gone(pids["parent_pid"])

        _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
        assert shown.get("state") == "stopped", shown
        assert shown.get("snapshot_status") == "verified", shown
        snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
        assert _ref_exists(runs_env, snapshots_git, "refs/romper/latest"), (
            f"refs/romper/latest is gone for {shown.get('state')} run {run_id} "
            f"with verified revision {shown.get('revision_sha')}"
        )
        latest = _git_store(
            runs_env, snapshots_git, "rev-parse", "--verify", "refs/romper/latest"
        )
        assert latest.strip() == shown.get("revision_sha"), shown
    finally:
        if creator.poll() is None:
            _cleanup_test_popen(creator)
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_owner_sigterm_before_settle_commit_clears_staged_refs(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    creator = _spawn_gated_cli(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-SIGTERM-AFTER-PUBLISH"),
        owner_raise_at="sigterm-after-publish",
    )
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        create_result = _finish_cli(creator)
        assert create_result.returncode == 0, _cli_output(create_result)
        run_id = str(_json_payload(create_result)["run_id"])
        pids = _wait_for_hold_ready(runs_env, run_id)

        stop_result, stop_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 1, _cli_output(stop_result)
        assert stop_payload.get("error") == "owner_terminated", stop_payload
        _wait_owner_gone(pids["parent_pid"])

        _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
        assert shown.get("state") == "failed", shown
        assert shown.get("snapshot_status") == "failed", shown
        assert shown.get("revision_sha") is None, shown
        snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
        assert not _ref_exists(runs_env, snapshots_git, "refs/romper/latest"), (
            f"refs/romper/latest names an unsettled snapshot of failed run {run_id}"
        )
    finally:
        if creator.poll() is None:
            _cleanup_test_popen(creator)
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def _wait_owner_gone(owner_pid: int, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while _in_group(owner_pid, owner_pid):
        assert time.monotonic() < deadline, f"owner {owner_pid} never exited"
        time.sleep(0.05)


def _paused_run_id(runs_env: LocalRunsEnv) -> str:
    rows = _read_runs_table(runs_env.state_dir / "runs.sqlite3")
    assert len(rows) == 1, rows
    run_id = _row_run_id(rows[0])
    assert isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id), rows
    return run_id


@pytest.mark.parametrize("lock_name", ["launch.lock", "owner.lock"])
def test_stop_lock_probe_never_fails_an_exclusive_lock(
    unserved_runs_env: LocalRunsEnv,
    lock_name: str,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    gate = _GatePipes()
    if lock_name == "launch.lock":
        hooks: dict[str, object] = {"gate": gate, "pause_at": "exclusive-lock"}
    else:
        hooks = {"owner_gate": gate, "owner_pause_at": "exclusive-lock"}
    creator = _spawn_gated_cli(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-LOCK-PROBE"),
        **hooks,  # type: ignore[arg-type]
    )
    run_id: str | None = None
    probe_fd = -1
    try:
        gate.wait()
        run_id = _paused_run_id(runs_env)
        lock_path = runs_env.state_dir / "runs" / run_id / lock_name
        # Probe the way stop inspects a lock: open it and take a shared lock.
        try:
            probe_fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            probe_fd = -1
        if probe_fd >= 0:
            fcntl.flock(probe_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        gate.release()
        time.sleep(0.3)
        if probe_fd >= 0:
            os.close(probe_fd)
            probe_fd = -1

        create_result = _finish_cli(creator)
        assert create_result.returncode == 0, _cli_output(create_result)
        assert _json_payload(create_result).get("run_id") == run_id
        settled = _wait_for_run_state(runs_env, run_id, TERMINAL_RUN_STATES)
        assert settled.get("state") == "completed", settled
    finally:
        if probe_fd >= 0:
            os.close(probe_fd)
        gate.close()
        if creator.poll() is None:
            _cleanup_test_popen(creator)


def test_stop_waits_for_owner_that_starts_between_probe_and_row_read(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    launch_gate, owner_gate, stop_gate = _GatePipes(), _GatePipes(), _GatePipes()
    creator = _spawn_gated_cli(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-STOP-STALE-PROBE"),
        gate=launch_gate,
        pause_at="owner-launch",
        owner_gate=owner_gate,
        owner_pause_at="owner-running",
    )
    stopper: subprocess.Popen[str] | None = None
    run_id: str | None = None
    try:
        run_id = launch_gate.wait()
        stopper = _spawn_gated_cli(
            runs_env,
            _run_id_args(runs_env, "stop", run_id),
            gate=stop_gate,
            pause_at="stop-row-read",
        )
        stop_gate.wait()
        launch_gate.release()
        owner_gate.wait()
        stop_gate.release()
        try:
            stopper.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        assert stopper.poll() is None, (
            "stop gave up on a run whose owner started after its lock probe:\n"
            f"{_cli_output(_finish_cli(stopper))}"
        )
        owner_gate.release()

        stop_result = _finish_cli(stopper)
        assert stop_result.returncode == 0, _cli_output(stop_result)
        stop_payload = _json_payload(stop_result)
        assert stop_payload.get("state") == "stopped", stop_payload
        assert stop_payload.get("snapshot_status") == "verified", stop_payload
        create_result = _finish_cli(creator)
        assert create_result.returncode == 0, _cli_output(create_result)
    finally:
        for pipes in (launch_gate, owner_gate, stop_gate):
            pipes.close()
        for proc in (creator, stopper):
            if proc is not None and proc.poll() is None:
                _cleanup_test_popen(proc)
        _settle_for_cleanup(runs_env, run_id)


def _spawn_cli(runs_env: LocalRunsEnv, cli_args: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [str(_romper_executable()), *cli_args],
        cwd=runs_env.local_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def test_stop_waits_through_a_slow_create_preflight(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    gate = _GatePipes()
    creator = _spawn_gated_cli(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-SLOW-PREFLIGHT"),
        gate=gate,
        pause_at="validate-base-tree",
    )
    stopper: subprocess.Popen[str] | None = None
    run_id: str | None = None
    try:
        gate.wait()
        run_id = _paused_run_id(runs_env)
        stopper = _spawn_cli(runs_env, _run_id_args(runs_env, "stop", run_id))
        # Longer than stop's 3 s grace for a run with no launch lock yet.
        try:
            stopper.wait(timeout=4.0)
        except subprocess.TimeoutExpired:
            pass
        assert stopper.poll() is None, (
            "stop gave up while create was still in its preflight:\n"
            f"{_cli_output(_finish_cli(stopper))}"
        )
        gate.release()

        stop_result = _finish_cli(stopper)
        assert stop_result.returncode == 0, _cli_output(stop_result)
        assert _json_payload(stop_result).get("state") == "stopped"
        create_result = _finish_cli(creator)
        assert create_result.returncode == 0, _cli_output(create_result)
    finally:
        gate.close()
        for proc in (creator, stopper):
            if proc is not None and proc.poll() is None:
                _cleanup_test_popen(proc)
        _settle_for_cleanup(runs_env, run_id)


def test_background_replay_returns_the_existing_run_and_state(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    prompt = "SYNTHETIC-BACKGROUND-REPLAY"
    key_args = ("--idempotency-key", "replay-key-1")
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, prompt, *key_args)
        pids = _wait_for_hold_ready(runs_env, run_id)
        _wait_for_run_state(runs_env, run_id, frozenset({"running"}))

        replay, replay_payload = _cli_payload(
            runs_env, _create_args(runs_env, prompt, *key_args)
        )
        assert replay.returncode == 0, _cli_output(replay)
        assert replay_payload.get("run_id") == run_id, replay_payload
        assert replay_payload.get("state") == "running", replay_payload
        assert "--wait" not in replay.stdout + replay.stderr

        wait_replay, wait_payload = _cli_payload(
            runs_env, _create_args(runs_env, prompt, *key_args, "--wait")
        )
        assert wait_replay.returncode == 1, _cli_output(wait_replay)
        assert wait_payload.get("error") == "run_in_progress", wait_payload
        assert wait_payload.get("run_id") == run_id, wait_payload

        stop_result, stopped = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)

        settled, settled_payload = _cli_payload(
            runs_env, _create_args(runs_env, prompt, *key_args)
        )
        assert settled.returncode == 0, _cli_output(settled)
        assert settled_payload == stopped
        assert "--wait" not in settled.stdout + settled.stderr

        wait_settled, wait_settled_payload = _cli_payload(
            runs_env, _create_args(runs_env, prompt, *key_args, "--wait")
        )
        assert wait_settled.returncode == 1, _cli_output(wait_settled)
        assert wait_settled_payload.get("error") == "run_stopped", wait_settled_payload

        assert len(_read_runs_table(runs_env.state_dir / "runs.sqlite3")) == 1
        assert [path.name for path in (runs_env.state_dir / "runs").iterdir()] == [
            run_id
        ]
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)


def test_completed_replay_ignores_the_claiming_mode(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    background_args = ("--idempotency-key", "claimed-in-background")
    background_id = _start_background_run(
        runs_env, "SYNTHETIC-CROSS-MODE-A", *background_args
    )
    background_run = _wait_for_run_state(runs_env, background_id, TERMINAL_RUN_STATES)
    assert background_run.get("state") == "completed", background_run
    waited, waited_payload = _cli_payload(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-CROSS-MODE-A", *background_args, "--wait"),
    )
    assert waited.returncode == 0, _cli_output(waited)
    assert waited_payload.get("run_id") == background_id, waited_payload
    assert waited_payload.get("revision_sha") == background_run.get("revision_sha")

    foreground_args = ("--idempotency-key", "claimed-with-wait", "--wait")
    claimed, claimed_payload = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-CROSS-MODE-B", *foreground_args)
    )
    assert claimed.returncode == 0, _cli_output(claimed)
    replayed, replayed_payload = _cli_payload(
        runs_env,
        _create_args(runs_env, "SYNTHETIC-CROSS-MODE-B", *foreground_args[:2]),
    )
    assert replayed.returncode == 0, _cli_output(replayed)
    assert replayed_payload == claimed_payload

    assert len(_read_runs_table(runs_env.state_dir / "runs.sqlite3")) == 2


def test_stop_refuses_an_active_run_stored_before_execution_mode(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # The 3A per-run owner path, which B8 deletes. No daemon serves this
    # root, so create takes that path.
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    db_path = runs_env.state_dir / "runs.sqlite3"
    creator = _spawn_cli(
        runs_env, _create_args(runs_env, "SYNTHETIC-LEGACY-FOREGROUND", "--wait")
    )
    pids: dict[str, int] | None = None
    try:
        deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        while not _has_runs_table(db_path) or not _read_runs_table(db_path):
            assert creator.poll() is None, _cli_output(_finish_cli(creator))
            assert time.monotonic() < deadline, "create --wait stored no run"
            time.sleep(0.05)
        run_id = _paused_run_id(runs_env)
        pids = _wait_for_hold_ready(runs_env, run_id)

        # Runs written before #39 had no execution_mode column and were all
        # foreground --wait runs.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("ALTER TABLE runs DROP COLUMN execution_mode")
            conn.commit()
        finally:
            conn.close()

        stop_result, stop_payload = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 1, _cli_output(stop_result)
        assert stop_payload.get("error") == "stop_unsupported", stop_payload
        rows = _read_runs_table(db_path)
        assert [row["state"] for row in rows] == ["running"], rows
    finally:
        if creator.poll() is None:
            _cleanup_test_popen(creator)
        _kill_leftover_group(pids)


def test_stop_audit_record_names_the_run_repo(runs_env: LocalRunsEnv) -> None:
    _seed_hold_scratch_repo(runs_env)
    run_id: str | None = None
    pids: dict[str, int] | None = None
    try:
        run_id = _start_background_run(runs_env, "SYNTHETIC-STOP-AUDIT-REPO")
        pids = _wait_for_hold_ready(runs_env, run_id)
        stop_result, stopped = _cli_payload(
            runs_env, _run_id_args(runs_env, "stop", run_id)
        )
        assert stop_result.returncode == 0, _cli_output(stop_result)

        _, records = _read_audit_records(runs_env.audit_log)
        stop_records = [record for record in records if record.get("action") == "stop"]
        assert len(stop_records) == 1, records
        assert stop_records[0].get("run_id") == run_id, stop_records
        assert stop_records[0].get("repo") == "scratch", stop_records
        assert _parse_utc(stop_records[0].get("time")) <= _parse_utc(
            stopped.get("finished_at")
        )
    finally:
        _settle_for_cleanup(runs_env, run_id)
        _kill_leftover_group(pids)

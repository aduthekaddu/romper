import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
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
    )


def _seed_scratch_repo(repo_dir: Path, *, ceiling: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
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
def runs_env(tmp_path: Path) -> LocalRunsEnv:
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


def test_create_rejects_unapproved_repo(runs_env: LocalRunsEnv) -> None:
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
    runs_env: LocalRunsEnv,
    tmp_path: Path,
) -> None:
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

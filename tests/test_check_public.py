import os
import subprocess
from pathlib import Path

CHECK_PUBLIC = Path(__file__).resolve().parent.parent / "scripts" / "check-public.sh"
NOREPLY = "1+dev@users.noreply.github.com"
PERSONAL = "alice@company" + ".io"
GITHUB_COMMITTER = "noreply@github.com"
MERGED = "a" * 40

FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
case "$1 $2" in
  "repo view") echo owner/repo ;;
  "api --paginate") printf '%s\\n' "$FAKE_MERGED" ;;
  "api repos/owner/repo/commits/"*)
    if [[ -z ${FAKE_IDENTITY-} ]]; then
      echo "gh: Not Found (HTTP 404)" >&2
      exit 1
    fi
    printf '%s\\n' "$FAKE_IDENTITY"
    ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""


def run_gate(tmp_path: Path, identity: str = "", purged: bool = False):
    repo = tmp_path / "repo"
    repo.mkdir()
    identity_flags = ["-c", "user.name=dev", "-c", f"user.email={NOREPLY}"]
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
    subprocess.run(
        ["git", *identity_flags, "commit", "--quiet", "--allow-empty", "-m", "One"],
        cwd=repo,
        check=True,
    )
    if purged:
        (repo / "scripts").mkdir()
        (repo / "scripts" / "purged-commits.txt").write_text(f"{MERGED}\n")
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    env = {
        **os.environ,
        "ROMPER_GH": str(fake_gh),
        "FAKE_MERGED": MERGED,
        "FAKE_IDENTITY": identity,
    }
    return subprocess.run(
        ["bash", str(CHECK_PUBLIC)],
        cwd=repo,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def test_noreply_commits_and_merge_commits_pass(tmp_path):
    result = run_gate(tmp_path, identity=f"{NOREPLY}\t{GITHUB_COMMITTER}")
    assert result.returncode == 0, result.stderr


def test_readable_merge_commit_with_personal_email_fails_even_if_listed(tmp_path):
    result = run_gate(tmp_path, identity=f"{PERSONAL}\t{GITHUB_COMMITTER}", purged=True)
    assert result.returncode == 1
    assert f"github:{MERGED[:7]}" in result.stderr


def test_unreadable_merge_commit_fails_unless_listed(tmp_path):
    result = run_gate(tmp_path)
    assert result.returncode == 1
    assert "Could not read merge commit" in result.stderr


def test_unreadable_listed_merge_commit_passes(tmp_path):
    result = run_gate(tmp_path, purged=True)
    assert result.returncode == 0, result.stderr

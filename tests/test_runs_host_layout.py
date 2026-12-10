"""The host run layout: traverse-only run directories, and the repository rule.

Host mode needs root and the host's own paths, so Tier 1 reaches it the only
way it can: `RunsLayout.host(root=..., trusted_uid=..., run_user=...)` built in
process on a temporary root, with this test user standing in for both the
trusted owner and the run account. No CLI flag and no environment variable can
do this, and nothing here touches /etc/romper or /var/lib/romper. The real
modes are read back on the host at B16.
"""

import json
import os
import pwd
import secrets
import stat
from pathlib import Path

import pytest
from test_runs_core_e2e import _seed_scratch_repo

from romper.runs import RepoConfig, RunError, driver, load_host_config
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.layout import HOME, SNAPSHOTS, WORKTREE, RunsLayout
from romper.runs.store import RunStore
from romper.runs.worktree import prepare_run_workspace, resolve_source_repo

RUN_USER = pwd.getpwuid(os.getuid()).pw_name
RUN_GID = pwd.getpwuid(os.getuid()).pw_gid
TRUSTED_UID = os.getuid()
# Where the host keeps runs, relative to the layout's root.
HOST_RUNS_PARTS = ("var", "lib", "romper", "runs")
RUNS_DIR_MODE = 0o710
BASE_REF = "refs/heads/main"


def _mkdir(path: Path, mode: int) -> Path:
    path.mkdir(mode=mode, exist_ok=True)
    path.chmod(mode)
    return path


def _host_root(tmp_path: Path) -> Path:
    """A root laid out the way B16 leaves a host: the runs directory is
    root-owned, group `romper-run`, mode 0710, and nothing above it is
    writable by group or others."""
    root = _mkdir(tmp_path.resolve() / "host", 0o755)
    current = root
    for part in HOST_RUNS_PARTS:
        current = _mkdir(current / part, 0o755)
    current.chmod(RUNS_DIR_MODE)
    os.chown(current, TRUSTED_UID, RUN_GID)
    return root


def _runs_dir(root: Path) -> Path:
    return root.joinpath(*HOST_RUNS_PARTS)


def _host_layout(root: Path, **changes: object) -> RunsLayout:
    arguments: dict[str, object] = {
        "root": root,
        "trusted_uid": TRUSTED_UID,
        "run_user": RUN_USER,
    }
    arguments.update(changes)
    return RunsLayout.host(**arguments)  # type: ignore[arg-type]


def _owner_and_mode(path: Path) -> tuple[int, int, int]:
    info = path.lstat()
    return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))


def _tree(root: Path) -> dict[str, tuple[int, int, int]]:
    return {
        str(path.relative_to(root)): _owner_and_mode(path)
        for path in sorted(root.rglob("*"))
    }


def _seeded_repo(root: Path) -> tuple[Path, str]:
    """An approved repository under the root, with ancestors a host would
    accept."""
    repos = _mkdir(_mkdir(root / "srv", 0o755) / "repos", 0o755)
    repo = repos / "scratch"
    base_sha = _seed_scratch_repo(repo, ceiling=root)
    return repo, base_sha


def test_host_layout_accepts_traverse_only_runs_dir(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    run_id = "hostlayout1"
    run_dir_fd: int | None = None
    # The run daemon's unit sets UMask=0077, so a run directory only gets the
    # group search bit if the layout sets the mode itself.
    previous_umask = os.umask(0o077)
    try:
        assert layout.database == _runs_dir(root) / "runs.sqlite3"
        assert layout.run_dir(run_id) == _runs_dir(root) / run_id
        assert layout.worker_uid == pwd.getpwnam(RUN_USER).pw_uid

        run_dir_fd = layout.open_run_dir(run_id, create=True)
        run_dir = layout.run_dir(run_id)
        assert _owner_and_mode(run_dir) == (TRUSTED_UID, RUN_GID, RUNS_DIR_MODE)

        # The run's own directories, built by the real workspace code on this
        # layout: only worktree and home are ever mounted into a sandbox, and
        # the launch hands those two to the run account.
        src_git_dir, resolved_sha = resolve_source_repo(layout, repo, BASE_REF)
        assert resolved_sha == base_sha
        prepare_run_workspace(
            run_dir_fd, run_dir, src_git_dir, BASE_REF, base_sha, layout
        )
        assert {
            name: _owner_and_mode(run_dir / name)[2]
            for name in (SNAPSHOTS, WORKTREE, HOME)
        } == {SNAPSHOTS: 0o700, WORKTREE: 0o700, HOME: 0o700}

        # A host snapshot reads the checkout through the sandbox as the run
        # account (B19), which needs root and a loaded AppArmor profile, so
        # Tier 1 stops here: the host proof reads the snapshot back instead.
        layout.give_worker_dirs(run_dir_fd, run_dir)
        assert {_owner_and_mode(run_dir / name)[:2] for name in (WORKTREE, HOME)} == {
            (layout.worker_uid, RUN_GID)
        }
    finally:
        os.umask(previous_umask)
        if run_dir_fd is not None:
            os.close(run_dir_fd)
        layout.close()


@pytest.mark.parametrize(
    "label",
    ["0700", "0750", "0711", "0770", "another owner", "another group", "a symlink"],
)
def test_host_layout_refuses_runs_dir_with_wrong_mode_owner_or_link(
    tmp_path: Path, label: str
) -> None:
    root = _host_root(tmp_path)
    runs = _runs_dir(root)
    changes: dict[str, object] = {}
    if label.startswith("0"):
        runs.chmod(int(label, 8))
    elif label == "another owner":
        changes["trusted_uid"] = TRUSTED_UID + 1
    elif label == "another group":
        others = [gid for gid in os.getgroups() if gid != RUN_GID]
        assert others, "this test user needs a second group"
        os.chown(runs, TRUSTED_UID, others[0])
        runs.chmod(RUNS_DIR_MODE)
    else:
        elsewhere = _mkdir(root / "elsewhere", 0o755)
        elsewhere.chmod(RUNS_DIR_MODE)
        runs.rmdir()
        runs.symlink_to(elsewhere)

    before = _tree(root)
    with pytest.raises(RunError) as refusal:
        _host_layout(root, **changes).close()

    assert refusal.value.code == "store_unavailable", refusal.value.message
    # A refusal names the first directory that broke a rule. With another
    # trusted owner that is the root itself, which no layout may trust.
    expected_parts = (
        (str(root), f"uid {TRUSTED_UID + 1}")
        if label == "another owner"
        else (str(runs), RUN_USER, oct(RUNS_DIR_MODE))
    )
    for expected in expected_parts:
        assert expected in refusal.value.message
    assert _tree(root) == before, "a refused host layout changed the root"


def test_host_layout_reports_missing_run_account(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    missing = f"romper-run-absent-{secrets.token_hex(6)}"
    before = _tree(root)

    with pytest.raises(RunError) as refusal:
        _host_layout(root, run_user=missing).close()

    assert refusal.value.code == "sandbox_unavailable", refusal.value.message
    assert missing in refusal.value.message
    assert _tree(root) == before


def _host_logs_dir(root: Path, *, log_mode: int) -> Path:
    """The audit directory as a host has it: `/var/log` belongs to the
    distribution, which gives its own log group write permission there, and
    `/var/log/romper` is root-owned and private."""
    logs = _mkdir(
        _mkdir(_mkdir(root / "var", 0o755) / "log", log_mode) / "romper", 0o700
    )
    logs.parent.chmod(log_mode)
    return logs


def test_host_audit_log_writes_under_a_group_writable_log_dir(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    logs = _host_logs_dir(root, log_mode=0o775)
    layout = _host_layout(root)
    try:
        RunsAudit(layout).record_stop(run_id="hostaudit1", repo="scratch")
    finally:
        layout.close()

    audit = logs / "runs-audit.jsonl"
    assert _owner_and_mode(audit) == (TRUSTED_UID, RUN_GID, 0o600)
    record = json.loads(audit.read_text(encoding="utf-8").splitlines()[-1])
    assert (record["action"], record["run_id"]) == ("stop", "hostaudit1")


@pytest.mark.parametrize("label", ["audit dir is group readable", "another owner"])
def test_host_audit_log_refuses_an_audit_dir_others_may_reach(
    tmp_path: Path, label: str
) -> None:
    root = _host_root(tmp_path)
    logs = _host_logs_dir(root, log_mode=0o775)
    if label == "another owner":
        changes: dict[str, object] = {"trusted_uid": TRUSTED_UID + 1}
    else:
        changes = {}
        logs.chmod(0o750)

    before = _tree(root)
    with pytest.raises((RunError, OSError)):
        layout = _host_layout(root, **changes)
        try:
            RunsAudit(layout).record_stop(run_id="hostaudit2", repo="scratch")
        finally:
            layout.close()

    assert _tree(root) == before, "a refused audit write changed the root"


def _write_host_settings(root: Path, repo_path: str) -> None:
    etc = _mkdir(_mkdir(root / "etc", 0o755) / "romper", 0o755)
    settings = etc / "romper.toml"
    settings.write_text(
        '[access]\nhostname = "romper.example.com"\n'
        f'[runs.repos.scratch]\npath = "{repo_path}"\nbase_ref = "{BASE_REF}"\n',
        encoding="utf-8",
    )
    settings.chmod(0o600)


def test_host_repo_rule_refuses_writable_or_linked_ancestors(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    srv = _mkdir(root / "srv", 0o755)
    repos = _mkdir(srv / "repos", 0o755)
    mirror = _mkdir(repos / "scratch.git", 0o755)

    # Control: every directory from the root down to the mirror is owned by
    # the trusted user, is no symlink, and is writable by nobody else.
    _write_host_settings(root, str(mirror))
    layout = _host_layout(root)
    try:
        assert load_host_config(layout).repos["scratch"].path == mirror
    finally:
        layout.close()

    outcomes: dict[str, dict[str, object]] = {}
    expectations: dict[str, dict[str, object]] = {}
    cases: list[tuple[str, Path]] = [
        ("group write on srv", srv),
        ("other write on repos", repos),
        ("repos is a symlink", repos),
        ("outside the root", root),
    ]
    for label, named in cases:
        if label == "group write on srv":
            srv.chmod(0o775)
        elif label == "other write on repos":
            repos.chmod(0o757)
        elif label == "repos is a symlink":
            real = srv / "repos-real"
            repos.rename(real)
            repos.symlink_to(real)
        else:
            _write_host_settings(root, str(tmp_path.resolve() / "outside.git"))

        layout = _host_layout(root)
        try:
            load_host_config(layout)
        except RunError as error:
            outcomes[label] = {
                "code": error.code,
                "names the directory": str(named) in error.message,
            }
        else:
            outcomes[label] = {"code": None, "names the directory": False}
        finally:
            layout.close()
        expectations[label] = {"code": "invalid_repo", "names the directory": True}
        if label == "group write on srv":
            srv.chmod(0o755)
        elif label == "other write on repos":
            repos.chmod(0o755)

    assert outcomes == expectations


def test_host_placeholder_launcher_fails_run_before_workspace(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    layout = _host_layout(root)
    try:
        runs = RunStore(layout)
        # No daemon runs here, so this test builds the store the way one does.
        runs.prepare_store()
        run_id = "hostplaceholder1"
        runs.create_run(
            run_id=run_id,
            repo="scratch",
            agent="codex",
            worktree=str(layout.run_dir(run_id) / WORKTREE),
            base_sha=base_sha,
            created_at="2026-01-01T00:00:00+00:00",
            prompt_digest=digest_text("SYNTHETIC-HOST-PLACEHOLDER"),
        )
        claim = runs.claim_run(run_id)
        assert claim is not None

        driver.drive_claimed_run(
            layout,
            RepoConfig(slug="scratch", path=repo, base_ref=BASE_REF),
            claim,
        )

        run = runs.show_run(run_id)
        finished = [
            event
            for event in runs.events_page(run_id, after_seq=0, limit=100)["events"]
            if event["type"] == "run.finished"
        ]
        assert (run["state"], run["snapshot_status"], run["resumable"]) == (
            "failed",
            "failed",
            False,
        )
        assert [event["payload"]["reason"] for event in finished] == [
            "sandbox_unavailable"
        ]
        # The refusal comes before anything is materialized, so the run has no
        # directory at all, let alone a worktree or a snapshot store.
        assert not layout.run_dir(run_id).exists()
        assert [path.name for path in _runs_dir(root).iterdir() if path.is_dir()] == []
    finally:
        layout.close()

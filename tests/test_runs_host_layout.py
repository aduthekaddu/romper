"""The host run layout: traverse-only run directories, and the repository rule.

Host mode needs root and the host's own paths, so Tier 1 reaches it the only
way it can: `RunsLayout.host(root=..., trusted_uid=..., run_user=...)` built in
process on a temporary root, with this test user standing in for both the
trusted owner and the run account. No CLI flag and no environment variable can
do this, and nothing here touches /etc/romper or /var/lib/romper. The real
modes are read back on the host at B16.
"""

import fcntl
import json
import os
import pwd
import secrets
import signal
import stat
from pathlib import Path

import pytest
from _runs_egress_stubs import HostEgress
from test_runs_core_e2e import _seed_scratch_repo

from romper.runs import (
    LOCAL_CLI,
    RepoConfig,
    RunError,
    RunsConfig,
    driver,
    load_host_config,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.layout import HOME, SNAPSHOTS, WORKTREE, RunsLayout
from romper.runs.store import RunStore
from romper.runs.worktree import prepare_run_workspace, resolve_source_repo

RUN_USER = pwd.getpwuid(os.getuid()).pw_name
RUN_GID = pwd.getpwuid(os.getuid()).pw_gid
TRUSTED_UID = os.getuid()
# Where the host keeps runs, relative to the layout's root.
HOST_RUNS_PARTS = ("var", "lib", "romper", "runs")
# Where B17 installs the sandbox copy, relative to the same root.
SANDBOX_PARTS = ("opt", "romper", "libexec", "romper-run-bwrap")
RUNS_DIR_MODE = 0o710
BASE_REF = "refs/heads/main"


def _mkdir(path: Path, mode: int) -> Path:
    path.mkdir(mode=mode, exist_ok=True)
    path.chmod(mode)
    return path


def _host_root(tmp_path: Path) -> Path:
    """A root laid out the way setup leaves a host: the runs directory is
    root-owned, group `romper-run`, mode 0710, nothing above it is writable by
    group or others, and the worker egress plan the firewall loaded is the one
    this host has."""
    root = _mkdir(tmp_path.resolve() / "host", 0o755)
    current = root
    for part in HOST_RUNS_PARTS:
        current = _mkdir(current / part, 0o755)
    current.chmod(RUNS_DIR_MODE)
    os.chown(current, TRUSTED_UID, RUN_GID)
    _host_egress(root)
    # The cgroup v2 slice every host has, which says what still runs.
    system = root.joinpath("sys", "fs", "cgroup", "system.slice")
    system.mkdir(parents=True)
    (system / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    return root


def _host_egress(root: Path) -> HostEgress:
    """This host's egress answers, with the plan it has now loaded: a host
    whose firewall step has run. Writing them again changes nothing, so a test
    that has only the root reads them back with this."""
    egress = HostEgress(root)
    egress.loads_the_plan()
    return egress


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


def _account_with_another_group() -> str:
    """One account on this machine, neither root nor this test user, whose
    primary group is not the test user's.

    Only root may give a directory away to a group it is not in, so a test
    that runs as an ordinary user cannot put the wrong group on the runs
    directory. It asks for a run account whose group is the wrong one instead,
    which drives the same comparison from the other side (A7).
    """
    accounts = sorted(pwd.getpwall(), key=lambda account: account.pw_name != "nobody")
    for account in accounts:
        if account.pw_uid and account.pw_gid and account.pw_gid != RUN_GID:
            return account.pw_name
    pytest.skip("this machine has no second account with its own group")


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
    account = RUN_USER
    if label.startswith("0"):
        runs.chmod(int(label, 8))
    elif label == "another owner":
        changes["trusted_uid"] = TRUSTED_UID + 1
    elif label == "another group":
        account = _account_with_another_group()
        changes["run_user"] = account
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
        else (str(runs), account, oct(RUNS_DIR_MODE))
    )
    for expected in expected_parts:
        assert expected in refusal.value.message
    assert _tree(root) == before, "a refused host layout changed the root"


def test_host_layout_refuses_a_run_account_that_is_root(tmp_path: Path) -> None:
    """A run account with uid 0 or gid 0 would run every worker with the
    trusted user's own power, inside the sandbox and out of it."""
    root = _host_root(tmp_path)
    before = _tree(root)

    with pytest.raises(RunError) as refusal:
        _host_layout(root, run_user="root").close()

    assert refusal.value.code == "sandbox_unavailable", refusal.value.message
    assert "root" in refusal.value.message
    assert _tree(root) == before


def test_host_layout_reports_missing_run_account(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    missing = f"romper-run-absent-{secrets.token_hex(6)}"
    before = _tree(root)

    with pytest.raises(RunError) as refusal:
        _host_layout(root, run_user=missing).close()

    assert refusal.value.code == "sandbox_unavailable", refusal.value.message
    assert missing in refusal.value.message
    assert _tree(root) == before


def _prepared_run(layout: RunsLayout, root: Path, run_id: str) -> tuple[int, Path]:
    """One run directory with the workspace root builds before a handover."""
    repo, base_sha = _seeded_repo(root)
    run_dir_fd = layout.open_run_dir(run_id, create=True)
    try:
        run_dir = layout.run_dir(run_id)
        src_git_dir, _ = resolve_source_repo(layout, repo, BASE_REF)
        prepare_run_workspace(
            run_dir_fd, run_dir, src_git_dir, BASE_REF, base_sha, layout
        )
        return run_dir_fd, run_dir
    except BaseException:
        os.close(run_dir_fd)
        raise


def test_host_handover_gives_each_directory_away_after_its_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everything inside a worker directory belongs to the run account before
    the directory that holds it does.

    While a directory is still the trusted user's, no process of the run
    account can enter it, so none can plant a hard link there for the walk
    below to give away. The order is what makes that true, and only the order
    of the calls can show it: on a Tier 1 host the two accounts are one.
    """
    root = _host_root(tmp_path)
    layout = _host_layout(root)
    given: list[tuple[str, int]] = []
    real_chown, real_fchown = os.chown, os.fchown

    def chown_spy(name, uid, gid, *, dir_fd=None, follow_symlinks=True):  # type: ignore[no-untyped-def]
        assert dir_fd is not None, "an entry is only ever given away by its holder"
        given.append(("entry", os.fstat(dir_fd).st_ino))
        return real_chown(
            name, uid, gid, dir_fd=dir_fd, follow_symlinks=follow_symlinks
        )

    def fchown_spy(fd, uid, gid):  # type: ignore[no-untyped-def]
        given.append(("directory", os.fstat(fd).st_ino))
        return real_fchown(fd, uid, gid)

    run_dir_fd: int | None = None
    try:
        run_dir_fd, run_dir = _prepared_run(layout, root, "hostgive1")
        monkeypatch.setattr(os, "chown", chown_spy)
        monkeypatch.setattr(os, "fchown", fchown_spy)
        layout.give_worker_dirs(run_dir_fd, run_dir)
        monkeypatch.undo()

        entries = [inode for kind, inode in given if kind == "entry"]
        assert entries, "the checkout has files, so the handover must reach them"
        for position, (kind, inode) in enumerate(given):
            if kind != "entry":
                continue
            assert ("directory", inode) in given[position:], (
                f"the directory holding entry {position} was given away first"
            )
    finally:
        monkeypatch.undo()
        if run_dir_fd is not None:
            os.close(run_dir_fd)
        layout.close()


def test_host_handover_refuses_a_hard_link_inside_the_worker_dirs(
    tmp_path: Path,
) -> None:
    """A second name for a file outside the run is never given away. Only root
    has written these directories, so a hard link is something a process of the
    run account planted, and chowning it would hand over the file it names."""
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"SYNTHETIC-HANDOVER-OUTSIDE\n")
    root = _host_root(tmp_path)
    layout = _host_layout(root)
    run_dir_fd: int | None = None
    try:
        run_dir_fd, run_dir = _prepared_run(layout, root, "hostgive2")
        os.link(outside, run_dir / WORKTREE / "planted.txt")

        with pytest.raises(RunError) as refusal:
            layout.give_worker_dirs(run_dir_fd, run_dir)

        assert refusal.value.code == "store_unavailable", refusal.value.message
        assert "planted.txt" in refusal.value.message
        assert outside.stat().st_nlink == 2, "the planted name is still there"
    finally:
        if run_dir_fd is not None:
            os.close(run_dir_fd)
        layout.close()


def test_host_worker_lock_cannot_be_written_through_its_descriptor(
    tmp_path: Path,
) -> None:
    """A worker inherits this descriptor so the lock stays taken while any of
    its processes can still write to the run. It carries nothing else: the
    lock file is root's, and the worker cannot put a byte in it (D8)."""
    root = _host_root(tmp_path)
    layout = _host_layout(root)
    run_dir_fd: int | None = None
    lock_fd: int | None = None
    try:
        run_dir_fd = layout.open_run_dir("hostlock1", create=True)
        lock_fd = layout.open_worker_lock(run_dir_fd, create=True)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with pytest.raises(OSError):
            os.write(lock_fd, b"SYNTHETIC-WORKER-LOCK-WRITE\n")

        lock = layout.run_dir("hostlock1") / "worker.lock"
        assert lock.read_bytes() == b""
        assert _owner_and_mode(lock)[0] == TRUSTED_UID
        assert _owner_and_mode(lock)[2] == 0o600
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if run_dir_fd is not None:
            os.close(run_dir_fd)
        layout.close()


@pytest.mark.parametrize("label", ["below the runs dir", "outside the runs dir"])
def test_host_layout_refuses_a_run_dir_path_that_is_not_the_run_s_own(
    tmp_path: Path, label: str
) -> None:
    """A descriptor is proof only together with the path it is supposed to be.
    Another path that ends in the same run id names a directory the trusted
    user's git commands must never be pointed at."""
    root = _host_root(tmp_path)
    layout = _host_layout(root)
    run_id = "hostverify1"
    run_dir_fd: int | None = None
    try:
        run_dir_fd = layout.open_run_dir(run_id, create=True)
        layout.verify_run_dir(run_dir_fd, layout.run_dir(run_id))

        elsewhere = (
            _runs_dir(root) / "extra" / run_id
            if label == "below the runs dir"
            else root / "srv" / run_id
        )
        with pytest.raises(RunError) as refusal:
            layout.verify_run_dir(run_dir_fd, elsewhere)

        assert refusal.value.code == "store_unavailable", refusal.value.message
        assert str(elsewhere) in refusal.value.message
    finally:
        if run_dir_fd is not None:
            os.close(run_dir_fd)
        layout.close()


def _installed_sandbox(root: Path, *, mode: int = 0o750) -> Path:
    """The sandbox copy B17 installs, as it installs it: owned by the trusted
    user, group the run account's, and runnable by nobody else."""
    libexec = root
    for part in SANDBOX_PARTS[:-1]:
        libexec = _mkdir(libexec / part, 0o755)
    binary = libexec / SANDBOX_PARTS[-1]
    binary.write_text("#!/bin/sh\nprintf '%s\\n' '--bind-fd --unshare-net'\n")
    binary.chmod(mode)
    return binary


def test_host_layout_accepts_the_installed_sandbox_copy(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    binary = _installed_sandbox(root)
    layout = _host_layout(root)
    try:
        assert layout.sandbox_binary == binary
        layout.check_sandbox_binary()
    finally:
        layout.close()


@pytest.mark.parametrize(
    "label",
    [
        "0755",
        "0770",
        "0751",
        "a symlink",
        "a directory",
        "missing",
        "a shared parent",
        "a linked parent",
    ],
)
def test_host_layout_refuses_a_sandbox_copy_other_accounts_could_change(
    tmp_path: Path, label: str
) -> None:
    """The trusted user runs this binary, so it must be one no other account
    can replace: a copy, or a directory above it, that someone else may write
    is a way to run their code as root before the uid switch (D2)."""
    root = _host_root(tmp_path)
    binary = _installed_sandbox(root)
    if label.startswith("0"):
        binary.chmod(int(label, 8))
    elif label == "a symlink":
        target = binary.with_name("elsewhere")
        binary.rename(target)
        binary.symlink_to(target)
    elif label == "a directory":
        binary.unlink()
        _mkdir(binary, 0o750)
    elif label == "missing":
        binary.unlink()
    elif label == "a shared parent":
        binary.parent.chmod(0o775)
    else:
        real = binary.parent.with_name("libexec-real")
        binary.parent.rename(real)
        binary.parent.symlink_to(real)

    layout = _host_layout(root)
    try:
        with pytest.raises(RunError) as refusal:
            layout.check_sandbox_binary()
        assert refusal.value.code == "sandbox_unavailable", refusal.value.message
        assert str(layout.sandbox_binary) in refusal.value.message
    finally:
        layout.close()


class _Alarm(Exception):
    """Raised from a timer, so a check that waits fails instead of hanging. It
    is no `OSError`, so no refusal on the way out can swallow it."""


def test_host_layout_refuses_a_fifo_at_the_sandbox_path_without_waiting(
    tmp_path: Path,
) -> None:
    """Opening a FIFO waits for a writer, so this check reads what the path
    holds before it trusts the descriptor: a run that waits here neither starts
    nor fails, and the daemon thread it waits in never comes back (D2)."""
    root = _host_root(tmp_path)
    binary = _installed_sandbox(root)
    binary.unlink()
    os.mkfifo(binary, 0o750)

    def _ring(signum: int, frame: object) -> None:
        raise _Alarm("check_sandbox_binary waited for a writer")

    previous = signal.signal(signal.SIGALRM, _ring)
    signal.setitimer(signal.ITIMER_REAL, 5.0)
    layout = _host_layout(root)
    try:
        with pytest.raises(RunError) as refusal:
            layout.check_sandbox_binary()
        assert refusal.value.code == "sandbox_unavailable", refusal.value.message
        assert str(layout.sandbox_binary) in refusal.value.message
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, previous)
        layout.close()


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
        RunsAudit(layout).record_control(
            action="stop", run_id="hostaudit1", repo="scratch", caller=LOCAL_CLI
        )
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
            RunsAudit(layout).record_control(
                action="stop",
                run_id="hostaudit2",
                repo="scratch",
                caller=LOCAL_CLI,
            )
        finally:
            layout.close()

    assert _tree(root) == before, "a refused audit write changed the root"


def _write_host_settings_for(root: Path, repos: dict[str, str]) -> None:
    etc = _mkdir(_mkdir(root / "etc", 0o755) / "romper", 0o755)
    settings = etc / "romper.toml"
    sections = "".join(
        f'[runs.repos.{slug}]\npath = "{path}"\nbase_ref = "{BASE_REF}"\n'
        for slug, path in repos.items()
    )
    settings.write_text(
        f'[access]\nhostname = "romper.example.com"\n{sections}',
        encoding="utf-8",
    )
    settings.chmod(0o600)


def _write_host_settings(root: Path, repo_path: str) -> None:
    _write_host_settings_for(root, {"scratch": repo_path})


def test_host_config_serves_the_repositories_that_are_there(tmp_path: Path) -> None:
    """A configured repository that has been moved or deleted does not stop
    the daemon.

    Reading the config holds every path to the rule that needs no disk, and
    the ancestry and ownership rule is held where a run uses the repository.
    So a host whose config names a repository that is gone still starts, still
    recovers the runs it has, and still serves every other repository. Only a
    run for the missing one is refused, with `invalid_repo`.
    """
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    missing = repo.with_name("gone")
    _write_host_settings_for(root, {"scratch": str(repo), "gone": str(missing)})
    layout = _host_layout(root)
    try:
        try:
            config = load_host_config(layout)
        except RunError as error:
            raise AssertionError(
                "one missing repository refused the whole config: "
                f"{error.code}: {error.message}"
            ) from None
        assert sorted(config.repos) == ["gone", "scratch"]

        # The repository that is there resolves for a run, as it always did.
        src_git_dir, resolved_sha = resolve_source_repo(
            layout, config.repos["scratch"].path, BASE_REF
        )
        assert (src_git_dir, resolved_sha) == (repo / ".git", base_sha)

        # The one that is gone is refused where a run reaches for it, and the
        # refusal names the path, so an operator knows which repository it is.
        with pytest.raises(RunError) as refusal:
            resolve_source_repo(layout, config.repos["gone"].path, BASE_REF)
        assert refusal.value.code == "invalid_repo", refusal.value.message
        assert str(missing) in refusal.value.message, refusal.value.message
    finally:
        layout.close()


def test_host_repo_rule_refuses_writable_or_linked_ancestors(tmp_path: Path) -> None:
    """The host repository rule, held where a run reaches for the repository.

    A path outside the root is a config error and is refused when the config
    is read, because reading it needs no disk. Everything about the
    directories themselves can change after the config is read, so each run
    holds them to the rule instead.
    """
    root = _host_root(tmp_path)
    repo, base_sha = _seeded_repo(root)
    srv = root / "srv"
    repos = srv / "repos"

    # Control: every directory from the root down to the repository is owned
    # by the trusted user, is no symlink, and is writable by nobody else.
    _write_host_settings(root, str(repo))
    layout = _host_layout(root)
    try:
        assert load_host_config(layout).repos["scratch"].path == repo
        assert resolve_source_repo(layout, repo, BASE_REF) == (repo / ".git", base_sha)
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
            if label == "outside the root":
                load_host_config(layout)
            else:
                resolve_source_repo(layout, repo, BASE_REF)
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
        runs = RunStore(layout, scheduler=RunsConfig(repos={}, sandbox=None))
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

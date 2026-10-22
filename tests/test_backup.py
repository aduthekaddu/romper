import hashlib
import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from romper import backup, config
from romper.cli import main


@pytest.fixture
def lab(tmp_path):
    if shutil.which("restic") is None:
        pytest.skip("restic is required for backup integration tests")
    paths = backup.Paths.isolated(tmp_path / "lab")
    paths.home.mkdir()
    (paths.home / "projects").mkdir()
    settings = config.backup_section(
        {
            "backup": {
                "repository": str(tmp_path / "lab" / "repo"),
                "includes": ["projects"],
            }
        }
    )
    operation = backup.Backup(settings, paths)
    with operation.lock():
        assert operation.configure()["configured"] is True
    return operation


def invoke(lab, capsys, action, *args):
    path = lab.paths.state.parent / "settings.toml"
    path.write_text(
        f'[backup]\nrepository = "{lab.repository}"\nincludes = ["projects"]\n'
    )
    code = main(
        [
            "backup",
            action,
            "--local-root",
            str(lab.paths.state.parent),
            "--config",
            str(path),
            "--json",
            *args,
        ]
    )
    output = capsys.readouterr()
    return code, json.loads(output.out) if output.out else output.err


def test_real_cli_backup_restore_and_second_path(lab, capsys):
    marker = lab.paths.home / "projects" / "marker"
    marker.write_bytes(os.urandom(512))
    digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    assert invoke(lab, capsys, "now")[1]["created"] is True
    marker.unlink()
    code, restored = invoke(lab, capsys, "restore", "latest", "~/projects")
    assert code == 0
    target = Path(restored["destination"]) / "marker"
    assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    assert target.is_relative_to(lab.paths.home / "restored")
    assert not marker.exists()
    rows = lab.restic("snapshots", "--json", json_output=True)
    assert rows[0]["id"] == restored["snapshot"]
    assert invoke(lab, capsys, "list")[1][0]["id"] == rows[0]["id"]
    second = invoke(lab, capsys, "restore", "latest", "projects")[1]
    assert second["destination"] != restored["destination"]
    assert target.read_bytes() == (Path(second["destination"]) / "marker").read_bytes()


def test_pause_resume_and_configure_preserve_repository_and_key(lab, capsys):
    key = lab.paths.secrets / "backup-password"
    original = key.read_bytes()
    (lab.paths.home / "projects" / "marker").write_text("retained")
    assert invoke(lab, capsys, "pause")[1] == {"paused": True}
    assert invoke(lab, capsys, "now")[1] == {"paused": True, "created": False}
    assert invoke(lab, capsys, "prune")[1] == {"paused": True, "pruned": False}
    assert invoke(lab, capsys, "configure")[1]["configured"] is True
    assert invoke(lab, capsys, "status")[1]["paused"] is True
    assert key.read_bytes() == original
    assert key.stat().st_mode & 0o777 == 0o600
    assert invoke(lab, capsys, "resume")[1] == {"paused": False}
    assert invoke(lab, capsys, "now")[1]["created"] is True
    lab = backup.Backup(replace(lab.settings, paused=True), lab.paths)
    with pytest.raises(backup.BackupError, match="configuration"):
        lab.pause(False)


def test_monthly_sample_result_is_read_back_and_failures_are_recorded(lab, capsys):
    (lab.paths.home / "projects" / "marker").write_bytes(os.urandom(256))
    invoke(lab, capsys, "now")
    code, result = invoke(lab, capsys, "restore-check")
    assert code == 0
    assert result["message"] == "PASS: restored sample checksum matches the repository"
    assert invoke(lab, capsys, "status")[1]["restore_check"] == result
    assert not list(lab.paths.state.glob("check-*"))
    broken = backup.Backup(
        replace(lab.settings, repository=str(lab.paths.state.parent / "absent")),
        lab.paths,
    )
    with pytest.raises(backup.BackupError, match="FAIL"):
        broken.restore_check()
    assert (
        json.loads((lab.paths.state / "restore-check.json").read_text())["ok"] is False
    )


@pytest.mark.parametrize(
    "requested",
    ["../projects", "~/../projects", "/etc", "restored/old", "~someone/projects"],
)
def test_restore_rejects_unsafe_requests(lab, requested):
    with pytest.raises(backup.BackupError, match="restore path"):
        lab._restore_path(requested)
    assert lab._restore_path("~/projects") == lab.paths.home / "projects"


def test_restore_never_follows_source_or_destination_links(lab, tmp_path):
    projects = lab.paths.home / "projects"
    (projects / "marker").write_text("keep")
    lab.now()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (lab.paths.home / "restored").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        lab.restore("latest", "projects")
    assert list(elsewhere.iterdir()) == []
    (lab.paths.home / "restored").unlink()
    (projects / "link").symlink_to(elsewhere)
    lab.now()
    with pytest.raises(backup.BackupError, match="symlink or special"):
        lab.restore("latest", "projects")
    assert not (lab.paths.home / "restored").exists()


def test_excludes_are_effective_and_restored_tree_is_not_backed_up(lab):
    projects = lab.paths.home / "projects"
    for name in ("marker", "node_modules/package", "build/output", ".cache/item"):
        path = projects / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("content")
    lab.now()
    restored = Path(lab.restore("latest", "projects")["destination"])
    assert sorted(p.name for p in restored.iterdir()) == ["marker"]
    whole = backup.Backup(replace(lab.settings, includes=(".",)), lab.paths)
    whole.now()
    nodes = [
        json.loads(line)
        for line in whole.restic("ls", "--json", whole._snapshot("latest")).splitlines()
    ]
    assert any(row.get("path", "").endswith("/projects/marker") for row in nodes)
    assert all("/restored/" not in row.get("path", "") for row in nodes)


def test_retention_uses_overlapping_calendar_buckets_and_leaves_other_snapshots(
    lab, capsys
):
    marker = lab.paths.home / "projects" / "marker"
    machine = invoke(lab, capsys, "status")[1]["machine_id"]
    for date in ("2026-01-01", "2026-01-31", "2026-02-08", "2026-02-09"):
        marker.write_text(date)
        lab.restic(
            "backup",
            "--host",
            machine,
            "--tag",
            "romper",
            "--time",
            date + " 12:00:00",
            str(marker),
        )
    lab.restic("backup", "--host", "other", "--tag", "other", str(marker))
    policy = backup.Backup(
        replace(lab.settings, retention=config.Retention(2, 2, 2, 2)), lab.paths
    )
    assert policy.prune()["pruned"] is True
    assert sorted(row["time"][:10] for row in lab.snapshots()) == [
        "2026-01-31",
        "2026-02-08",
        "2026-02-09",
    ]
    assert (
        len(lab.restic("snapshots", "--json", "--tag", "other", json_output=True)) == 1
    )


def test_lock_contention_and_restic_failure_do_not_leak_output(lab, capsys):
    with (
        lab.lock(),
        pytest.raises(backup.BackupError, match="another backup"),
        lab.lock(),
    ):
        pass
    (lab.paths.home / "projects" / "marker").write_text("content")
    assert invoke(lab, capsys, "now")[0] == 0
    key = lab.paths.secrets / "backup-password"
    key.chmod(0o644)
    code, error = invoke(lab, capsys, "list")
    assert code == 1
    assert "mode 0600" in error
    key.chmod(0o600)
    assert invoke(lab, capsys, "save-key")[0] == 1
    code, error = invoke(lab, capsys, "restore", "not-a-snapshot", "projects")
    assert code == 1
    assert "hexadecimal snapshot id" in error


def test_backup_errors_discard_subprocess_diagnostics(lab, monkeypatch):
    def failure(*args, **kwargs):
        return subprocess.CompletedProcess(
            args, 1, b"sensitive output", b"sensitive diagnostics"
        )

    monkeypatch.setattr(backup.subprocess, "run", failure)
    with pytest.raises(backup.BackupError) as error:
        lab.snapshots()
    assert "sensitive" not in str(error.value)
    assert "exit 1" in str(error.value)


@pytest.mark.parametrize(
    "section",
    [
        {"includes": ["../other"]},
        {"includes": ["/etc"]},
        {"includes": []},
        {"includes": ["project*"]},
        {"paused": "false"},
        {"schedule": "hourly\nUser=other"},
        {"schedule": "%h"},
        {"retention": {"hourly": -1}},
        {"retention": {"hourly": 0, "daily": 0, "weekly": 0, "monthly": 0}},
        {"credentials": ["LD_PRELOAD"]},
        {"repository": "rest:https://user:pass@example.com/repo"},
        {"repository": "https://example.com/repo?token=value"},
        {"unknown": True},
    ],
)
def test_invalid_config_is_rejected_before_execution(section):
    with pytest.raises(config.ConfigError):
        config.backup_section(
            {"backup": {"repository": "/mnt/backup/romper", **section}}
        )
    assert config.backup_section({}) is None


def test_local_mode_cannot_use_host_repositories_or_credentials(tmp_path):
    paths = backup.Paths.isolated(tmp_path / "lab")
    for repository in (
        "/mnt/backup/romper",
        "s3:https://example.com/bucket",
        str(paths.home / "repo"),
    ):
        with pytest.raises(backup.BackupError):
            backup.Backup(config.BackupConfig(repository), paths)
    assert backup.Backup(
        config.BackupConfig(str(tmp_path / "lab" / "repo")), paths
    ).paths.local


def test_host_pause_reconciles_owned_timers_and_preserves_retry_state(
    tmp_path, monkeypatch
):
    paths = backup.Paths(
        home=tmp_path / "home",
        state=tmp_path / "state",
        secrets=tmp_path / "secrets",
        lock=tmp_path / "lock",
    )
    monkeypatch.setattr(backup.os, "geteuid", lambda: 0)
    operation = backup.Backup(config.BackupConfig("/mnt/backup/romper"), paths)
    paths.state.mkdir(mode=0o700)
    enabled = set(backup.TIMERS)
    monkeypatch.setattr(backup.host, "owned", lambda path: path.name in backup.TIMERS)

    def systemctl(argv, **kwargs):
        if argv[1] == "disable":
            enabled.difference_update(argv[3:])
        else:
            enabled.update(argv[3:])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(backup.subprocess, "run", systemctl)
    assert operation.pause(True) == {"paused": True}
    assert enabled == set()
    assert operation.pause(False) == {"paused": False}
    assert enabled == set(backup.TIMERS)
    monkeypatch.setattr(
        backup.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1),
    )
    with pytest.raises(backup.BackupError, match="pause state was saved"):
        operation.pause(True)
    assert operation.paused is True
    monkeypatch.setattr(backup.host, "owned", lambda path: False)
    with pytest.raises(backup.BackupError, match="not been installed by romper"):
        operation.pause(False)


def test_status_keeps_last_monthly_result_when_repository_is_unavailable(lab):
    from romper.provision import host

    result = {"ok": False, "message": "FAIL: previous sample check"}
    host.write_json(lab.paths.state / "restore-check.json", result)
    missing = backup.Backup(
        replace(lab.settings, repository=str(lab.paths.state.parent / "missing")),
        lab.paths,
    )
    status = missing.status()
    assert status["restore_check"] == result
    assert "exit" in status["repository_error"]


def test_installer_disables_only_owned_timers_when_backup_is_absent(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "versions.env").write_text("")
    (remote / "lib.sh").write_text("""#!/usr/bin/env bash
set -euo pipefail
ours_unit() { [[ $1 == romper-backup.timer ]]; }
systemctl() { printf '%s\\n' "$*" >>"$ROMPER_RUN/systemctl.log"; }
log() { printf '%s\\n' "$*"; }
""")
    script = Path(__file__).resolve().parents[1] / "remote/install.d/70-backup.sh"
    env = {
        **os.environ,
        "ROMPER_REMOTE": str(remote),
        "ROMPER_RUN": str(tmp_path),
        "ROMPER_BACKUP_CONFIGURED": "false",
    }
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert (
        tmp_path / "systemctl.log"
    ).read_text() == "disable --now romper-backup.timer\n"
    assert "not configured" in result.stdout


def test_installer_calendar_and_local_write_grant_are_escaped(tmp_path, capsys):
    settings = tmp_path / "backup.toml"
    settings.write_text(
        '[backup]\nrepository = "/mnt/backup with space/100%"\nschedule = "daily"\n'
    )
    assert (
        main(
            [
                "backup",
                "calendar",
                "--config",
                str(settings),
                "--local-root",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == "daily\n"
    assert (
        main(
            [
                "backup",
                "unit-paths",
                "--config",
                str(settings),
                "--local-root",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert (
        capsys.readouterr().out
        == '[Service]\nReadWritePaths="/mnt/backup with space/100%%"\n'
    )


def test_local_repository_forms_have_the_same_safety_and_write_grants(tmp_path, capsys):
    settings = tmp_path / "backup.toml"
    settings.write_text('[backup]\nrepository = "local:/mnt/backup/romper"\n')
    assert config.load_backup(settings).repository == "/mnt/backup/romper"
    assert (
        main(
            [
                "backup",
                "unit-paths",
                "--config",
                str(settings),
                "--local-root",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == '[Service]\nReadWritePaths="/mnt/backup/romper"\n'
    for repository in (
        "relative/repo",
        "local:relative/repo",
        "sftp:user:pass@example.com:/repo",
    ):
        with pytest.raises(config.ConfigError):
            config.backup_section({"backup": {"repository": repository}})


def test_runtime_lock_is_recreated_after_reboot_without_losing_exclusivity(lab):
    runtime = lab.paths.state.parent / "new-runtime"
    operation = backup.Backup(lab.settings, replace(lab.paths, lock=runtime / "lock"))
    assert not runtime.exists()
    with (
        operation.lock(),
        pytest.raises(backup.BackupError, match="another backup"),
        operation.lock(),
    ):
        pass
    assert runtime.stat().st_mode & 0o777 == 0o700
    shutil.rmtree(runtime)
    with operation.lock():
        assert (runtime / "lock").is_file()


def test_restore_treats_glob_characters_as_a_literal_path(lab):
    marker = lab.paths.home / "projects" / "marker[1]*?"
    marker.write_text("literal filename")
    lab.now()
    result = lab.restore("latest", "projects/marker[1]*?")
    assert Path(result["destination"]).read_text() == "literal filename"


def test_restore_detects_a_parent_rename_and_removes_its_partial_tree(lab, monkeypatch):
    projects = lab.paths.home / "projects"
    (projects / "marker").write_text("preserve")
    lab.now()
    shutil.rmtree(projects)
    copy = lab._copy
    moved = False

    def rename_parent(*args):
        nonlocal moved
        if not moved:
            (lab.paths.home / "restored").rename(projects)
            moved = True
        return copy(*args)

    monkeypatch.setattr(lab, "_copy", rename_parent)
    with pytest.raises(backup.BackupError, match="destination moved"):
        lab.restore("latest", "projects")
    assert list(projects.iterdir()) == []
    assert not (lab.paths.home / "restored").exists()


def test_one_time_key_saving_in_a_private_terminal(lab):
    settings = lab.paths.state.parent / "settings.toml"
    settings.write_text(f'[backup]\nrepository = "{lab.repository}"\n')
    secret = (lab.paths.secrets / "backup-password").read_bytes().strip()

    def terminal(replies):
        pid, fd = pty.fork()
        if pid == 0:
            argv = [
                sys.executable,
                "-c",
                "from romper.cli import main; raise SystemExit(main())",
                "backup",
                "save-key",
                "--local-root",
                str(lab.paths.state.parent),
                "--config",
                str(settings),
            ]
            os.execv(sys.executable, argv)
        output = bytearray()
        exited = False
        status = None
        deadline = time.monotonic() + 10
        pending = list(replies)
        eof = False
        try:
            while time.monotonic() < deadline:
                if not eof and select.select([fd], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        eof = True
                    output.extend(chunk)
                    if pending and pending[0][0] in output:
                        os.write(fd, pending.pop(0)[1])
                completed, status = os.waitpid(pid, os.WNOHANG)
                if completed:
                    exited = True
                    break
                if eof:
                    time.sleep(0.01)
            if not exited:
                completed, status = os.waitpid(pid, os.WNOHANG)
                exited = completed == pid
            if not exited:
                pytest.fail("private terminal did not complete before its deadline")
            if pending:
                pytest.fail("private terminal did not reach the expected prompt")
            return os.waitstatus_to_exitcode(status), secret in output
        finally:
            os.close(fd)
            if not exited:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    assert terminal([(b"Type SHOW:", b"CANCEL\n")]) == (1, False)
    assert terminal([(b"Type SHOW:", b"SHOW\n"), (b"type SAVED:", b"LATER\n")]) == (
        1,
        True,
    )
    assert not (lab.paths.state / "key-saved").exists()
    assert terminal([(b"Type SHOW:", b"SHOW\n"), (b"type SAVED:", b"SAVED\n")]) == (
        0,
        True,
    )
    assert (lab.paths.state / "key-saved").read_text() == "saved\n"
    assert terminal([]) == (1, False)


def test_latest_snapshot_and_status_compare_instants_across_dst(tmp_path, monkeypatch):
    paths = backup.Paths.isolated(tmp_path / "lab")
    operation = backup.Backup(
        config.BackupConfig(str(tmp_path / "lab" / "repo")), paths
    )
    rows = [
        {"id": "a" * 64, "time": "2026-11-01T01:55:00-04:00"},
        {"id": "b" * 64, "time": "2026-11-01T01:05:00-05:00"},
    ]
    monkeypatch.setattr(operation, "snapshots", lambda: rows)
    assert operation._snapshot("latest") == "b" * 64
    assert operation.status()["latest"] == "2026-11-01T01:05:00-05:00"

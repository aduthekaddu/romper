"""Encrypted backups, isolated restores and the host's backup state."""

import fcntl
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from romper.config import BackupConfig
from romper.provision import host

TAG = "romper"
TIMERS = ("romper-backup.timer", "romper-restore-check.timer")


class BackupError(RuntimeError):
    pass


def _snapshot_time(row: dict) -> datetime:
    try:
        value = datetime.fromisoformat(row["time"])
        if value.tzinfo is None:
            raise ValueError
        return value.astimezone(UTC)
    except (KeyError, TypeError, ValueError):
        raise BackupError("restic returned an invalid snapshot timestamp") from None


@dataclass(frozen=True)
class Paths:
    home: Path = Path("/home/romper")
    state: Path = Path("/var/lib/romper/backup")
    secrets: Path = host.SECRETS
    lock: Path = Path("/run/romper-backup/lock")
    restic: str = "/opt/romper/bin/restic"
    local: bool = False

    @classmethod
    def isolated(cls, root: Path) -> "Paths":
        root = root.absolute()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (
            root.is_symlink()
            or root.stat().st_uid != os.geteuid()
            or root.stat().st_mode & 0o077
        ):
            raise BackupError(
                "local root must be a private directory owned by this user"
            )
        return cls(
            root / "home",
            root / "state",
            root / "secrets",
            root / "lock",
            shutil.which("restic") or "restic",
            True,
        )


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise BackupError(
            "backup state and secret directories must be private and owned by the operator"
        )


def _read_secret(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise BackupError(
                "backup credentials must be regular files owned by the operator with mode 0600"
            )
        value = stream.read().strip()
    if not value:
        raise BackupError("a required backup credential is empty")
    return value


class Backup:
    def __init__(
        self,
        settings: BackupConfig,
        paths: Paths | None = None,
    ):
        self.settings = settings
        paths = paths or Paths()
        self.paths = paths
        self.repository = settings.repository
        if self.repository.startswith("/") and Path(
            self.repository
        ).resolve().is_relative_to(paths.home.resolve()):
            raise BackupError("the repository must be outside the source home")
        if paths.local:
            root = paths.state.parent.resolve()
            repo = Path(self.repository)
            if (
                not repo.is_absolute()
                or not repo.resolve().is_relative_to(root)
                or repo.resolve().is_relative_to(paths.home.resolve())
                or paths.home.is_symlink()
                or not paths.home.resolve().is_relative_to(root)
                or repo.resolve() == root
                or repo.resolve().is_relative_to(paths.state.resolve())
                or repo.resolve().is_relative_to(paths.secrets.resolve())
            ):
                raise BackupError(
                    "local mode requires an absolute repository inside the local root and outside its home"
                )
            if settings.credentials:
                raise BackupError("local mode does not accept backend credentials")
        elif os.geteuid() != 0:
            raise BackupError("host backup commands require root")

    @contextmanager
    def lock(self):
        _private_directory(self.paths.state)
        _private_directory(self.paths.lock.parent)
        fd = os.open(self.paths.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise BackupError("unsafe backup lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BackupError(
                    "another backup operation is running; retry later"
                ) from None
            yield
        finally:
            os.close(fd)

    @property
    def machine_id(self) -> str:
        _private_directory(self.paths.state)
        path = self.paths.state / "machine-id"
        if not path.exists() and not path.is_symlink():
            host.write_private(path, f"romper-{uuid.uuid4().hex}\n".encode())
        try:
            value = _read_secret(path)
        except (BackupError, OSError):
            raise BackupError(
                "backup machine identity must be a private regular file owned by the operator"
            ) from None
        if not re.fullmatch(r"romper-[a-f0-9]{32}", value):
            raise BackupError(
                "backup machine identity is invalid; preserve the state and use sources for recovery"
            )
        return value

    def _environment(self) -> dict[str, str]:
        _private_directory(self.paths.secrets)
        key = self.paths.secrets / "backup-password"
        _read_secret(key)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("RESTIC_", "AWS_", "B2_", "AZURE_", "OS_"))
        }
        env.update(
            RESTIC_REPOSITORY=self.repository,
            RESTIC_PASSWORD_FILE=str(key),
            RESTIC_CACHE_DIR=str(self.paths.state / "cache"),
        )
        for name in self.settings.credentials:
            env[name] = _read_secret(self.paths.secrets / f"backup-{name.lower()}")
        return env

    def restic(self, *args: str, json_output: bool = False, stdout=None):
        try:
            result = subprocess.run(
                [self.paths.restic, *args],
                env=self._environment(),
                stdin=subprocess.DEVNULL,
                stdout=stdout or subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        except OSError:
            raise BackupError(
                "restic could not start; check its installation and backup credentials"
            ) from None
        if result.returncode:
            raise BackupError(
                f"restic {args[0]} failed with exit {result.returncode}; check repository access and credentials"
            )
        if stdout is not None:
            return None
        if json_output:
            try:
                return json.loads(result.stdout)
            except (ValueError, TypeError):
                raise BackupError("restic returned invalid JSON") from None
        return result.stdout

    def configure(self) -> dict:
        _private_directory(self.paths.secrets)
        key = self.paths.secrets / "backup-password"
        if not key.exists():
            host.write_private(key, secrets.token_urlsafe(48).encode() + b"\n")
        for name in self.settings.credentials:
            path = self.paths.secrets / f"backup-{name.lower()}"
            if not path.exists():
                if not sys.stdin.isatty():
                    raise BackupError(
                        "backend credentials are missing; run setup interactively on the host"
                    )
                value = getpass.getpass(f"{name} (input is hidden): ").strip()
                if not value:
                    raise BackupError("a required backup credential was not supplied")
                host.write_private(path, value.encode() + b"\n")
        try:
            self.restic("cat", "config", json_output=True)
        except BackupError:
            # restic init refuses an existing or inaccessible repository.
            self.restic("init")
        return {
            "configured": True,
            "key_saved": (self.paths.state / "key-saved").exists(),
            "machine_id": self.machine_id,
        }

    def save_key(self) -> dict:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise BackupError(
                "save-key requires an interactive terminal; no key was displayed"
            )
        if (self.paths.state / "key-saved").exists():
            raise BackupError("the one-time key-saving step is already recorded")
        with (
            open("/dev/tty", encoding="utf-8") as input_tty,
            open("/dev/tty", "w", encoding="utf-8") as tty,
        ):
            tty.write(
                "Save the encryption key in your password manager. Display it now? Type SHOW: "
            )
            tty.flush()
            if input_tty.readline().strip() != "SHOW":
                raise BackupError("key display cancelled")
            tty.write(_read_secret(self.paths.secrets / "backup-password") + "\n")
            tty.write("After saving it, type SAVED: ")
            tty.flush()
            if input_tty.readline().strip() != "SAVED":
                raise BackupError(
                    "key-saving confirmation was not recorded; rerun save-key"
                )
        host.write_private(self.paths.state / "key-saved", b"saved\n")
        return {"key_saved": True}

    @property
    def paused(self) -> bool:
        return self.settings.paused or (self.paths.state / "paused").exists()

    def now(self) -> dict:
        if self.paused:
            return {"paused": True, "created": False}
        sources = []
        for name in self.settings.includes:
            path = self.paths.home / name
            if not path.resolve().is_relative_to(self.paths.home.resolve()):
                raise BackupError(
                    "an include escapes the romper home through a symlink"
                )
            if path.exists():
                sources.append(str(path))
        if not sources:
            raise BackupError("none of the configured backup includes exist")
        args = ["backup", "--json", "--host", self.machine_id, "--tag", TAG]
        for pattern in (*self.settings.excludes, str(self.paths.home / "restored")):
            args.extend(("--exclude", pattern))
        output = self.restic(*args, "--", *sources)
        try:
            summary = next(
                row
                for line in output.splitlines()
                if (row := json.loads(line)).get("message_type") == "summary"
            )
            snapshot = summary["snapshot_id"]
        except (ValueError, StopIteration, KeyError, AttributeError):
            raise BackupError("restic did not confirm a complete backup") from None
        return {"created": True, "snapshot": snapshot}

    def _snapshots(self, source_machine: str | None) -> list[dict]:
        args = ["snapshots", "--json", "--tag", TAG]
        if source_machine is not None:
            args.extend(("--host", source_machine))
        rows = self.restic(*args, json_output=True)
        if not isinstance(rows, list):
            raise BackupError("restic returned invalid snapshot data")
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", row["id"])
                or not isinstance(row.get("hostname"), str)
            ):
                raise BackupError("restic returned invalid snapshot data")
            _snapshot_time(row)
        return rows

    def snapshots(self, *, source_machine: str | None = None) -> list[dict]:
        return self._snapshots(
            self.machine_id if source_machine is None else source_machine
        )

    def sources(self) -> list[dict]:
        groups = {}
        for row in self._snapshots(None):
            groups.setdefault(row["hostname"], []).append(row)
        return [
            {
                "machine": machine,
                "snapshots": len(rows),
                "latest": max(rows, key=_snapshot_time)["time"],
            }
            for machine, rows in sorted(groups.items())
        ]

    def _snapshot(self, selector: str, *, source_machine: str | None = None) -> str:
        if selector != "latest" and not re.fullmatch(r"[a-f0-9]{8,64}", selector):
            raise BackupError("snapshot must be latest or a hexadecimal snapshot id")
        rows = (
            self.snapshots()
            if source_machine is None
            else self.snapshots(source_machine=source_machine)
        )
        if selector == "latest":
            matches = [max(rows, key=_snapshot_time)] if rows else []
        else:
            matches = [row for row in rows if row["id"].startswith(selector)]
        if len(matches) != 1:
            raise BackupError("snapshot was not found or its id is ambiguous")
        return matches[0]["id"]

    def prune(self) -> dict:
        if self.paused:
            return {"paused": True, "pruned": False}
        policy = self.settings.retention
        result = self.restic(
            "forget",
            "--prune",
            "--json",
            "--host",
            self.machine_id,
            "--tag",
            TAG,
            "--group-by",
            "host,tags",
            "--keep-hourly",
            str(policy.hourly),
            "--keep-daily",
            str(policy.daily),
            "--keep-weekly",
            str(policy.weekly),
            "--keep-monthly",
            str(policy.monthly),
            json_output=True,
        )
        return {"pruned": True, "groups": result}

    def _restore_path(self, requested: str) -> Path:
        value = requested.removeprefix("~/")
        path = Path(value)
        if ".." in path.parts or not value or value.startswith("~"):
            raise BackupError("restore path must stay inside the romper home")
        if not path.is_absolute():
            path = self.paths.home / path
        if not path.is_relative_to(self.paths.home) or path.is_relative_to(
            self.paths.home / "restored"
        ):
            raise BackupError(
                "restore path must be inside the source home and outside restored"
            )
        return path

    def _stage(self, snapshot: str, path: Path, stage: Path) -> Path:
        for line in self.restic("ls", "--json", snapshot).splitlines():
            node = json.loads(line)
            if node.get("struct_type") != "node":
                continue
            member = Path(node["path"])
            if (member == path or member.is_relative_to(path)) and (
                ".." in member.parts or node.get("type") not in {"dir", "file"}
            ):
                raise BackupError(
                    "restore contains a symlink or special file; nothing was published"
                )
        pattern = "".join("\\" + c if c in "\\*?[]" else c for c in str(path))
        self.restic(
            "restore",
            snapshot,
            "--target",
            str(stage),
            "--include",
            pattern,
            "--verify",
        )
        for item in stage.rglob("*"):
            info = item.lstat()
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise BackupError(
                    "restore contains a symlink or special file; nothing was published"
                )
        restored = stage / str(path).lstrip("/")
        if not restored.exists():
            raise BackupError("the requested path is absent from the snapshot")
        return restored

    def restore(
        self, selector: str, requested: str, *, source_machine: str | None = None
    ) -> dict:
        snapshot = self._snapshot(selector, source_machine=source_machine)
        path = self._restore_path(requested)
        owner = self.paths.home.stat()
        with (
            tempfile.TemporaryDirectory(
                dir=self.paths.state, prefix="restore-"
            ) as temp,
            ExitStack() as descriptors,
        ):
            restored = self._stage(snapshot, path, Path(temp))
            home_fd = os.open(
                self.paths.home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
            descriptors.callback(os.close, home_fd)
            try:
                os.mkdir("restored", 0o755, dir_fd=home_fd)
            except FileExistsError:
                pass
            root_fd = os.open(
                "restored", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd
            )
            descriptors.callback(os.close, root_fd)
            info = os.fstat(root_fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise BackupError(
                    "restored must be owned by the backup operator and not writable by others"
                )

            def check_root():
                try:
                    current = os.stat("restored", dir_fd=home_fd, follow_symlinks=False)
                except OSError:
                    raise BackupError(
                        "restore destination moved; nothing was published"
                    ) from None
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise BackupError(
                        "restore destination moved; nothing was published"
                    )

            check_root()
            os.fchmod(root_fd, 0o755)
            name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex
            os.mkdir(name, 0o700, dir_fd=root_fd)
            try:
                dest_fd = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
                )
                descriptors.callback(os.close, dest_fd)
                self._copy(restored, dest_fd, restored.name, owner.st_uid, owner.st_gid)
                check_root()
                os.fchown(dest_fd, owner.st_uid, owner.st_gid)
                check_root()
            except BaseException:
                shutil.rmtree(name, dir_fd=root_fd, ignore_errors=True)
                raise
        return {
            "snapshot": snapshot,
            "destination": str(self.paths.home / "restored" / name / restored.name),
        }

    def _copy(
        self, source: Path, parent_fd: int, name: str, uid: int, gid: int
    ) -> None:
        if source.is_dir():
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
            try:
                for child in source.iterdir():
                    self._copy(child, fd, child.name, uid, gid)
                os.fchown(fd, uid, gid)
            finally:
                os.close(fd)
        else:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent_fd,
            )
            with os.fdopen(fd, "wb") as target, source.open("rb") as stream:
                shutil.copyfileobj(stream, target)
                os.fchmod(
                    target.fileno(), 0o700 if source.stat().st_mode & 0o111 else 0o600
                )
                os.fchown(target.fileno(), uid, gid)

    def restore_check(self) -> dict:
        if self.paused:
            return {"paused": True, "checked": False}
        result = {"time": datetime.now(UTC).isoformat(), "ok": False}
        try:
            snapshot = self._snapshot("latest")
            lines = self.restic("ls", "--json", snapshot).splitlines()
            nodes = [json.loads(line) for line in lines]
            candidates = [
                row
                for row in nodes
                if row.get("type") == "file"
                and 0 < row.get("size", 0) <= 1024 * 1024
                and Path(row["path"]).is_relative_to(self.paths.home)
            ]
            if not candidates:
                raise BackupError("no nonempty regular sample up to 1 MiB is available")
            path = self._restore_path(
                min(candidates, key=lambda row: row["path"])["path"]
            )
            expected = hashlib.sha256(
                self.restic("dump", snapshot, str(path))
            ).hexdigest()
            with tempfile.TemporaryDirectory(
                dir=self.paths.state, prefix="check-"
            ) as temp:
                restored = self._stage(snapshot, path, Path(temp))
                actual = hashlib.sha256(restored.read_bytes()).hexdigest()
            if actual != expected:
                raise BackupError(
                    "restored sample checksum differs from the repository"
                )
            result.update(ok=True, snapshot=snapshot, sha256=actual)
        except (BackupError, OSError, ValueError, KeyError):
            result["message"] = "FAIL: sample restore or checksum verification failed"
            host.write_json(self.paths.state / "restore-check.json", result)
            raise BackupError(result["message"]) from None
        result["message"] = "PASS: restored sample checksum matches the repository"
        host.write_json(self.paths.state / "restore-check.json", result)
        return result

    def status(self) -> dict:
        repository_error = None
        try:
            rows = self.snapshots()
        except BackupError as error:
            rows = []
            repository_error = str(error)
        return {
            "paused": self.paused,
            "machine_id": self.machine_id,
            "configured_pause": self.settings.paused,
            "schedule": self.settings.schedule,
            "snapshots": len(rows),
            "latest": max(rows, key=_snapshot_time)["time"] if rows else None,
            "restore_check": host.read_json(self.paths.state / "restore-check.json")
            or None,
            "key_saved": (self.paths.state / "key-saved").exists(),
            "repository_error": repository_error,
        }

    def pause(self, paused: bool) -> dict:
        marker = self.paths.state / "paused"
        if paused:
            host.write_private(marker, b"paused\n")
        elif self.settings.paused:
            raise BackupError(
                "set backup.paused = false in the configuration before resuming"
            )
        else:
            marker.unlink(missing_ok=True)
        if not self.paths.local:
            self.schedules()
        return {"paused": self.paused}

    def schedules(self) -> None:
        action = "disable" if self.paused else "enable"
        for timer in TIMERS:
            if not host.owned(Path("/etc/systemd/system") / timer):
                raise BackupError(
                    "backup timers have not been installed by romper; rerun setup"
                )
        result = subprocess.run(
            ["systemctl", action, "--now", *TIMERS], capture_output=True, check=False
        )
        if result.returncode:
            raise BackupError(
                "backup pause state was saved but systemd schedules could not be reconciled; rerun pause or resume"
            )

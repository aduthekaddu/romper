import grp
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

from romper import desktop
from romper.display import DisplayManager, display_number, display_unit, state_lock
from romper.provision import host

DIRECTORY = Path("/var/lib/romper/recordings")
IDENTIFIER = re.compile(r"[a-f0-9]{32}")
# How long the recorder waits for the group it killed to go. SIGKILL cannot be
# caught, so this is the moment a process already on its way out needs, not a
# chance to finish: a process stuck in the kernel is one nothing can reap, and
# a wait with no bound there would hold this recorder and its record open for
# as long as that lasts.
KILL_REAP_SECONDS = 30


@dataclass(frozen=True)
class RecordingPolicy:
    max_duration: int = 3600
    max_bytes: int = 5 * 1024**3
    max_age: int = 7 * 86400


@dataclass(frozen=True)
class Recording:
    id: str
    display: str
    state: Literal["running", "complete", "failed"]
    started: float
    duration: int
    limit_bytes: int = 0


def recording_id(value: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("invalid recording ID")
    return value


class Recorder:
    def __init__(
        self,
        directory: Path = DIRECTORY,
        *,
        policy: RecordingPolicy | None = None,
        runner=subprocess.run,
    ):
        self.directory = directory
        self.policy = policy or RecordingPolicy()
        self.runner = runner

    @classmethod
    def configured(cls):
        return cls(
            policy=RecordingPolicy(
                int(os.environ.get("ROMPER_RECORD_MAX_DURATION", "3600")),
                int(os.environ.get("ROMPER_RECORD_MAX_BYTES", str(5 * 1024**3))),
                int(os.environ.get("ROMPER_RECORD_MAX_AGE", str(7 * 86400))),
            )
        )

    def _path(self, ident):
        return self.directory / f"{recording_id(ident)}.json"

    def save(self, record: Recording):
        path = self._path(record.id)
        self.directory.mkdir(mode=0o750, parents=True, exist_ok=True)
        host.write_json(path, asdict(record))
        if os.geteuid() == 0:
            os.chown(path, 0, grp.getgrnam("romper").gr_gid)
        path.chmod(0o640)

    def get(self, ident) -> Recording:
        path = self._path(ident)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as handle:
            info = os.fstat(handle.fileno())
            expected = 0 if self.directory == DIRECTORY else os.geteuid()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != expected
                or info.st_mode & 0o022
            ):
                raise ValueError("unsafe recording metadata")
            record = Recording(**json.load(handle))
        if (
            record.id != ident
            or record.state not in ("running", "complete", "failed")
            or type(record.started) not in (int, float)
            or not 0 <= record.started < float("inf")
            or type(record.limit_bytes) is not int
            or record.limit_bytes < 0
        ):
            raise ValueError("invalid recording metadata")
        return record

    def _mark_interrupted(self, ident):
        record = self.get(ident)
        if record.state == "running":
            record = replace(record, state="failed")
            self.save(record)
        return record

    def _reconcile(self, record):
        if record.state == "running":
            result = self.runner(
                [
                    "systemctl",
                    "show",
                    "--property=ActiveState",
                    "--value",
                    f"romper-record-{record.id}.service",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip() in {
                "inactive",
                "failed",
            }:
                return self._mark_interrupted(record.id)
        return record

    def list(self):
        if os.geteuid() == 0:
            with state_lock(self.directory):
                return self._list()
        return self._list()

    def _list(self):
        records = []
        for path in self.directory.glob("*.json"):
            try:
                record = self.get(path.stem)
            except (OSError, ValueError, TypeError):
                continue
            if os.geteuid() == 0:
                record = self._reconcile(record)
            records.append(record)
        return sorted(records, key=lambda record: record.started, reverse=True)

    def video(self, ident):
        if self.get(ident).state != "complete":
            raise ValueError("recording is not complete")
        path = self.directory / f"{recording_id(ident)}.mp4"
        info = path.lstat()
        expected = 0 if self.directory == DIRECTORY else os.geteuid()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != expected
            or info.st_mode & 0o022
        ):
            raise ValueError("unsafe recording file")
        return path

    def _prune(self, reserve=0):
        records = self._list()
        sizes = {}
        unsafe = set()
        for path in self.directory.glob("*.mp4"):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                sizes[path.stem] = info.st_size
            else:
                unsafe.add(path.stem)
        total = sum(sizes.values())
        for record in records:
            if record.state == "running":
                total += max(0, record.limit_bytes - sizes.get(record.id, 0))
        for record in sorted(records, key=lambda item: item.started):
            if record.state == "running" or record.id in unsafe:
                continue
            if (
                total + reserve <= self.policy.max_bytes
                and record.started >= time.time() - self.policy.max_age
            ):
                continue
            (self.directory / f"{record.id}.mp4").unlink(missing_ok=True)
            self._path(record.id).unlink()
            total -= sizes.get(record.id, 0)
        return total

    def prune(self):
        with state_lock(self.directory):
            self._prune()

    def start(self, display=":77", *, duration=None):
        display_number(display)
        duration = self.policy.max_duration if duration is None else duration
        if type(duration) is not int or not 1 <= duration <= self.policy.max_duration:
            raise ValueError("recording duration exceeds the configured limit")
        DisplayManager().status(display)
        desktop.current_env(display=display)
        with state_lock(self.directory):
            used = self._prune(reserve=self.policy.max_bytes // 4)
            available = self.policy.max_bytes - used
            limit = min(self.policy.max_bytes // 4, available)
            if limit < 1024 * 1024:
                raise ValueError("recording disk budget is exhausted")
            record = Recording(
                secrets.token_hex(16), display, "running", time.time(), duration, limit
            )
            self.save(record)
            try:
                result = self.runner(
                    [
                        "systemd-run",
                        "--quiet",
                        "--collect",
                        f"--unit=romper-record-{record.id}",
                        f"--property=BindsTo={display_unit(display)}",
                        f"--property=After={display_unit(display)}",
                        "--property=KillSignal=SIGINT",
                        "--property=KillMode=mixed",
                        "--property=TimeoutStopSec=30",
                        "--property=UMask=0027",
                        *[
                            f"--setenv={key}={value}"
                            for key, value in os.environ.items()
                            if key.startswith("ROMPER_RECORD_")
                        ],
                        sys.executable,
                        "-I",
                        "-m",
                        "romper.record",
                        record.id,
                    ],
                    capture_output=True,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError):
                try:
                    stopped = self.runner(
                        ["systemctl", "stop", f"romper-record-{record.id}.service"],
                        capture_output=True,
                        timeout=45,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
                else:
                    if stopped.returncode == 0:
                        self._mark_interrupted(record.id)
                raise
            if result.returncode:
                self.save(replace(record, state="failed"))
                raise ValueError("recorder failed to start")
            return record

    def stop(self, ident):
        with state_lock(self.directory):
            record = self.get(ident)
            if record.state != "running":
                return record
            result = self.runner(
                ["systemctl", "stop", f"romper-record-{record.id}.service"],
                capture_output=True,
                timeout=45,
            )
            if result.returncode == 0:
                return self._mark_interrupted(ident)
            record = self._reconcile(self.get(ident))
            if record.state == "running":
                raise ValueError("recorder failed to stop")
            return record


def valid_video(path: Path, *, runner=subprocess.run) -> bool:
    result = runner(
        [
            "ffprobe",
            "-v",
            "error",
            "-read_intervals",
            "%+1",
            "-count_frames",
            "-show_entries",
            "stream=codec_type,width,height,nb_read_frames:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        return False
    try:
        data = json.loads(result.stdout)
        return float(data.get("format", {}).get("duration", 0)) > 0 and any(
            stream.get("codec_type") == "video"
            and stream.get("width", 0) > 0
            and stream.get("height", 0) > 0
            and int(stream.get("nb_read_frames", 0)) > 0
            for stream in data.get("streams", [])
        )
    except (TypeError, ValueError):
        return False


def interrupt_group(pid: int, number: int) -> None:
    """Pass a signal to ffmpeg's own process group, and treat a group that has
    already gone as stopped.

    ffmpeg can finish between the moment the recorder reads whether it is
    running and the moment it passes the signal on, and a group whose last
    member has been reaped no longer exists: the kernel answers that there is
    no such process. ffmpeg has stopped by itself, which is what the signal
    was for, so nothing is left to signal and nothing has failed.
    """
    try:
        os.killpg(pid, number)
    except ProcessLookupError:
        pass


def capture(ident: str):
    process = None
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        if process is not None and process.poll() is None:
            interrupt_group(process.pid, signal.SIGINT)

    # The stop is taken first, so one that lands as ffmpeg starts reaches
    # ffmpeg, which has a session of its own, instead of killing this process
    # on the default action and leaving ffmpeg writing and the record running.
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    recorder = Recorder.configured()
    record = recorder.get(ident)
    path = recorder.directory / f"{record.id}.mp4"
    fd = None
    try:
        env = desktop.current_env(display=record.display)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
        os.fchown(fd, 0, grp.getgrnam("romper").gr_gid)
        os.fchmod(fd, 0o640)
        geometry = subprocess.run(
            desktop.as_desktop_user(["xdotool", "getdisplaygeometry"], env),
            capture_output=True,
            check=True,
            timeout=10,
        )
        width, height = map(int, geometry.stdout.split())
        if width <= 0 or height <= 0:
            raise ValueError("recording display has no usable geometry")
        argv = desktop.as_desktop_user(
            [
                "prlimit",
                f"--fsize={record.limit_bytes}",
                "--",
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "x11grab",
                "-video_size",
                f"{width}x{height}",
                "-framerate",
                "15",
                "-i",
                record.display,
                "-t",
                str(record.duration),
                "-fs",
                str(max(1024, record.limit_bytes - 65536)),
                "-c:v",
                "libx264",
                "-vf",
                "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+frag_keyframe+empty_moov+default_base_moof",
                "-f",
                "mp4",
                "pipe:1",
            ],
            env,
        )
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if stopping:
            # The stop arrived before there was a process to pass it to.
            interrupt_group(process.pid, signal.SIGINT)
        result = process.wait(timeout=record.duration + 30)
        state = "complete" if result in (0, 255) and valid_video(path) else "failed"
        recorder.save(replace(record, state=state))
    except BaseException:
        if process is not None and process.poll() is None:
            interrupt_group(process.pid, signal.SIGKILL)
            try:
                process.wait(timeout=KILL_REAP_SECONDS)
            except subprocess.TimeoutExpired:
                print(
                    f"romper: ffmpeg {process.pid} did not end within "
                    f"{KILL_REAP_SECONDS}s of the kill, so this recorder is "
                    "settling the recording and leaving it to the host",
                    file=sys.stderr,
                )
        recorder.save(replace(record, state="failed"))
        raise
    finally:
        if fd is not None:
            os.close(fd)


if __name__ == "__main__":
    capture(recording_id(sys.argv[1]))

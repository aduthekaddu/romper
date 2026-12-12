"""The recorder a GUI run's turn is recorded by, as its own unit runs it.

This module is the program `romper-run-record-<artifact id>` runs, as root,
inside a transient unit bound to the run's display and to the run service. It
does one thing: open the artifact file, drop to the run account, and let ffmpeg
write the screen into the descriptor it was handed.

Two rules are why it is a module of its own rather than a branch of
`romper/record.py`. The file is opened `O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW` at
mode 0600 by root, inside a directory only root can read, and it is never
group `romper`; and ffmpeg is given `pipe:1` and no path at all, so the only
thing it can write is the one descriptor it inherited (Q12). The unit carries
no credential and no argument: every input is one checked entry of its
environment, so nothing a client, a worker or a run ever sent reaches this
process.

Nothing here writes the store. The daemon stops this unit at the turn's settle
and decides from the file itself whether the artifact is complete, which keeps
one writer for every artifact row.
"""

import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Self

# The account ffmpeg is dropped to. It is the account the display's own X
# server runs as, and the account every sandboxed worker runs as, so the
# recorder gets no reach of its own.
RUN_USER = "romper-run"
# The frame rate a run recording is taken at, as the desktop recorder's is.
FRAME_RATE = "15"
# How long the capture waits for ffmpeg past its own duration cap before it
# kills the process group.
EXIT_GRACE_SECONDS = 30
# How long it then waits for the group it killed to go. SIGKILL cannot be
# caught, so this is the moment a process already on its way out needs, not a
# chance to finish: a process stuck in the kernel is one nothing can reap, and
# a wait with no bound there would hold this unit active for as long as that
# lasts, with the turn's settle waiting on the unit. `romper/record.py` holds
# the same bound for the desktop recorder.
KILL_REAP_SECONDS = 30
# What the environment entries are called. Each one is read once, here.
PATH_KEY = "ROMPER_RUN_ARTIFACT"
DISPLAY_KEY = "ROMPER_RUN_DISPLAY"
AUTHORITY_KEY = "ROMPER_RUN_XAUTHORITY"
SCREEN_KEY = "ROMPER_RUN_SCREEN"
SECONDS_KEY = "ROMPER_RUN_SECONDS"
BYTES_KEY = "ROMPER_RUN_BYTES"

_DISPLAY_RE = re.compile(r":(?:[0-9]|[1-9][0-9]{1,2})")
_SCREEN_RE = re.compile(r"[1-9][0-9]{2,3}x[1-9][0-9]{2,3}")
# The largest length and the largest size one recording may be asked for. Both
# are upper bounds on what the configuration can set, not the setting itself.
MAX_SECONDS = 86_400
MAX_BYTES = 64 * 1024**3


def _whole(value: str, *, low: int, high: int) -> int:
    if not value.isdigit():
        raise ValueError("a capture bound is a whole number")
    number = int(value)
    if not low <= number <= high:
        raise ValueError(f"a capture bound must be from {low} to {high}")
    return number


@dataclass(frozen=True)
class CaptureRequest:
    """One capture, as its unit's environment names it: where to write, which
    screen to read, and the two bounds the file is held to."""

    path: Path
    display: str
    authority: Path
    screen: str
    seconds: int
    limit_bytes: int

    @classmethod
    def from_environ(cls, environ: dict[str, str]) -> Self:
        """Read and check every entry. A missing or malformed one refuses, so
        a recorder never starts against a request it only half understood."""
        try:
            path = Path(environ[PATH_KEY])
            display = environ[DISPLAY_KEY]
            authority = Path(environ[AUTHORITY_KEY])
            screen = environ[SCREEN_KEY]
            seconds = environ[SECONDS_KEY]
            limit_bytes = environ[BYTES_KEY]
        except KeyError as missing:
            raise ValueError(
                f"the capture environment has no {missing.args[0]}"
            ) from None
        if not path.is_absolute() or path.suffix != ".mp4" or ".." in path.parts:
            raise ValueError("a capture writes one absolute .mp4 path")
        if not authority.is_absolute() or ".." in authority.parts:
            raise ValueError("a capture reads one absolute authority path")
        if not _DISPLAY_RE.fullmatch(display):
            raise ValueError("a capture reads one local display")
        if not _SCREEN_RE.fullmatch(screen):
            raise ValueError("a capture takes a screen size like 1280x800")
        return cls(
            path=path,
            display=display,
            authority=authority,
            screen=screen,
            seconds=_whole(seconds, low=1, high=MAX_SECONDS),
            limit_bytes=_whole(limit_bytes, low=1024, high=MAX_BYTES),
        )


def capture_environment(request: CaptureRequest) -> dict[str, str]:
    """The entries one capture's unit is started with. `from_environ` reads
    exactly these, so one table is both halves."""
    return {
        PATH_KEY: str(request.path),
        DISPLAY_KEY: request.display,
        AUTHORITY_KEY: str(request.authority),
        SCREEN_KEY: request.screen,
        SECONDS_KEY: str(request.seconds),
        BYTES_KEY: str(request.limit_bytes),
    }


def as_run_user(argv: list[str], env: dict[str, str]) -> list[str]:
    """argv run as the run account with this environment and nothing else; as
    is when the caller is already not root, which is how a test drives it."""
    assignments = [f"{key}={value}" for key, value in sorted(env.items())]
    if os.geteuid() == 0:
        return [
            "setpriv",
            f"--reuid={RUN_USER}",
            f"--regid={RUN_USER}",
            "--clear-groups",
            "--no-new-privs",
            "--",
            "env",
            "-i",
            *assignments,
            *argv,
        ]
    return ["env", "-i", *assignments, *argv]


def capture_argv(request: CaptureRequest) -> list[str]:
    """What writes the recording: ffmpeg, dropped to the run account, bounded
    by the kernel's file-size limit and by its own, reading the one display it
    is entitled to and writing the descriptor it inherited.

    `pipe:1` is the whole output path it is given, so no name under the run's
    artifacts directory is ever in its reach.
    """
    return as_run_user(
        [
            "prlimit",
            f"--fsize={request.limit_bytes}",
            "--",
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "x11grab",
            "-video_size",
            request.screen,
            "-framerate",
            FRAME_RATE,
            "-i",
            request.display,
            "-t",
            str(request.seconds),
            "-fs",
            str(max(1024, request.limit_bytes - 65536)),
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
        {
            "DISPLAY": request.display,
            "XAUTHORITY": str(request.authority),
        },
    )


def interrupt_group(pid: int, number: int) -> None:
    """Pass a signal to ffmpeg's own process group, and read a group that has
    gone as ffmpeg having stopped itself.

    ffmpeg can finish between the moment this module reads whether it is
    running and the moment it passes the signal on, and the group of a process
    the kernel has reaped no longer exists: the kernel answers that there is
    no such process. The signal was for ffmpeg, which has stopped, so nothing
    is left to signal and nothing has failed. Letting the refusal out instead
    ends this program non-zero, which systemd records as a failed unit and the
    settle reads as a failed artifact.

    `romper/record.py` holds the same four lines for the desktop recorder.
    They stay apart because this module imports nothing of romper's: it is the
    program a root-owned unit runs, and the desktop recorder's module reaches
    the desktop, the display manager and the host (4.7, Q11).
    """
    try:
        os.killpg(pid, number)
    except ProcessLookupError:
        pass


def capture(request: CaptureRequest) -> None:
    """Record one turn's screen into the artifact file.

    The file is created here and only here: an existing path, a link, or a
    name this process cannot create refuses before ffmpeg is started, so a
    recorder can never append to or follow something another account left
    behind. A stop signal is passed to ffmpeg's own process group as an
    interrupt, which is what lets it finish the file it was writing.

    The stop is taken before the file is opened, because a turn can settle in
    the moment after its recording began. A capture that installed its
    handlers later would be killed by that signal instead of ending itself,
    which leaves the unit failed and can leave the ffmpeg it had just forked
    writing a file nothing is watching any more.
    """
    process: subprocess.Popen[bytes] | None = None
    stopping = False

    def interrupt(signum, frame) -> None:
        nonlocal stopping
        stopping = True
        if process is not None and process.poll() is None:
            interrupt_group(process.pid, signal.SIGINT)

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    fd = os.open(
        request.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    try:
        if os.geteuid() == 0:
            os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o600)
        if stopping:
            # Nothing was recorded, and nothing has to be stopped.
            return
        process = subprocess.Popen(
            capture_argv(request),
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if stopping:
            # The stop arrived while ffmpeg was being started, so the handler
            # had no process to pass it to.
            interrupt_group(process.pid, signal.SIGINT)
        process.wait(timeout=request.seconds + EXIT_GRACE_SECONDS)
    except BaseException:
        if process is not None and process.poll() is None:
            interrupt_group(process.pid, signal.SIGKILL)
            try:
                process.wait(timeout=KILL_REAP_SECONDS)
            except subprocess.TimeoutExpired:
                print(
                    f"romper: ffmpeg {process.pid} did not end within "
                    f"{KILL_REAP_SECONDS}s of the kill, so this recorder is "
                    "ending and leaving it to the host",
                    file=sys.stderr,
                )
        raise
    finally:
        os.close(fd)


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        raise ValueError("the recorder takes no arguments")
    capture(CaptureRequest.from_environ(dict(os.environ)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

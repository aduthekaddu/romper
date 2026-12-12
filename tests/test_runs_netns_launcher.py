"""The launcher that attaches a worker's way out, where it refuses to run.

`romper/runs/_netns_launcher.py` runs between the uid switch and bubblewrap and
binds itself to the process that started it, so a launch whose caller is killed
outright leaves no sandbox and no helper behind. What this file proves is the
case the kernel's parent-death signal cannot cover: a caller that was already
gone when the launch began.

No bubblewrap, no helper and no root: the launch is refused before either
program is started, so a stand-in for bubblewrap that writes a marker is enough
to show whether anything ran.
"""

import os
import sys
import time
from pathlib import Path

from romper.runs import launcher

NETNS_LAUNCHER = Path(launcher.__file__).with_name("_netns_launcher.py")
# How long the orphaned launch has to be reparented, to write its answer, and
# how often that is asked.
WAIT_SECONDS = 20.0
POLL_SECONDS = 0.02
# How long the child gives its caller to exit before it looks at its parent.
# The caller exits at once, so by then the child is already reparented, which
# is the hard case for the wait below and the one the launcher is here for.
SETTLE_SECONDS = 0.1
# A stand-in for bubblewrap: it records that it ran and exits, which is all
# this file needs to know whether the launch went ahead.
FAKE_SANDBOX = """\
#!/bin/sh
: > "{marker}"
"""
# The launch whose caller dies before it starts. It forks, the caller exits at
# once, and the child waits to be reparented before it becomes the launcher, so
# the launcher reads a parent that never started it. The caller's own pid is
# read before the fork: a child that asked for it afterwards would read the
# reaper whenever the caller had already exited, and then wait for a reparent
# that had happened before it ever looked.
ORPHAN_DRIVER = """\
import os
import sys
import time

netns, sandbox, answer = sys.argv[1:4]
caller = os.getpid()
if os.fork() != 0:
    os._exit(0)
time.sleep({settle})
deadline = time.monotonic() + {wait}
while os.getppid() == caller and time.monotonic() < deadline:
    time.sleep({poll})
with open(answer + ".ppid", "w", encoding="utf-8") as handle:
    handle.write(f"{{os.getppid()}}\\n")
errors = os.open(answer, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.dup2(errors, 2)
os.execv(
    sys.executable,
    [sys.executable, "-I", "-B", netns, "--helper", "/bin/true", "--", sandbox],
)
"""


def _wait_for(path: Path) -> str:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size:
            return path.read_text("utf-8")
        time.sleep(POLL_SECONDS)

    raise AssertionError(f"{path} was never written")


def test_a_launch_whose_caller_is_already_gone_starts_nothing(
    tmp_path: Path,
) -> None:
    """The parent-death signal binds this launch to whatever process the kernel
    has made its parent, so a caller that died between the fork and the bind
    would leave the signal pointed at the reaper: the sandbox and its helper
    would run with nothing watching them, and a login, which has no scope to
    end its tree, would hold an account token nothing reaps.

    So a launch whose parent is the reaper refuses before it starts bubblewrap
    at all.
    """
    marker = tmp_path / "sandbox-ran"
    sandbox = tmp_path / "fake-bwrap"
    sandbox.write_text(FAKE_SANDBOX.format(marker=marker), encoding="utf-8")
    sandbox.chmod(0o755)
    driver = tmp_path / "orphan_driver.py"
    driver.write_text(
        ORPHAN_DRIVER.format(
            settle=SETTLE_SECONDS, wait=WAIT_SECONDS, poll=POLL_SECONDS
        ),
        encoding="utf-8",
    )
    answer = tmp_path / "launcher.err"

    os.spawnv(
        os.P_WAIT,
        sys.executable,
        [
            sys.executable,
            "-I",
            "-B",
            str(driver),
            str(NETNS_LAUNCHER),
            str(sandbox),
            str(answer),
        ],
    )
    said = _wait_for(answer)

    reaper = (answer.parent / f"{answer.name}.ppid").read_text("utf-8").strip()
    assert reaper == "1", (
        f"this machine reparented the orphaned launch to {reaper}, not to the "
        "reaper, so the refusal under test cannot be reached here"
    )
    assert "the caller of this launch is already gone" in said, said
    assert not marker.exists(), "bubblewrap ran for a launch nobody was watching"

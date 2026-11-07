import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from romper import desktop
from romper.mcp.tools import DesktopTools

requires_systemd = pytest.mark.skipif(
    sys.platform != "linux"
    or os.geteuid() != 0
    or not Path("/run/systemd/system").is_dir()
    or not Path("/opt/romper/bin/romper").is_file(),
    reason="requires root on an installed Ubuntu systemd host",
)


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.setattr(
        desktop,
        "as_desktop_user",
        lambda argv, env: [
            "/usr/bin/env",
            "-i",
            *[f"{key}={value}" for key, value in env.items()],
            *argv,
        ],
    )
    return DesktopTools()


def python_command(source, *arguments):
    return "exec " + shlex.join([sys.executable, "-c", source, *map(str, arguments)])


def process_running(pid):
    result = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    state = result.stdout.strip()
    return result.returncode == 0 and bool(state) and not state.startswith("Z")


def wait_stopped(pid):
    deadline = time.monotonic() + 2
    while process_running(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


@pytest.fixture
def detached_command(tmp_path):
    source = """
import os
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
(root / 'parent.pid').write_text(str(os.getpid()))
reader, writer = os.pipe()
child = os.fork()
if child == 0:
    os.close(reader)
    (root / 'child.pid').write_text(str(os.getpid()))
    os.setsid()
    if sys.argv[2] == 'closed':
        for descriptor in (0, 1, 2):
            os.close(descriptor)
    os.write(writer, b'1')
    os.close(writer)
    time.sleep(30)
    os._exit(0)
os.close(writer)
assert os.read(reader, 1) == b'1'
os.close(reader)
"""
    try:
        yield lambda pipes: python_command(source, tmp_path, pipes)
    finally:
        pids = []
        for name in ("child.pid", "parent.pid"):
            path = tmp_path / name
            if not path.exists():
                continue
            pid = int(path.read_text())
            pids.append(pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid in pids:
            assert wait_stopped(pid), f"test cleanup left process {pid} running"


@requires_systemd
def test_exec_stops_detached_child_after_command_returns(
    tools, detached_command, tmp_path
):
    result = tools.exec(detached_command("closed"), cwd=str(tmp_path), timeout=5)

    assert result == {
        "returncode": 0,
        "stdout": "",
        "stderr": "",
        "truncated": False,
    }
    child = int((tmp_path / "child.pid").read_text())
    assert wait_stopped(child), f"detached child {child} survived command completion"


@requires_systemd
def test_exec_stops_detached_child_holding_pipes_after_timeout(
    tools, detached_command, tmp_path
):
    with pytest.raises(ValueError, match="exceeded its timeout"):
        tools.exec(detached_command("inherited"), cwd=str(tmp_path), timeout=1)

    child = int((tmp_path / "child.pid").read_text())
    assert wait_stopped(child), f"detached child {child} survived command timeout"


@requires_systemd
def test_exec_preserves_cwd_output_and_nonzero_status(tools, tmp_path):
    command = python_command(
        "import os, sys; print(os.getcwd()); print('failure', file=sys.stderr); "
        "sys.exit(7)"
    )

    result = tools.exec(command, cwd=str(tmp_path))

    assert result == {
        "returncode": 7,
        "stdout": f"{tmp_path.resolve()}\n",
        "stderr": "failure\n",
        "truncated": False,
    }


@requires_systemd
def test_exec_caps_each_output_stream(tools, tmp_path):
    command = python_command(
        "import sys; sys.stdout.write('a' * 131072); sys.stderr.write('b' * 131072)"
    )

    result = tools.exec(command, cwd=str(tmp_path))

    assert result == {
        "returncode": 0,
        "stdout": "a" * 65536,
        "stderr": "b" * 65536,
        "truncated": True,
    }

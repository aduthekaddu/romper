import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from romper import desktop
from romper.mcp import tools as tools_module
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


@pytest.fixture
def fake_exec(monkeypatch):
    calls = []
    state = SimpleNamespace(
        argv=None,
        options=None,
        status=7,
        setup_error=False,
        stop_status=0,
        query_status=0,
        query_output="LoadState=not-found\nControlGroup=\n",
        events="populated 0\nfrozen 0\n",
        manager_error=None,
        launcher_error=False,
    )

    class Pipe:
        def __init__(self, label, descriptor):
            self.label = label
            self.descriptor = descriptor

        def fileno(self):
            return self.descriptor

        def close(self):
            calls.append(f"close-{self.label}")

    class Process:
        pid = 12345
        returncode = None
        stdout = Pipe("stdout", 10)
        stderr = Pipe("stderr", 11)

        def poll(self):
            return self.returncode

        def wait(self, *, timeout):
            assert 0 < timeout <= 30
            calls.append("reap")
            if state.launcher_error:
                raise subprocess.TimeoutExpired("launcher", timeout)
            self.returncode = state.status
            return self.returncode

    class Selector:
        def __init__(self):
            self.keys = {}

        def __enter__(self):
            if state.setup_error:
                raise OSError("selector setup failed")
            return self

        def __exit__(self, *args):
            return False

        def register(self, pipe, event, label):
            self.keys[pipe] = SimpleNamespace(fileobj=pipe, data=label)

        def unregister(self, pipe):
            del self.keys[pipe]

        def get_map(self):
            return self.keys

        def select(self, timeout):
            return [(key, None) for key in self.keys.values()]

    def popen(argv, **options):
        state.argv = argv
        state.options = options
        return Process()

    def manager(argv, **options):
        assert options["timeout"] == tools_module.EXEC_CLEANUP_TIMEOUT
        assert options["stdin"] == subprocess.DEVNULL
        assert options["capture_output"]
        assert options["check"] is False
        calls.append(argv[1])
        if state.manager_error:
            raise state.manager_error
        if argv[1] == "stop":
            return subprocess.CompletedProcess(argv, state.stop_status, b"", b"")
        assert argv[1:3] == ["show", "--property=LoadState,ControlGroup"]
        return subprocess.CompletedProcess(
            argv, state.query_status, state.query_output, ""
        )

    real_read_text = Path.read_text

    def read_text(path, *args, **kwargs):
        if str(path).startswith("/sys/fs/cgroup/system.slice/romper-exec-"):
            assert path.name == "cgroup.events"
            return state.events
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", manager)
    monkeypatch.setattr(tools_module.selectors, "DefaultSelector", Selector)
    monkeypatch.setattr(os, "set_blocking", lambda *args: None)
    monkeypatch.setattr(os, "read", lambda *args: b"")
    monkeypatch.setattr(os, "killpg", lambda *args: calls.append("kill"))
    monkeypatch.setattr(Path, "read_text", read_text)
    return state, calls


def test_exec_uses_private_owned_scope_and_preserves_launcher(
    tools, tmp_path, fake_exec
):
    state, calls = fake_exec
    command = "printf '%s' \"$HOME private-command-value\"; exit 7"

    result = tools.exec(command, cwd=str(tmp_path), timeout=20)

    prefix, payload = (
        state.argv[: state.argv.index("--")],
        state.argv[state.argv.index("--") + 1 :],
    )
    assert set(prefix) == {
        "systemd-run",
        "--system",
        "--scope",
        "--quiet",
        "--collect",
        "--no-ask-password",
        "--expand-environment=no",
        "--description=romper exec",
        "--slice=system.slice",
        next(item for item in prefix if item.startswith("--unit=")),
        "--property=KillMode=control-group",
        "--property=KillSignal=SIGKILL",
        "--property=TimeoutStopSec=2",
        "--property=RuntimeMaxSec=30",
        "--property=BindsTo=romper-mcp.service",
        "--property=After=romper-mcp.service",
    }
    assert re.fullmatch(
        r"--unit=romper-exec-[a-f0-9]{32}\.scope",
        next(item for item in prefix if item.startswith("--unit=")),
    )
    assert all("private-command-value" not in item for item in prefix)
    assert payload == [
        "/usr/bin/env",
        "-i",
        "HOME=/home/romper",
        "USER=romper",
        "LOGNAME=romper",
        "PATH=/opt/romper/apps/bin:/usr/local/bin:/usr/bin:/bin",
        "LANG=C.UTF-8",
        "sh",
        "-c",
        command,
    ]
    assert state.options == {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": tmp_path.resolve(),
        "start_new_session": True,
    }
    assert result == {
        "returncode": 7,
        "stdout": "",
        "stderr": "",
        "truncated": False,
    }
    assert calls == ["reap", "reap", "stop", "show", "close-stdout", "close-stderr"]


def test_exec_reaps_before_scope_cleanup_after_selector_failure(
    tools, tmp_path, fake_exec
):
    state, calls = fake_exec
    state.setup_error = True

    with pytest.raises(OSError, match="selector setup failed"):
        tools.exec("true", cwd=str(tmp_path))

    assert calls == ["kill", "reap", "stop", "show", "close-stdout", "close-stderr"]


def test_exec_reaps_before_scope_cleanup_after_timeout(
    tools, tmp_path, fake_exec, monkeypatch
):
    _, calls = fake_exec
    clock = iter([0, 2])
    monkeypatch.setattr(tools_module.time, "monotonic", lambda: next(clock))

    with pytest.raises(ValueError, match="exceeded its timeout"):
        tools.exec("true", cwd=str(tmp_path), timeout=1)

    assert calls == ["kill", "reap", "stop", "show", "close-stdout", "close-stderr"]


def test_exec_still_stops_scope_when_launcher_reaping_fails(tools, tmp_path, fake_exec):
    state, calls = fake_exec
    state.setup_error = True
    state.launcher_error = True

    with pytest.raises(ValueError, match="launcher cleanup failed"):
        tools.exec("true", cwd=str(tmp_path))

    assert calls == ["kill", "reap", "stop", "show", "close-stdout", "close-stderr"]


@pytest.mark.parametrize(
    ("stop_status", "query_status", "query_output", "events"),
    [
        (1, 0, "LoadState=loaded\nControlGroup=\n", "populated 0\n"),
        (0, 1, "LoadState=not-found\nControlGroup=\n", "populated 0\n"),
        (0, 0, "LoadState=not-found\n", "populated 0\n"),
        (0, 0, "LoadState=not-found\ninvalid\n", "populated 0\n"),
        (0, 0, "LoadState=loaded\nControlGroup=/another-scope\n", "populated 0\n"),
        (0, 0, "LoadState=not-found\nControlGroup=\n", "populated 1\n"),
        (0, 0, "LoadState=not-found\nControlGroup=\n", "invalid\n"),
    ],
)
def test_exec_refuses_result_when_scope_cleanup_is_unconfirmed(
    tools, tmp_path, fake_exec, stop_status, query_status, query_output, events
):
    state, calls = fake_exec
    state.stop_status = stop_status
    state.query_status = query_status
    state.query_output = query_output
    state.events = events

    with pytest.raises(ValueError, match="command scope"):
        tools.exec("true", cwd=str(tmp_path))

    assert calls[-2:] == ["close-stdout", "close-stderr"]


def test_exec_accepts_failed_stop_only_for_confirmed_absent_scope(
    tools, tmp_path, fake_exec
):
    state, _ = fake_exec
    state.stop_status = 5

    assert tools.exec("true", cwd=str(tmp_path))["returncode"] == 7


def test_exec_does_not_reuse_scope_names(tools, tmp_path, fake_exec):
    state, _ = fake_exec
    tools.exec("true", cwd=str(tmp_path))
    first = next(item for item in state.argv if item.startswith("--unit="))

    tools.exec("true", cwd=str(tmp_path))

    assert next(item for item in state.argv if item.startswith("--unit=")) != first


@pytest.mark.parametrize(
    "error",
    [OSError("manager unavailable"), subprocess.TimeoutExpired("systemctl", 3)],
)
def test_exec_refuses_result_when_manager_cannot_be_reached(
    tools, tmp_path, fake_exec, error
):
    state, calls = fake_exec
    state.manager_error = error

    with pytest.raises(ValueError, match="scope cleanup could not be confirmed"):
        tools.exec("true", cwd=str(tmp_path))

    assert calls[-2:] == ["close-stdout", "close-stderr"]

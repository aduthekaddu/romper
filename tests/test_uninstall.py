import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def desktop_uninstall(tmp_path):
    state_path = tmp_path / "state.json"
    package = tmp_path / "romper"
    package.mkdir()
    (package / "__init__.py").touch()
    (tmp_path / "boundary.py").write_text(
        """import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

STATE = Path(os.environ["UNINSTALL_STATE"])


def read():
    return json.loads(STATE.read_text())


def write(state):
    STATE.write_text(json.dumps(state))


def create(state, name):
    state["recordings"][name] = "running"
    state["displays"].append(":" + str(78 + len(state["displays"])))


def snapshot(kind):
    state = read()
    state["events"].append("snapshot:" + kind)
    if kind == "recordings":
        result = [SimpleNamespace(id=key, state=value)
                  for key, value in state[kind].items()]
    else:
        result = [SimpleNamespace(display=value) for value in state[kind]]
    if state["mcp_running"]:
        create(state, "late-" + kind)
    write(state)
    return result


def systemctl(args):
    state = read()
    state["events"].append("systemctl:" + " ".join(args))
    if args == ["show", "-P", "LoadState", "romper-mcp.service"]:
        write(state)
        if state["fail_query"]:
            return 1
        print("loaded" if state["mcp_present"] else "not-found")
        return 0
    if args != ["stop", "romper-mcp.service"]:
        write(state)
        return 2
    if state["fail_stop"]:
        write(state)
        return 1
    create(state, "in-flight")
    state["mcp_running"] = False
    state["events"].append("mcp:stopped")
    write(state)
    return 0


if __name__ == "__main__":
    sys.exit(systemctl(sys.argv[1:]))
"""
    )
    (package / "record.py").write_text(
        """from boundary import read, snapshot, write


class Recorder:
    @classmethod
    def configured(cls):
        return cls()

    def list(self):
        return snapshot("recordings")

    def stop(self, recording):
        state = read()
        state["recordings"][recording] = "stopped"
        write(state)
"""
    )
    (package / "display.py").write_text(
        """from boundary import read, snapshot, write


class DisplayManager:
    def list(self):
        return snapshot("displays")

    def stop(self, display):
        state = read()
        state["displays"].remove(display)
        write(state)
"""
    )
    python = tmp_path / "opt/tools/romper/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        "#!/usr/bin/env bash\n"
        + shlex.quote(sys.executable)
        + " -c "
        + shlex.quote(
            f"import sys; sys.path.insert(0, {str(tmp_path)!r}); "
            "exec(compile(sys.stdin.read(), '<uninstall-cleanup>', 'exec'))"
        )
        + "\n"
    )
    python.chmod(0o755)
    source = (ROOT / "remote/uninstall.sh").read_text()
    after_guard = source.split("found=$(unowned)\n", 1)[1].split("\nfi\n", 1)[1]
    cleanup = after_guard.split("\nif [[ -f $ETC/fast-lane-serve.json ]]", 1)[
        0
    ].replace("/opt/romper", str(tmp_path / "opt"))
    script = tmp_path / "uninstall-cleanup.sh"
    script.write_text(
        "set -euo pipefail\n"
        f"ours_unit() {{ [[ $1 == romper-display{'@'}.service || "
        "($1 == romper-mcp.service && $MCP_OWNED == 1) ]]; }\n"
        'die() { printf "%s\\n" "$*" >&2; exit 1; }\n'
        "systemctl() { "
        + shlex.quote(sys.executable)
        + " "
        + shlex.quote(str(tmp_path / "boundary.py"))
        + ' "$@"; }\n'
        + cleanup
    )

    def run(*, owned=True, fail_stop=False, present=True, fail_query=False):
        state_path.write_text(
            json.dumps(
                {
                    "mcp_running": present,
                    "mcp_present": present,
                    "fail_stop": fail_stop,
                    "fail_query": fail_query,
                    "recordings": {"initial": "running"},
                    "displays": [":77", ":78"],
                    "events": [],
                }
            )
        )
        result = subprocess.run(
            ["bash", str(script)],
            env=os.environ
            | {"UNINSTALL_STATE": str(state_path), "MCP_OWNED": str(int(owned))},
            capture_output=True,
            text=True,
            check=False,
        )
        return result, json.loads(state_path.read_text())

    return run


def test_uninstall_stops_mcp_before_recording_and_display_snapshots(desktop_uninstall):
    result, state = desktop_uninstall()

    assert result.returncode == 0, result.stderr
    assert not state["mcp_running"], state
    assert state["recordings"] == {"initial": "stopped", "in-flight": "stopped"}
    assert state["displays"] == [":77"]
    events = state["events"]
    assert events.index("mcp:stopped") < events.index("snapshot:recordings")
    assert events.index("mcp:stopped") < events.index("snapshot:displays")


def test_uninstall_aborts_before_snapshots_when_mcp_stop_fails(desktop_uninstall):
    result, state = desktop_uninstall(fail_stop=True)

    assert result.returncode != 0, state
    assert state["mcp_running"]
    assert state["recordings"] == {"initial": "running"}
    assert state["displays"] == [":77", ":78"]
    assert not any(event.startswith("snapshot:") for event in state["events"])


def test_uninstall_does_not_stop_a_foreign_mcp_unit(desktop_uninstall):
    result, state = desktop_uninstall(owned=False)

    assert result.returncode == 0, result.stderr
    assert state["mcp_running"]
    assert not any("romper-mcp.service" in event for event in state["events"])


def test_uninstall_cleans_up_when_owned_mcp_unit_is_already_absent(desktop_uninstall):
    result, state = desktop_uninstall(present=False)

    assert result.returncode == 0, result.stderr
    assert state["recordings"] == {"initial": "stopped"}
    assert state["displays"] == [":77"]
    assert "systemctl:stop romper-mcp.service" not in state["events"]


def test_uninstall_aborts_before_snapshots_when_mcp_query_fails(desktop_uninstall):
    result, state = desktop_uninstall(fail_query=True)

    assert result.returncode != 0, state
    assert state["mcp_running"]
    assert state["recordings"] == {"initial": "running"}
    assert state["displays"] == [":77", ":78"]
    assert not any(event.startswith("snapshot:") for event in state["events"])
    assert "systemctl:stop romper-mcp.service" not in state["events"]

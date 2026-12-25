import json
import os
import shlex
import sqlite3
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


# The ownership gate of remote/uninstall.sh, read from the script itself: it
# removes nothing unless romper recorded creating every romper-named unit,
# root-access file, config folder and table on the host.
GATE = (ROOT / "remote/uninstall.sh").read_text().split("found=$(unowned)\n", 1)[1]
GATE = "found=$(unowned)\n" + GATE.split("\nfi\n", 1)[0] + "\nfi\n"


@pytest.mark.parametrize("unit", ["romper-runs.service", "romper-run-display@.service"])
def test_uninstall_refuses_a_runs_unit_romper_did_not_record(tmp_path, unit):
    """A unit of romper's name with no ownership record is somebody else's.
    A partial uninstall could leave passwordless root behind while looking
    complete, so the gate stops before the first removal."""
    from test_install_lib import run as run_lib

    units = tmp_path / "units"
    units.mkdir()
    (units / unit).write_text("[Unit]\n")

    result = run_lib(tmp_path, GATE + 'rm -f "$T/units/"*\necho removed\n')

    assert result.returncode == 1
    assert f"unit {unit}" in result.stderr
    assert "removed" not in result.stdout
    assert (units / unit).read_text() == "[Unit]\n"


RUN_SECRETS = (
    "runs-serve.lock",
    "secrets/runs-webhook.key",
    "secrets/runs/codex.json",
)


def _etc_with_run_secrets(tmp_path: Path) -> Path:
    etc = tmp_path / "etc"
    (etc / "secrets/runs").mkdir(parents=True)
    (etc / "secrets/runs-tokens").mkdir()
    (etc / "secrets/runs-tokens/proof.json").write_text("hash\n")
    for name in (*RUN_SECRETS, "romper.env", "nftables.nft", "romper.toml"):
        (etc / name).write_text("romper\n")
    return etc


def test_a_plain_uninstall_keeps_the_run_tokens_credentials_and_webhook_key(tmp_path):
    """3C and 3D read as if the uninstall removed the run credential file,
    the token store and the webhook key. It does not: `cleanup_etc` runs only
    on the `--cloudflare` path, and this one keeps /etc/romper (3F risk 5).
    """
    from test_runs_service_install import run_uninstall

    etc = _etc_with_run_secrets(tmp_path)

    result = run_uninstall(tmp_path)

    assert result.returncode == 0, result.stderr
    assert all((etc / name).read_text() == "romper\n" for name in RUN_SECRETS)
    assert (etc / "secrets/runs-tokens/proof.json").read_text() == "hash\n"
    assert (etc / "romper.toml").read_text() == "romper\n"
    # The two files the plain path does remove, and the line that says so.
    assert not (etc / "romper.env").exists()
    assert not (etc / "nftables.nft").exists()
    assert str(etc) in result.stdout


def test_the_cloudflare_uninstall_removes_the_run_serve_record_and_the_secrets(
    tmp_path,
):
    """The other path takes the Serve record, its lock, the webhook key and
    the run credentials with the rest of /etc/romper. The token store is not
    on its list, so the hashes outlive even this path."""
    from test_install_lib import run as run_lib

    etc = _etc_with_run_secrets(tmp_path)
    (etc / "runs-serve.json").write_text("romper\n")

    result = run_lib(tmp_path, 'own "$ETC" && cleanup_etc')

    assert result.returncode == 0, result.stderr
    assert not (etc / "runs-serve.json").exists()
    assert not any((etc / name).exists() for name in RUN_SECRETS)
    assert not (etc / "secrets/runs").exists()
    assert (etc / "secrets/runs-tokens/proof.json").read_text() == "hash\n"
    assert str(etc / "secrets/runs-tokens") in result.stdout


@pytest.mark.parametrize("linked", ["secrets/runs", "secrets"])
def test_the_cloudflare_uninstall_never_follows_a_link_out_of_etc(tmp_path, linked):
    """It removes credentials by pattern, so a folder that leads elsewhere
    would lose files romper never wrote."""
    from test_install_lib import run as run_lib

    etc = _etc_with_run_secrets(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (etc / linked).rename(elsewhere)
    (etc / linked).symlink_to(elsewhere)
    if linked == "secrets":
        # An empty folder of the same name is not romper's either.
        for path in (elsewhere / "runs").iterdir():
            path.unlink()
    kept = set(elsewhere.rglob("*"))

    result = run_lib(tmp_path, 'own "$ETC" && cleanup_etc')

    assert result.returncode == 0, result.stderr
    assert set(elsewhere.rglob("*")) == kept
    assert f"Kept {etc / linked}" in result.stdout


SECOND_DAEMON = """
import sys
from pathlib import Path
from romper.runs.layout import RunsLayout
from romper.runs.store import RunStore
RunStore(RunsLayout.local(Path(sys.argv[1]))).prepare_store()
"""


def test_a_reinstall_over_a_surviving_store_runs_no_migration(tmp_path):
    """A plain uninstall keeps the store, so the daemon that comes back with
    the reinstall opens one it did not create. It is already at this
    version, so no step runs: the v2 backfill would copy a run's snapshot
    onto a turn that has none, and that turn keeps its empty columns.
    """
    import sys

    from test_runs_transitions import _create, _store

    from romper.runs.store import SCHEMA_VERSION

    layout, runs = _store(tmp_path)
    turn_id = _create(runs, layout, "uninstallsurvivor")
    with sqlite3.connect(layout.database) as conn:
        conn.execute(
            "UPDATE runs SET revision_sha = ?, tree_sha = ?, snapshot_status = ?",
            ("a" * 40, "b" * 40, "verified"),
        )
    before = _store_state(layout.database, turn_id)
    assert before["version"] == SCHEMA_VERSION
    assert before["turn"] == (None, None)

    done = subprocess.run(
        [sys.executable, "-c", SECOND_DAEMON, str(layout.root)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert _store_state(layout.database, turn_id) == before


def _store_state(database: Path, turn_id: int) -> dict:
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return {
            "version": conn.execute("PRAGMA user_version").fetchone()[0],
            "turn": conn.execute(
                "SELECT revision_sha, tree_sha FROM turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone(),
            "run": conn.execute(
                "SELECT run_id, revision_sha, tree_sha, snapshot_status FROM runs"
            ).fetchall(),
            "tables": conn.execute(
                "SELECT name FROM sqlite_master ORDER BY name"
            ).fetchall(),
        }
    finally:
        conn.close()

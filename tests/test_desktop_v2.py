import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_mcp_server import call

pytest_plugins = ["test_mcp_server"]


@pytest.mark.parametrize("ports", [[], [18880, 18879]])
def test_display_firewall_defines_empty_and_populated_port_sets(tmp_path, ports):
    from dataclasses import asdict

    from romper.display import DisplayManager, DisplaySession
    from romper.provision import host

    manager = DisplayManager(directory=tmp_path)
    for number, port in enumerate(ports, start=78):
        record = DisplaySession(
            f":{number}",
            f"romper-display@{number}.service",
            "/run/romper",
            "/run/romper/Xauthority",
            port,
        )
        host.write_json(tmp_path / f"{number}.json", asdict(record))
    manager.write_firewall()
    definition = (tmp_path / "ports.nft").read_text()
    assert not re.search(r"elements\s*=\s*\{\s*\}", definition)
    elements = re.search(r"elements\s*=\s*\{([^}]*)\}", definition)
    emitted = (
        [int(value) for value in re.findall(r"\d+", elements[1])] if elements else []
    )
    assert emitted == sorted(ports)


def test_display_firewall_initialization_repairs_owned_stale_definition(tmp_path):
    from romper.display import DisplayManager

    path = tmp_path / "ports.nft"
    path.write_text("set display_ports { type inet_service; elements = { }; }\n")
    path.chmod(0o600)
    manager = DisplayManager(directory=tmp_path)
    manager.initialize_firewall()
    definition = path.read_text()
    assert not re.search(r"elements\s*=\s*\{\s*\}", definition)
    manager.initialize_firewall()
    assert path.read_text() == definition


@pytest.mark.parametrize("unsafe", ["symlink", "readable"])
def test_display_firewall_initialization_refuses_unsafe_definition(tmp_path, unsafe):
    from romper.display import DisplayManager

    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    path = directory / "ports.nft"
    target = tmp_path / "foreign.nft"
    target.write_text("foreign content")
    if unsafe == "symlink":
        path.symlink_to(target)
    else:
        path.write_text("foreign content")
        path.chmod(0o644)
    with pytest.raises(ValueError):
        DisplayManager(directory=directory).initialize_firewall()
    assert target.read_text() == "foreign content"
    assert path.read_text() == "foreign content"


@pytest.mark.parametrize(
    "relative",
    [
        "remote/units/romper-display@.service",
        "remote/units/romper-firewall.service",
        "remote/install.d/20-desktop.sh",
        "remote/uninstall.sh",
    ],
)
def test_desktop_host_hooks_use_the_installed_package_interpreter(relative):
    source = (Path(__file__).resolve().parents[1] / relative).read_text()
    assert "/opt/romper/bin/python" not in source
    assert "/opt/romper/tools/romper/bin/python" in source


def test_recording_process_uses_the_current_package_interpreter(tmp_path, monkeypatch):
    from romper.record import Recorder, RecordingPolicy

    monkeypatch.setattr("romper.record.DisplayManager.status", lambda *args: None)
    monkeypatch.setattr("romper.record.desktop.current_env", lambda **kwargs: {})
    commands = []

    def run(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, "")

    Recorder(
        directory=tmp_path, policy=RecordingPolicy(max_bytes=4 * 1024**2), runner=run
    ).start(":78", duration=10)
    assert commands[0][-5:] == [
        sys.executable,
        "-I",
        "-m",
        "romper.record",
        commands[0][-1],
    ]


@pytest.mark.parametrize(
    "failure", [OSError("cannot start"), subprocess.TimeoutExpired("systemd-run", 30)]
)
def test_failed_recording_start_releases_its_reservation(
    tmp_path, monkeypatch, failure
):
    from romper.record import Recorder, RecordingPolicy

    monkeypatch.setattr("romper.record.DisplayManager.status", lambda *args: None)
    monkeypatch.setattr("romper.record.desktop.current_env", lambda **kwargs: {})
    commands = []

    def run(argv, **kwargs):
        commands.append(argv)
        if argv[0] == "systemd-run":
            raise failure
        return subprocess.CompletedProcess(argv, 0, "")

    recorder = Recorder(
        directory=tmp_path, policy=RecordingPolicy(max_bytes=4 * 1024**2), runner=run
    )
    with pytest.raises(type(failure)):
        recorder.start(":78", duration=10)
    record = recorder.get(next(tmp_path.glob("*.json")).stem)
    assert record.state == "failed"
    assert commands[-1] == ["systemctl", "stop", f"romper-record-{record.id}.service"]


def test_new_recording_expires_oldest_completed_video_to_reserve_space(
    tmp_path, monkeypatch
):
    from romper.record import Recorder, Recording, RecordingPolicy

    monkeypatch.setattr("romper.record.DisplayManager.status", lambda *args: None)
    monkeypatch.setattr("romper.record.desktop.current_env", lambda **kwargs: {})

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "")

    recorder = Recorder(
        directory=tmp_path, policy=RecordingPolicy(max_bytes=4 * 1024**2), runner=run
    )
    for index, ident in enumerate("abcd"):
        ident *= 32
        (tmp_path / f"{ident}.mp4").write_bytes(b"x" * 1024**2)
        recorder.save(
            Recording(
                id=ident,
                display=":78",
                state="complete",
                started=time.time() - 10 + index,
                duration=10,
            )
        )
    started = recorder.start(":78", duration=10)
    assert started.state == "running"
    assert started.limit_bytes == 1024**2
    assert not (tmp_path / f"{'a' * 32}.mp4").exists()
    assert all((tmp_path / f"{ident * 32}.mp4").exists() for ident in "bcd")


def test_capture_records_the_selected_display_at_its_full_size(tmp_path, monkeypatch):
    from romper.record import Recorder, Recording, capture

    ident = "a" * 32
    recorder = Recorder(directory=tmp_path)
    recorder.save(Recording(ident, ":78", "running", time.time(), 10, 1024**2))
    monkeypatch.setattr("romper.record.Recorder.configured", lambda: recorder)
    monkeypatch.setattr(
        "romper.record.desktop.current_env", lambda **kwargs: {"DISPLAY": ":78"}
    )
    monkeypatch.setattr("romper.record.desktop.as_desktop_user", lambda argv, env: argv)
    monkeypatch.setattr(
        "romper.record.grp.getgrnam", lambda name: SimpleNamespace(gr_gid=0)
    )
    monkeypatch.setattr("romper.record.os.fchown", lambda *args: None)
    monkeypatch.setattr("romper.record.signal.signal", lambda *args: None)
    monkeypatch.setattr("romper.record.valid_video", lambda path: True)
    commands = []

    def run(argv, **kwargs):
        assert argv == ["xdotool", "getdisplaygeometry"]
        return subprocess.CompletedProcess(argv, 0, b"1025 769\n")

    class Encoder:
        def __init__(self, argv, **kwargs):
            commands.append(argv)

        def wait(self, **kwargs):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr("romper.record.subprocess.run", run)
    monkeypatch.setattr("romper.record.subprocess.Popen", Encoder)
    capture(ident)
    command = commands[0]
    assert command[command.index("-video_size") + 1] == "1025x769"
    assert command.index("-video_size") < command.index("-i")
    assert command[command.index("-vf") + 1] == "pad=ceil(iw/2)*2:ceil(ih/2)*2"


def test_exec_scope_refusal_and_audit_precedes_execution(endpoint):
    client, tokens, bearer, path, desktop = endpoint
    events = []

    def execute(**arguments):
        assert json.loads(path.read_text().splitlines()[-1])["tool"] == "exec"
        events.append(arguments)
        return {"returncode": 0, "stdout": "done", "stderr": ""}

    desktop.exec = execute
    request = {"name": "exec", "arguments": {"command": "printf done"}}
    response = call(client, bearer, "tools/call", request)
    assert response.json()["result"]["isError"]
    assert events == []
    elevated = tokens.add("elevated", scope="mcp,mcp:exec")
    response = call(client, elevated, "tools/call", request)
    assert not response.json()["result"].get("isError", False)
    assert events == [{"command": "printf done"}]


def test_a11y_reference_rejects_tree_and_window_changes():
    from romper.mcp.accessibility import Accessibility

    active = {"window": "123", "name": "Save"}
    actions = []

    def run(argv, display=":77"):
        if "getactivewindow" in argv:
            return active["window"].encode()
        if "snapshot" in argv:
            return json.dumps(
                {
                    "data": {
                        "tree": [
                            {"ref": "e1", "role": "button", "name": active["name"]}
                        ]
                    }
                }
            ).encode()
        actions.append(argv)
        return b'{"data":{"ok":true}}'

    backend = Accessibility(run, lambda display: {"ROMPER_DISPLAY_GENERATION": display})
    ref = backend.tree(":78")["controls"][0]["control_id"]
    backend.action(":78", ref, "click")
    assert len(actions) == 1
    active["name"] = "Delete"
    with pytest.raises(ValueError):
        backend.action(":78", ref, "click")
    active["name"] = "Save"
    active["window"] = "456"
    with pytest.raises(ValueError):
        backend.action(":78", ref, "click")
    assert len(actions) == 1


def test_exec_tokens_need_both_scopes_and_bulk_revoke_preserves_usage(tmp_path):
    from romper.mcp.tokens import Tokens

    tokens = Tokens(tmp_path / "tokens")
    ordinary = tokens.add("ordinary")
    elevated = tokens.add("elevated", scope="mcp,mcp:exec")
    usage = tokens.add("usage", scope="usage-sync")
    assert tokens.authenticate(ordinary, scope="mcp:exec") is None
    assert tokens.authenticate(elevated) == "elevated"
    assert tokens.authenticate(elevated, scope="mcp:exec") == "elevated"
    with pytest.raises(ValueError):
        tokens.add("exec-only", scope="mcp:exec")
    assert tokens.revoke_all() == 2
    assert tokens.authenticate(elevated) is None
    assert tokens.authenticate(usage, scope="usage-sync") == "usage"


def test_exec_audit_hashes_utf8_and_never_stores_command(tmp_path):
    from romper.mcp.audit import Audit

    path = tmp_path / "audit.jsonl"
    command = "printf 'नमस्ते'"
    Audit(path).record("client", "exec", {"command": command, "cwd": "/home/romper"})
    event = json.loads(path.read_text())
    assert command not in path.read_text()
    assert event["arguments"]["command"] == {
        "length": len(command.encode()),
        "sha256": hashlib.sha256(command.encode()).hexdigest(),
    }
    assert event["arguments"]["cwd"] == "/home/romper"


@pytest.mark.parametrize(
    "name",
    [
        "move",
        "double_click",
        "triple_click",
        "drag",
        "windows",
        "clipboard",
        "a11y_tree",
        "a11y_action",
    ],
)
def test_desktop_tool_schemas_select_display_and_reject_remote_displays(name):
    from romper.mcp.tools import TOOLS

    model = TOOLS[name].arguments
    assert model.model_fields["display"].default == ":77"
    with pytest.raises(ValueError):
        model.model_validate({"display": "example.com:0"})


def test_clipboard_and_a11y_values_are_redacted_even_on_invalid_calls(tmp_path):
    from romper.mcp.audit import Audit

    path = tmp_path / "audit.jsonl"
    for name in ("clipboard", "a11y_action"):
        Audit(path).record(
            "client", name, {"text": "private marker", "value": "private marker"}
        )
    assert "private marker" not in path.read_text()


def test_selected_display_keeps_its_own_bus_cookie_and_runtime(tmp_path):
    from romper import desktop

    for pid, display in ((101, ":77"), (102, ":78")):
        directory = tmp_path / str(pid)
        directory.mkdir()
        variables = {
            "DISPLAY": display,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/bus/{pid}",
            "XAUTHORITY": f"/run/romper/{pid}/Xauthority",
            "XDG_RUNTIME_DIR": f"/run/romper/{pid}",
        }
        if display == ":78":
            variables["CHROME_CONFIG_HOME"] = "/home/romper/.config/romper/displays/78"
        (directory / "environ").write_bytes(
            "".join(f"{key}={value}\0" for key, value in variables.items()).encode()
        )

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "101\n102\n")

    env = desktop.current_env(run, display=":78", proc=tmp_path)
    assert env["DISPLAY"] == ":78"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/bus/102"
    assert env["XAUTHORITY"] == "/run/romper/102/Xauthority"
    assert env["CHROME_CONFIG_HOME"] == "/home/romper/.config/romper/displays/78"
    with pytest.raises(desktop.DesktopError):
        desktop.current_env(run, display=":79", proc=tmp_path)


def test_display_lifecycle_refuses_primary_and_foreign_display(tmp_path):
    from romper.display import DisplayManager

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "")

    manager = DisplayManager(
        directory=tmp_path / "state", runner=run, x11=tmp_path / "x11"
    )
    with pytest.raises(ValueError):
        manager.stop(":77")
    with pytest.raises(ValueError):
        manager.stop(":78")
    assert not any("stop" in argv for argv in calls)


def test_display_start_is_idempotent_and_stop_removes_only_owned_state(tmp_path):
    from romper.display import DisplayManager

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["systemctl", "show"]:
            state = "inactive" if argv[-1] == "romper-desktop.service" else "active"
            return subprocess.CompletedProcess(argv, 0, state + "\n")
        return subprocess.CompletedProcess(argv, 0, "")

    manager = DisplayManager(
        directory=tmp_path / "state", runner=run, x11=tmp_path / "x11"
    )
    first = manager.start(":78")
    assert first.display == ":78"
    assert manager.start(":78") == first
    assert manager.status(":78").authority != Path("/run/romper/Xauthority")
    manager.stop(":78")
    assert not any(record.display == ":78" for record in manager.list())
    assert sum("start" in argv for argv in calls) == 1


def test_recorder_retention_preserves_active_recording(tmp_path):
    from romper.record import Recorder, Recording, RecordingPolicy

    recorder = Recorder(
        directory=tmp_path,
        policy=RecordingPolicy(max_duration=30, max_bytes=100, max_age=3600),
    )
    for ident, state, size in (("a" * 32, "complete", 70), ("b" * 32, "running", 60)):
        (tmp_path / f"{ident}.mp4").write_bytes(b"x" * size)
        recorder.save(
            Recording(id=ident, display=":78", state=state, started=1, duration=30)
        )
    recorder.prune()
    assert not (tmp_path / f"{'a' * 32}.mp4").exists()
    assert (tmp_path / f"{'b' * 32}.mp4").exists()


def test_recording_web_serves_byte_ranges_and_rejects_symlinks(tmp_path):
    from starlette.testclient import TestClient

    from romper.record import Recorder, Recording
    from romper.web.server import create_app

    recorder = Recorder(directory=tmp_path)
    ident = "a" * 32
    video = tmp_path / f"{ident}.mp4"
    video.write_bytes(b"0123456789")
    video.chmod(0o640)
    recorder.save(
        Recording(id=ident, display=":78", state="complete", started=1, duration=30)
    )
    with TestClient(create_app(recordings=recorder)) as client:
        response = client.get(
            f"/romper/recordings/{ident}.mp4",
            headers={"host": "localhost", "range": "bytes=2-5"},
        )
        assert response.status_code == 206
        assert response.content == b"2345"
        foreign = tmp_path / "foreign"
        foreign.write_bytes(b"foreign content")
        video.unlink()
        video.symlink_to(foreign)
        assert (
            client.get(
                f"/romper/recordings/{ident}.mp4", headers={"host": "localhost"}
            ).status_code
            == 404
        )
        assert foreign.read_bytes() == b"foreign content"


def test_a11y_reference_rejects_a_recreated_display_with_identical_tree():
    from romper.mcp.accessibility import Accessibility

    generation = ["first"]
    actions = []

    def run(argv, display):
        if "getactivewindow" in argv:
            return b"123"
        if "snapshot" in argv:
            return b'{"data":{"tree":[{"ref":"e1","name":"Save","role":"button"}]}}'
        actions.append(argv)
        return b'{"ok":true}'

    backend = Accessibility(
        run, lambda display: {"ROMPER_DISPLAY_GENERATION": generation[0]}
    )
    ref = backend.tree(":78")["controls"][0]["control_id"]
    generation[0] = "second"
    with pytest.raises(ValueError):
        backend.action(":78", ref, "click")
    assert actions == []


def test_recorder_requires_a_decodable_video_before_completion(tmp_path):
    from romper.record import valid_video

    path = tmp_path / "capture.mp4"
    path.write_bytes(b"not a video")

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, b"", b"invalid data")

    assert not valid_video(path, runner=run)


@pytest.mark.parametrize("frames,duration", [("0", "1"), ("1", "0"), ("N/A", "1")])
def test_recorder_refuses_a_video_without_decoded_frames_or_duration(
    tmp_path, frames, duration
):
    from romper.record import valid_video

    def run(argv, **kwargs):
        data = {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1024,
                    "height": 768,
                    "nb_read_frames": frames,
                }
            ],
            "format": {"duration": duration},
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(data).encode())

    assert not valid_video(tmp_path / "capture.mp4", runner=run)


def test_failed_stream_firewall_add_does_not_remove_an_existing_rule(
    tmp_path, monkeypatch
):
    from romper.display import DisplayManager

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 1 if argv[:3] == ["nft", "add", "element"] else 0, ""
        )

    class PortProbe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, address):
            pass

    monkeypatch.setattr("romper.display.socket.socket", PortProbe)
    manager = DisplayManager(
        directory=tmp_path / "state", runner=run, x11=tmp_path / "x11"
    )
    with pytest.raises(ValueError):
        manager.start(":78", stream_port=18880)
    assert not any(
        argv[0] == "nft" and argv[1] in ("delete", "destroy") and argv[2] == "element"
        for argv in calls
    )


@pytest.mark.parametrize("cleanup_failure", ["stop", "firewall"])
def test_failed_display_start_retains_ownership_until_cleanup_finishes(
    tmp_path, monkeypatch, cleanup_failure
):
    from romper.display import DisplayManager

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        failed = argv[:3] == [
            "systemctl",
            "start",
            f"romper-display-stream@{78}.service",
        ]
        failed |= cleanup_failure == "stop" and argv[:2] == ["systemctl", "stop"]
        failed |= (
            cleanup_failure == "firewall"
            and argv[0] == "nft"
            and argv[1] in ("delete", "destroy")
            and argv[2] == "element"
        )
        output = ""
        if argv == ["nft", "-j", "list", "sets", "inet"]:
            output = json.dumps(
                {
                    "nftables": [
                        {
                            "set": {
                                "family": "inet",
                                "table": "romper",
                                "name": "display_ports",
                            }
                        }
                    ]
                }
            )
        return subprocess.CompletedProcess(argv, int(failed), output)

    class PortProbe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, address):
            pass

    monkeypatch.setattr("romper.display.socket.socket", PortProbe)
    state = tmp_path / "state"
    manager = DisplayManager(directory=state, runner=run, x11=tmp_path / "x11")

    with pytest.raises(ValueError):
        manager.start(":78", stream_port=18880)

    assert json.loads((state / "78.json").read_text())["stream_port"] == 18880
    assert (state / "78.env").exists()
    assert "18880" in (state / "ports.nft").read_text()
    if cleanup_failure == "stop":
        assert not any(
            argv[0] == "nft"
            and argv[1] in ("delete", "destroy")
            and argv[2] == "element"
            for argv in calls
        )


def test_display_start_retry_requires_its_optional_stream_to_start(
    tmp_path, monkeypatch
):
    from romper.display import DisplayManager

    stream_healthy = [True]

    def run(argv, **kwargs):
        if argv[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(argv, 0, "active\n")
        failed = (
            argv[:3] == ["systemctl", "start", f"romper-display-stream@{78}.service"]
            and not stream_healthy[0]
        )
        return subprocess.CompletedProcess(argv, int(failed), "")

    class PortProbe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, address):
            pass

    monkeypatch.setattr("romper.display.socket.socket", PortProbe)
    manager = DisplayManager(
        directory=tmp_path / "state", runner=run, x11=tmp_path / "x11"
    )
    first = manager.start(":78", stream_port=18880)
    stream_healthy[0] = False
    with pytest.raises(ValueError):
        manager.start(":78")
    stream_healthy[0] = True
    assert manager.start(":78") == first

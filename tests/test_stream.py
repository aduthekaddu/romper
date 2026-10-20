import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
REMOTE = ROOT / "remote"


def load(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


web = load(REMOTE / "stream" / "web.py")
launch = load(REMOTE / "stream" / "selkies_launch.py")


# romper's copy of the Selkies web client


@pytest.fixture
def client(tmp_path):
    source = tmp_path / "selkies_web"
    (source / "assets").mkdir(parents=True)
    (source / "__pycache__").mkdir()
    (source / "__init__.py").write_text("")
    (source / "index.html").write_bytes(b"<html><head><title>x</title></head></html>")
    (source / "assets" / "selkies-core-abc.js").write_bytes(b"a;" + web.MAC_OLD + b"b;")
    return source


def test_web_copy_sends_mac_command_as_control_and_caps_the_screen(client, tmp_path):
    dest = tmp_path / "web"
    web.build(client, dest, 3840, 2160)
    core = (dest / "assets" / "selkies-core-abc.js").read_bytes()
    assert web.MAC_NEW in core and web.MAC_OLD not in core
    index = (dest / "index.html").read_bytes()
    assert index.startswith(b'<html><head><script src="./romper-screen.js"></script>')
    screen = (dest / "romper-screen.js").read_text()
    assert "const maxWidth = 3840;" in screen and "const maxHeight = 2160;" in screen
    assert not (dest / "__pycache__").exists() and not (dest / "__init__.py").exists()
    assert web.MAC_OLD in (client / "assets" / "selkies-core-abc.js").read_bytes()


def test_web_copy_refuses_a_client_it_does_not_recognise(client, tmp_path):
    (client / "assets" / "selkies-core-abc.js").write_bytes(b"something new")
    with pytest.raises(SystemExit, match="changed"):
        web.build(client, tmp_path / "web", 3840, 2160)


# The resize clamp in front of Selkies


def module(name: str, **attributes) -> types.ModuleType:
    fake = types.ModuleType(name)
    fake.__dict__.update(attributes)
    return fake


@pytest.mark.parametrize(
    ("size", "fitted"),
    [
        ((1280, 800), (1280, 800)),
        ((3840, 2160), (3840, 2160)),
        ((5660, 3212), (3806, 2160)),
        ((7680, 1000), (3840, 500)),
        ((4080, 4080), (2160, 2160)),
    ],
)
def test_sizes_fit_the_maximum_and_keep_their_shape(size, fitted):
    assert launch.fit(*size, 3840, 2160) == fitted


def test_the_launcher_clamps_resizes_and_the_first_size(monkeypatch):
    def parse_resize_dims(res_str):
        width, height = (int(v) for v in res_str.split("x"))
        return min(width, 7680) & ~1, min(height, 4320) & ~1

    class DataStreamingServer:
        def _parse_settings_payload(self, payload):
            width, height = (int(v) for v in payload.split("x"))
            return {"initialClientWidth": width, "initialClientHeight": height}

    display_utils = module("selkies.display_utils", parse_resize_dims=parse_resize_dims)
    webrtc = module("selkies.webrtc_mode", parse_resize_dims=parse_resize_dims)
    sockets = module(
        "selkies.websockets_mode",
        parse_resize_dims=parse_resize_dims,
        DataStreamingServer=DataStreamingServer,
    )
    package = module(
        "selkies",
        display_utils=display_utils,
        webrtc_mode=webrtc,
        websockets_mode=sockets,
    )
    monkeypatch.setitem(sys.modules, "selkies", package)

    launch.clamp(3840, 2160)
    assert sockets.parse_resize_dims("5660x3212") == (3806, 2160)
    assert webrtc.parse_resize_dims("1280x800") == (1280, 800)
    parsed = DataStreamingServer()._parse_settings_payload("8000x4000")
    assert (parsed["initialClientWidth"], parsed["initialClientHeight"]) == (3840, 1920)


def test_the_launcher_refuses_a_selkies_it_does_not_recognise(monkeypatch):
    package = module(
        "selkies",
        display_utils=module("selkies.display_utils", parse_resize_dims=lambda s: None),
        webrtc_mode=module("selkies.webrtc_mode", parse_resize_dims=lambda s: None),
        websockets_mode=module("selkies.websockets_mode"),
    )
    monkeypatch.setitem(sys.modules, "selkies", package)
    with pytest.raises(SystemExit, match="parse_resize_dims"):
        launch.clamp(3840, 2160)

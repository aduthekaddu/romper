import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("custom_xdg", [False, True], ids=["defaults", "custom-xdg"])
def test_extra_displays_share_app_state_after_runtime_restart(tmp_path, custom_xdg):
    home = tmp_path / "home"
    config = home / ".config"
    data = home / ".local/share"
    overrides = {}
    if custom_xdg:
        config = tmp_path / "persistent-config"
        data = tmp_path / "persistent-data"
        overrides = {"XDG_CONFIG_HOME": str(config), "XDG_DATA_HOME": str(data)}
    for directory, value in ((config, "owner-config"), (data, "owner-data")):
        directory.mkdir(parents=True)
        (directory / "app-state").write_text(value)

    app = tmp_path / "app.py"
    app.write_text(
        """import json
import os
import sys
from pathlib import Path

home = Path.home()
directories = [
    Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")),
    Path(os.environ.get("XDG_DATA_HOME", home / ".local/share")),
]
state = [directory / "app-state" for directory in directories]
print(json.dumps({
    "saved": [path.read_text() if path.exists() else None for path in state],
    "session": {name: os.environ[name] for name in (
        "DISPLAY", "XDG_RUNTIME_DIR", "XAUTHORITY", "AGENT_DESKTOP_HOME",
    )},
}))
for directory, path, kind in zip(directories, state, ("config", "data")):
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(sys.argv[1] + "-" + kind)
"""
    )
    session = Path(__file__).resolve().parents[1] / "remote/desktop/session.sh"
    setup, separator, _ = session.read_text().partition("\nxauth ")
    assert separator, "The app must inherit the setup before X server startup."

    def launch(display, value):
        runtime = tmp_path / f"display-{display}"
        runtime.mkdir(exist_ok=True)
        result = subprocess.run(
            [
                "/bin/bash",
                "-c",
                'mcookie() { printf "%032d\\n" 1; }\n' + setup + '\nexec "$@"',
                "session-test",
                sys.executable,
                "-I",
                str(app),
                value,
            ],
            env={
                "HOME": str(home),
                "ROMPER_DISPLAY": f":{display}",
                "ROMPER_RUNTIME": str(runtime),
                "ROMPER_MAX_WIDTH": "1280",
                "ROMPER_MAX_HEIGHT": "720",
                "ROMPER_ISOLATED": "true",
                **overrides,
            },
            check=True,
            capture_output=True,
            text=True,
        )
        observed = json.loads(result.stdout)
        assert observed["session"] == {
            "DISPLAY": f":{display}",
            "XDG_RUNTIME_DIR": str(runtime),
            "XAUTHORITY": str(runtime / "Xauthority"),
            "AGENT_DESKTOP_HOME": str(runtime / "agent-desktop"),
        }
        assert (runtime / "Xauthority").is_file()
        assert (runtime / "agent-desktop").stat().st_mode & 0o777 == 0o700
        return observed["saved"]

    first = launch(78, "updated")
    other = launch(79, "other")
    shutil.rmtree(tmp_path / "display-78")
    restarted = launch(78, "restarted")

    assert first == ["owner-config", "owner-data"]
    assert other == ["updated-config", "updated-data"]
    assert restarted == ["other-config", "other-data"]
    assert (config / "app-state").read_text() == "restarted-config"
    assert (data / "app-state").read_text() == "restarted-data"

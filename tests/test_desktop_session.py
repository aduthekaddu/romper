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
    "chrome_config": os.environ.get("CHROME_CONFIG_HOME"),
}))
for directory, path, kind in zip(directories, state, ("config", "data")):
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(sys.argv[1] + "-" + kind)
"""
    )
    session = Path(__file__).resolve().parents[1] / "remote/desktop/session.sh"
    setup, separator, _ = session.read_text().partition("\nXvfb ")
    assert separator, "The app must inherit the setup before X server startup."

    def launch(display, value, generation):
        runtime = tmp_path / f"display-{display}"
        runtime.mkdir(exist_ok=True)
        result = subprocess.run(
            [
                "/bin/bash",
                "-c",
                'mcookie() { printf "%032d\\n" "$TEST_GENERATION"; }\n'
                "xauth() { :; }\n" + setup + '\nexec "$@"',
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
                "TEST_GENERATION": str(generation),
                **overrides,
            },
            check=True,
            capture_output=True,
            text=True,
        )
        observed = json.loads(result.stdout)
        session = observed["session"]
        assert session["DISPLAY"] == f":{display}"
        assert session["XDG_RUNTIME_DIR"] == str(runtime)
        authority = Path(session["XAUTHORITY"])
        assert authority.is_file()
        assert (runtime / "Xauthority").resolve() == authority
        assert session["AGENT_DESKTOP_HOME"] == str(runtime / "agent-desktop")
        assert (runtime / "agent-desktop").stat().st_mode & 0o777 == 0o700
        return observed["saved"], authority, observed["chrome_config"]

    _, primary_authority, primary_chrome = launch(77, "primary", 1)
    _, restarted_primary, _ = launch(77, "primary", 2)
    first, first_authority, first_chrome = launch(78, "updated", 3)
    other, _, other_chrome = launch(79, "other", 4)
    shutil.rmtree(tmp_path / "display-78")
    restarted, restarted_authority, restarted_chrome = launch(78, "restarted", 5)

    assert primary_chrome is None
    assert first_chrome and other_chrome and first_chrome != other_chrome
    assert restarted_chrome == first_chrome
    assert primary_authority != restarted_primary
    assert not primary_authority.exists()
    assert first_authority != restarted_authority
    assert first == ["primary-config", "primary-data"]
    assert other == ["updated-config", "updated-data"]
    assert restarted == ["other-config", "other-data"]
    assert (config / "app-state").read_text() == "restarted-config"
    assert (data / "app-state").read_text() == "restarted-data"

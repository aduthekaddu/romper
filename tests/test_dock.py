import subprocess
from pathlib import Path

import pytest
from test_catalog import ROOT

from romper import catalog, desktop, dock

# -- the dock -----------------------------------------------------------------


class FakeXfconf(dock.Xfconf):
    def __init__(self, ids, plugins, items=None):
        self.ids = ids
        self.types = plugins
        self.plugin_items = items or {}
        self.restarts = 0

    def plugin_ids(self):
        return None if self.ids is None else list(self.ids)

    def plugins(self):
        return dict(self.types)

    def items(self, plugin):
        return self.plugin_items.get(plugin, [])

    def set_plugin_ids(self, ids):
        self.ids = list(ids)

    def add_launcher(self, plugin, entry):
        self.types[plugin] = "launcher"
        self.plugin_items[plugin] = [str(entry)]

    def set_items(self, plugin, items):
        self.plugin_items[plugin] = list(items)

    def remove_plugin(self, plugin):
        self.types.pop(plugin)
        self.plugin_items.pop(plugin, None)


def slice2_panel():
    types = {10: "launcher", 11: "launcher", 12: "launcher", 13: "separator"}
    return FakeXfconf([10, 11, 12, 13, 14], types | {14: "tasklist", 1: "whiskermenu"})


def test_the_dock_gets_launchers_after_its_own_in_catalog_order(tmp_path):
    xfconf = slice2_panel()
    state = tmp_path / "dock.json"
    assert dock.sync(["chrome", "codex"], xfconf, state=state, launchers=tmp_path)
    assert xfconf.ids == [10, 11, 12, 15, 16, 13, 14]
    assert xfconf.plugin_items[15] == [str(dock.APPLICATIONS / "romper-chrome.desktop")]
    assert not dock.sync(["chrome", "codex"], xfconf, state=state, launchers=tmp_path)


def test_a_launcher_the_owner_removed_stays_removed(tmp_path):
    xfconf = slice2_panel()
    state = tmp_path / "dock.json"
    dock.sync(["chrome"], xfconf, state=state, launchers=tmp_path)
    xfconf.ids.remove(15)
    xfconf.remove_plugin(15)
    assert not dock.sync(["chrome"], xfconf, state=state, launchers=tmp_path)
    assert 15 not in xfconf.ids


def test_removing_an_app_takes_away_only_its_own_launcher(tmp_path):
    xfconf = slice2_panel()
    state = tmp_path / "dock.json"
    dock.sync(["chrome", "codex"], xfconf, state=state, launchers=tmp_path)
    # The panel copies the entry into launcher-16 and rewrites its items.
    copy_dir = tmp_path / "launcher-16"
    copy_dir.mkdir()
    (copy_dir / "1234.desktop").write_text("[Desktop Entry]\nX-Romper-App=codex\n")
    xfconf.plugin_items[16] = ["1234.desktop"]
    assert dock.sync(["chrome"], xfconf, state=state, launchers=tmp_path)
    assert xfconf.ids == [10, 11, 12, 15, 13, 14]
    assert not copy_dir.exists()


def test_a_reused_plugin_number_is_left_alone(tmp_path):
    xfconf = slice2_panel()
    state = tmp_path / "dock.json"
    dock.sync(["chrome"], xfconf, state=state, launchers=tmp_path)
    # The owner removed romper's launcher and added a clock that got 15.
    xfconf.remove_plugin(15)
    xfconf.types[15] = "clock"
    assert not dock.sync([], xfconf, state=state, launchers=tmp_path)
    assert xfconf.types[15] == "clock" and 15 in xfconf.ids


def test_no_dock_means_no_change(tmp_path):
    xfconf = FakeXfconf(None, {})
    assert not dock.sync(
        ["chrome"], xfconf, state=tmp_path / "d.json", launchers=tmp_path
    )


# -- launching ---------------------------------------------------------------


class FakeProcess:
    def __init__(self, exits_after: int | None):
        self.polls = 0
        self.exits_after = exits_after

    def poll(self):
        self.polls += 1
        if self.exits_after is not None and self.polls >= self.exits_after:
            return 0
        return None


def run_launch(sequence, exits_after=None, wait=5):
    """Launch chrome while xdotool reports each entry of sequence in turn."""
    recipe = catalog.load(ROOT / "catalog")["chrome"]
    reports = iter(sequence)
    started = []

    def runner(argv, **kwargs):
        windows = next(reports, sequence[-1])
        return subprocess.CompletedProcess(
            argv, 0, stdout="\n".join(windows), stderr=""
        )

    def popen(argv, **kwargs):
        started.append(argv)
        return FakeProcess(exits_after)

    ticks = iter(range(1000))
    window = desktop.launch(
        recipe,
        Path("/unused"),
        {"DISPLAY": ":77"},
        wait=wait,
        runner=runner,
        popen=popen,
        sleep=lambda seconds: None,
        clock=lambda: next(ticks),
    )
    return window, started


def test_launch_returns_the_new_window():
    window, started = run_launch([["1"], ["1"], ["1", "2"]])
    assert window == "2"
    assert "google-chrome-stable" in started[0][-1]


def test_an_app_that_hands_the_launch_to_its_running_instance_counts():
    window, _ = run_launch([["1"], ["1"]], exits_after=1)
    assert window == "1"


def test_no_window_is_an_error():
    with pytest.raises(desktop.DesktopError, match="no window"):
        run_launch([[], []], wait=3)


def test_a_stale_romper_file_does_not_make_the_owner_s_launcher_romper_s(tmp_path):
    xfconf = slice2_panel()
    state = tmp_path / "dock.json"
    dock.sync(["chrome", "codex"], xfconf, state=state, launchers=tmp_path)
    folder = tmp_path / "launcher-16"
    folder.mkdir()
    (folder / "1234.desktop").write_text("[Desktop Entry]\nX-Romper-App=codex\n")
    (folder / "5678.desktop").write_text("[Desktop Entry]\nName=Mine\n")
    # The owner pointed the launcher at their own entry; romper's file stays.
    xfconf.plugin_items[16] = ["5678.desktop"]
    assert not dock.sync(["chrome"], xfconf, state=state, launchers=tmp_path)
    assert 16 in xfconf.ids and (folder / "5678.desktop").exists()


def test_an_item_the_owner_added_keeps_the_launcher(tmp_path):
    xfconf = slice2_panel()
    state = tmp_path / "dock.json"
    dock.sync(["chrome", "codex"], xfconf, state=state, launchers=tmp_path)
    folder = tmp_path / "launcher-16"
    folder.mkdir()
    (folder / "1234.desktop").write_text("[Desktop Entry]\nX-Romper-App=codex\n")
    (folder / "5678.desktop").write_text("[Desktop Entry]\nName=Mine\n")
    xfconf.plugin_items[16] = ["1234.desktop", "5678.desktop"]
    assert dock.sync(["chrome"], xfconf, state=state, launchers=tmp_path)
    assert 16 in xfconf.ids
    assert xfconf.plugin_items[16] == ["5678.desktop"]
    assert not (folder / "1234.desktop").exists()
    assert (folder / "5678.desktop").exists()

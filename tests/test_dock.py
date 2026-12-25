import argparse
import fcntl
import shutil
import subprocess
from pathlib import Path

import pytest
from test_catalog import ROOT

from romper import catalog, desktop, dock
from romper.commands import apps as apps_command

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


# -- restarting the panel ------------------------------------------------------

MANAGER = "local/HOSTNAME:@/tmp/.ICE-unix/40"
ENV = {
    "DISPLAY": ":77",
    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/romper/bus",
    "HOME": "/home/romper",
}


PF_EXITING = 0x4


def assignments(argv):
    return dict(arg.split("=", 1) for arg in argv if "=" in arg)


def hang(argv, **kwargs):
    """A command that never returns: subprocess.run raises once its timeout
    passes, and without one it would wait for good."""
    if "timeout" not in kwargs:
        raise AssertionError(f"{argv} never returns and nothing stops it")
    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])


class FakePanels:
    """The romper user's xfce4-panel processes as pgrep, /proc and the
    panel's own commands show them, with xfce4-panel 4.18's rules: a panel
    that starts while another holds its display's session bus quits at once,
    --restart has the old panel start the new one before it exits, and
    --restart with no panel running becomes the panel and does not return.
    A panel told to quit exits exit_takes seconds later, or never when None,
    and --quit exits with quit_status. With exiting, a panel told to quit
    spends those seconds exiting: the kernel marks it PF_EXITING, its
    environment cannot be read, and it still holds its session bus.
    A fresh start brings up `starts` panels, each of which quits `lasts`
    seconds later, or never when None; with respawns the session starts
    each one again at once, as it does a panel that crashes. The commands
    in `hangs`, such as
    pgrep or --quit, never return. pgrep fails with scan_error when set, and
    also lists the pids added with other() and gone()."""

    def __init__(
        self,
        tmp,
        *,
        exit_takes=1.0,
        quit_status=0,
        exiting=False,
        starts=1,
        lasts=None,
        respawns=False,
        hangs=(),
    ):
        self.proc = tmp / "proc"
        self.runtime = tmp / "run"
        self.proc.mkdir()
        self.runtime.mkdir()
        self.exit_takes = exit_takes
        self.quit_status = quit_status
        self.exiting = exiting
        self.starts = starts
        self.lasts = lasts
        self.respawns = respawns
        self.crashing = set()
        self.hangs = hangs
        self.now = 0.0
        self.envs = {}
        self.exits = {}
        self.others = []
        self.scan_error = None
        self.next_pid = 500

    def entry(self, environ, state="S", flags=0):
        """A new pid's /proc entry; environ None makes it unreadable."""
        pid = self.next_pid
        self.next_pid += 1
        (self.proc / str(pid)).mkdir()
        self.write(pid, environ, state, flags)
        return pid

    def write(self, pid, environ, state, flags):
        path = self.proc / str(pid)
        if environ is None:
            (path / "environ").unlink(missing_ok=True)
            (path / "environ").mkdir(exist_ok=True)
        else:
            (path / "environ").write_bytes(environ)
        (path / "stat").write_text(
            f"{pid} (xfce4-panel) {state} 1 {pid} {pid} 0 -1 {flags} 0 0\n"
        )

    def run(self, display=":77", manager=MANAGER):
        env = {"DISPLAY": display, "DBUS_SESSION_BUS_ADDRESS": f"bus-{display}"}
        if manager:
            env["SESSION_MANAGER"] = manager
        pid = self.entry(b"".join(f"{k}={v}\0".encode() for k, v in env.items()))
        self.envs[pid] = env
        return pid

    def other(self, environ=None, state="S", flags=0):
        """An xfce4-panel process that holds no display's bus, such as a
        zombie (state Z)."""
        pid = self.entry(environ, state, flags)
        self.others.append(pid)
        return pid

    def gone(self):
        """A pid pgrep lists that has exited before /proc is read."""
        self.others.append(self.next_pid)
        self.next_pid += 1

    def running(self, display=None):
        while due := sorted(
            (at, pid) for pid, at in self.exits.items() if self.now >= at
        ):
            at, pid = due[0]
            del self.exits[pid]
            env = self.envs.pop(pid)
            shutil.rmtree(self.proc / str(pid))
            if self.respawns and pid in self.crashing:
                self.crash_later(
                    self.run(env["DISPLAY"], env.get("SESSION_MANAGER")), at
                )
        return [
            pid
            for pid, env in sorted(self.envs.items())
            if display in (None, env["DISPLAY"])
        ]

    def start(self, display, manager, count=1):
        if not self.running(display):
            for _ in range(count):
                pid = self.run(display, manager)
                if self.lasts is not None:
                    self.crash_later(pid, self.now)

    def crash_later(self, pid, started):
        self.exits[pid] = started + self.lasts
        self.crashing.add(pid)

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.running()

    def runner(self, argv, **kwargs):
        if (argv[0] if argv[0] == "pgrep" else argv[-1]) in self.hangs:
            return hang(argv, **kwargs)
        if argv[0] == "pgrep":
            assert argv == ["pgrep", "-u", desktop.USER, "-x", "xfce4-panel"]
            if self.scan_error:
                return subprocess.CompletedProcess(argv, 3, "", self.scan_error)
            out = "".join(f"{pid}\n" for pid in sorted(self.running() + self.others))
            return subprocess.CompletedProcess(argv, 0 if out else 1, out, "")
        env = assignments(argv)
        owners = self.running(env["DISPLAY"])
        if argv[-1] == "--restart" and not owners:
            self.start(env["DISPLAY"], env.get("SESSION_MANAGER"))
            raise AssertionError("xfce4-panel --restart runs as the panel")
        assert argv[-1] in ("--quit", "--restart") and owners, argv
        if self.exit_takes is not None:
            self.exits.setdefault(owners[0], self.now + self.exit_takes)
        if self.exiting:
            self.write(owners[0], None, "R", PF_EXITING)
        if argv[-1] == "--restart":
            self.start(env["DISPLAY"], self.envs[owners[0]].get("SESSION_MANAGER"))
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, self.quit_status, "", "")

    def popen(self, argv, **kwargs):
        assert argv[-1] == "xfce4-panel"
        env = assignments(argv)
        self.start(env["DISPLAY"], env.get("SESSION_MANAGER"), self.starts)


def restart(panels):
    return dock.restart_panel(
        ENV | {"XDG_RUNTIME_DIR": str(panels.runtime)},
        runner=panels.runner,
        popen=panels.popen,
        sleep=panels.sleep,
        clock=panels.clock,
        proc=panels.proc,
    )


def test_a_restart_leaves_one_new_panel_in_the_xfce_session(tmp_path):
    panels = FakePanels(tmp_path)
    old = panels.run()
    assert restart(panels) == 0
    panels.sleep(30)
    new = panels.running(":77")
    assert len(new) == 1 and new != [old]
    assert panels.envs[new[0]]["SESSION_MANAGER"] == MANAGER


def test_a_restart_with_no_panel_running_starts_one(tmp_path):
    panels = FakePanels(tmp_path)
    restart(panels)
    panels.sleep(30)
    assert len(panels.running(":77")) == 1


def test_a_restart_leaves_the_panels_of_other_displays_alone(tmp_path):
    panels = FakePanels(tmp_path)
    other = panels.run(":78")
    panels.run()
    restart(panels)
    panels.sleep(30)
    assert panels.running(":78") == [other]
    assert len(panels.running(":77")) == 1


def test_no_panel_after_a_restart_is_an_error(tmp_path):
    panels = FakePanels(tmp_path, starts=0)
    panels.run()
    with pytest.raises(dock.DockError, match="0 panels run on :77"):
        restart(panels)


def test_two_panels_after_a_restart_is_an_error(tmp_path):
    panels = FakePanels(tmp_path, starts=2)
    panels.run()
    with pytest.raises(dock.DockError, match="2 panels run on :77"):
        restart(panels)


def test_a_panel_that_never_exits_is_an_error(tmp_path):
    panels = FakePanels(tmp_path, exit_takes=None)
    old = panels.run()
    with pytest.raises(dock.DockError, match="did not quit"):
        restart(panels)
    assert panels.running(":77") == [old]


def test_a_quit_that_does_not_return_is_an_error(tmp_path):
    panels = FakePanels(tmp_path, hangs=("--quit",))
    old = panels.run()
    with pytest.raises(dock.DockError, match="xfce4-panel --quit did not finish"):
        restart(panels)
    assert panels.running(":77") == [old]


def test_a_panel_scan_that_does_not_return_is_an_error(tmp_path):
    panels = FakePanels(tmp_path, hangs=("pgrep",))
    panels.run()
    with pytest.raises(dock.DockError, match="pgrep .* did not finish"):
        restart(panels)


def test_an_xfconf_query_that_does_not_return_is_an_error():
    xfconf = dock.Xfconf(ENV, runner=hang)
    with pytest.raises(dock.DockError, match="xfconf-query .* did not finish"):
        xfconf.plugin_ids()


def test_a_failed_panel_scan_is_an_error(tmp_path):
    panels = FakePanels(tmp_path)
    panels.run()
    panels.scan_error = "pgrep: cannot open /proc"
    with pytest.raises(dock.DockError, match="cannot open /proc"):
        restart(panels)


def test_a_panel_whose_environment_cannot_be_read_is_an_error(tmp_path):
    panels = FakePanels(tmp_path)
    panels.other()
    with pytest.raises(dock.DockError, match="cannot tell the display of panel"):
        restart(panels)
    assert panels.running(":77") == []


def test_a_panel_with_no_display_is_an_error(tmp_path):
    panels = FakePanels(tmp_path)
    panels.other(b"DBUS_SESSION_BUS_ADDRESS=bus-:77\0")
    with pytest.raises(dock.DockError, match="cannot tell the display of panel"):
        restart(panels)
    assert panels.running(":77") == []


def test_a_panel_that_exited_and_is_not_yet_reaped_does_not_count(tmp_path):
    panels = FakePanels(tmp_path)
    panels.run()
    panels.other(state="Z", flags=PF_EXITING)
    restart(panels)
    assert len(panels.running(":77")) == 1


def test_a_panel_that_exits_before_its_environment_is_read_does_not_count(tmp_path):
    panels = FakePanels(tmp_path)
    panels.run()
    panels.gone()
    restart(panels)
    assert len(panels.running(":77")) == 1


def test_a_restart_waits_for_one_already_running_and_gives_up_in_time(tmp_path):
    panels = FakePanels(tmp_path)
    old = panels.run()
    with open(panels.runtime / dock.PANEL_LOCK, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(dock.DockError, match="another panel restart on :77"):
            restart(panels)
    assert panels.running(":77") == [old]


def test_two_restarts_in_a_row_each_leave_one_new_panel(tmp_path):
    panels = FakePanels(tmp_path)
    first = panels.run()
    restart(panels)
    second = panels.running(":77")
    restart(panels)
    third = panels.running(":77")
    assert len(third) == 1 and third not in ([first], second)


def test_a_new_panel_that_quits_soon_after_it_starts_is_an_error(tmp_path):
    panels = FakePanels(tmp_path, lasts=1.0)
    panels.run()
    with pytest.raises(dock.DockError, match="0 panels run on :77"):
        restart(panels)


def test_a_restart_with_a_panel_only_on_another_display_does_not_quit_it(tmp_path):
    panels = FakePanels(tmp_path)
    other = panels.run(":78")
    restart(panels)
    assert panels.running(":78") == [other]
    assert len(panels.running(":77")) == 1


def test_a_nonzero_quit_exit_is_returned_when_the_panel_goes(tmp_path):
    panels = FakePanels(tmp_path, quit_status=1)
    panels.run()
    assert restart(panels) == 1
    assert len(panels.running(":77")) == 1


def test_a_new_panel_that_keeps_crashing_and_coming_back_is_an_error(tmp_path):
    panels = FakePanels(tmp_path, lasts=1.0, respawns=True)
    panels.run()
    with pytest.raises(dock.DockError, match="not one that stays up for 2 s"):
        restart(panels)


def test_romper_apps_dock_logs_a_nonzero_quit_exit(monkeypatch, capsys):
    monkeypatch.setattr(apps_command, "_desktop_user", lambda: True)
    monkeypatch.setattr(catalog, "load", dict)
    monkeypatch.setattr(apps_command.apps, "read_state", dict)
    monkeypatch.setattr(desktop, "current_env", lambda: ENV)
    monkeypatch.setattr(dock, "sync", lambda installed, xfconf: True)
    monkeypatch.setattr(dock, "restart_panel", lambda env: 1)
    assert apps_command.run_dock(argparse.Namespace()) == 0
    assert capsys.readouterr().out == "Dock updated; xfce4-panel --quit exited 1\n"


def test_a_panel_that_has_begun_to_exit_is_waited_for(tmp_path):
    panels = FakePanels(tmp_path, exiting=True)
    old = panels.run()
    restart(panels)
    new = panels.running(":77")
    assert len(new) == 1 and new != [old]


def test_a_panel_that_never_finishes_exiting_is_an_error(tmp_path):
    panels = FakePanels(tmp_path)
    panels.other(state="R", flags=PF_EXITING)
    with pytest.raises(dock.DockError, match="cannot tell the display of panel"):
        restart(panels)
    assert panels.now >= dock.COMMAND_SECONDS

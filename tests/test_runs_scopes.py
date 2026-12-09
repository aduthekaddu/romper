import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from romper.runs import scopes
from romper.runs.scopes import Drained, Refused, ScopeRecord

SERVICE = "romper-runs.service"
UNIT = "romper-run-0123abcd-1.scope"
INVOCATION = "0123456789abcdef0123456789abcdef"
RECORD = ScopeRecord(UNIT, INVOCATION)
GRACE = 0.5
SHOW = ["show", "-p", "LoadState,ActiveState,ControlGroup,BindsTo,InvocationID", UNIT]

STUB_SYSTEMCTL = """
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

VANISH_LATER = "import shutil, sys, time; time.sleep(0.2); shutil.rmtree(sys.argv[1])"
root = Path(__file__).resolve().parent.parent
state = root / "state"
args = sys.argv[1:]
with open(state / "systemctl.log", "a") as log:
    print(json.dumps(args), file=log)
cgroup = root / "cgroup" / "system.slice" / args[-1]
if args[0] == "show":
    count = state / "show-count"
    index = int(count.read_text()) if count.exists() else 0
    count.write_text(str(index + 1))
    replies = sorted(state.glob("show.*.reply"), key=lambda p: int(p.name.split(".")[1]))
    reply = replies[min(index, len(replies) - 1)]
    populated = reply.with_suffix(".populated")
    if populated.exists():
        cgroup.mkdir(exist_ok=True)
        (cgroup / "cgroup.events").write_text(f"populated {populated.read_text()}\\nfrozen 0\\n")
    delay = reply.with_suffix(".delay")
    if delay.exists():
        time.sleep(float(delay.read_text()))
    sys.stdout.write(reply.read_text())
    code = state / "show-exit"
    sys.exit(int(code.read_text()) if code.exists() else 0)
elif args[0] == "kill":
    action = state / ("on-" + args[2].removeprefix("--signal="))
    action = action.read_text() if action.exists() else ""
    if action == "drain":
        (cgroup / "cgroup.events").write_text("populated 0\\nfrozen 0\\n")
    elif action == "vanish":
        shutil.rmtree(cgroup)
    elif action == "vanish-later":
        subprocess.Popen(
            [sys.executable, "-c", VANISH_LATER, str(cgroup)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    elif action == "break":
        (cgroup / "cgroup.events").unlink()
        (cgroup / "cgroup.events").mkdir()
    code = state / "kill-exit"
    sys.exit(int(code.read_text()) if code.exists() else 0)
"""

STUB_SYSTEMD_RUN = """
import json
import sys
import time
from pathlib import Path

state = Path(__file__).resolve().parent.parent / "state"
with open(state / "systemd-run.log", "a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
time.sleep(float((state / "launch-delay").read_text()))
(state / "launched").write_text("worker started\\n")
"""


def show(
    load="loaded",
    active="active",
    group=f"/system.slice/{UNIT}",
    binds=SERVICE,
    invocation=INVOCATION,
):
    return (
        f"BindsTo={binds}\nLoadState={load}\nActiveState={active}\n"
        f"InvocationID={invocation}\nControlGroup={group}\n"
    )


NOT_FOUND = show(load="not-found", active="inactive", group="", binds="", invocation="")


def kill(name):
    return ["kill", "--kill-whom=all", f"--signal={name}", UNIT]


class Host:
    def __init__(self, root: Path):
        self.state = root / "state"
        self.cgroup_root = root / "cgroup"
        self.cgroup = self.cgroup_root / "system.slice" / UNIT
        self.bin = root / "bin"
        for directory in (self.bin, self.state, self.cgroup.parent):
            directory.mkdir(parents=True)
        (self.cgroup.parent / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        for name, body in (
            ("systemctl", STUB_SYSTEMCTL),
            ("systemd-run", STUB_SYSTEMD_RUN),
        ):
            path = self.bin / name
            path.write_text(f"#!{sys.executable}\n{body}")
            path.chmod(0o755)

    def shows(self, *replies):
        for index, reply in enumerate(replies):
            text, populated = reply if isinstance(reply, tuple) else (reply, None)
            (self.state / f"show.{index}.reply").write_text(text)
            if populated is not None:
                (self.state / f"show.{index}.populated").write_text(str(populated))

    def populate(self, populated):
        self.cgroup.mkdir(exist_ok=True)
        (self.cgroup / "cgroup.events").write_text(f"populated {populated}\nfrozen 0\n")

    def on_kill(self, name, action):
        (self.state / f"on-{name}").write_text(action)

    def kill_exits(self, code):
        (self.state / "kill-exit").write_text(str(code))

    def populated(self):
        return (self.cgroup / "cgroup.events").read_text().splitlines()[0]

    def calls(self, name="systemctl"):
        log = self.state / f"{name}.log"
        return (
            [json.loads(line) for line in log.read_text().splitlines()]
            if log.exists()
            else []
        )

    def stop(self, handle=None, record=RECORD, grace=GRACE):
        return scopes.stop(handle, record, grace=grace, cgroup_root=self.cgroup_root)


@pytest.fixture
def host(tmp_path, monkeypatch):
    host = Host(tmp_path)
    monkeypatch.setenv("PATH", f"{host.bin}{os.pathsep}{os.environ['PATH']}")
    return host


@pytest.fixture
def on_missing_events(host, monkeypatch):
    """Run an action when a read of the scope's cgroup.events finds no file.

    A temp tree cannot race a read: Linux kernfs fails it with ENODEV when the
    cgroup goes after open(), and a scope can create its cgroup between a
    failed read and the next check. So these tests patch the read.
    """
    read_text = Path.read_text

    def install(action):
        def read(path, *args, **kwargs):
            try:
                return read_text(path, *args, **kwargs)
            except FileNotFoundError:
                if path == host.cgroup / "cgroup.events":
                    action()
                raise

        monkeypatch.setattr(Path, "read_text", read)

    return install


class Unkillable(subprocess.Popen):
    """A launcher that SIGKILL does not end, as in uninterruptible sleep."""

    def send_signal(self, sig):
        pass


class SignalFailsOnce(subprocess.Popen):
    """A launcher whose first signal fails, as with EPERM."""

    failed = False

    def send_signal(self, sig):
        if not self.failed:
            self.failed = True
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        super().send_signal(sig)


@pytest.fixture
def spawn():
    processes = []

    def start(argv, kind=subprocess.Popen):
        process = kind(argv)
        processes.append(process)
        return process

    yield start
    for process in processes:
        if process.poll() is None:
            os.kill(process.pid, signal.SIGKILL)
        process.wait()


@pytest.fixture
def launcher(host, spawn):
    def start(delay):
        (host.state / "launch-delay").write_text(str(delay))
        process = spawn(["systemd-run", "--scope", f"--unit={UNIT}", "--", "true"])
        deadline = time.monotonic() + 10
        while not host.calls("systemd-run") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert host.calls("systemd-run"), "stub systemd-run never started"
        return process

    return start


def test_scope_names_are_exact_run_scopes():
    assert scopes.unit_name("0123abcd", 1) == UNIT
    assert ScopeRecord(UNIT, INVOCATION).unit == UNIT
    for run_id, seq in (
        ("../x", 1),
        ("a b", 1),
        ("", 1),
        ("abc", 0),
        ("abc", -1),
        ("abc", True),
    ):
        with pytest.raises(ValueError):
            scopes.unit_name(run_id, seq)
    for unit, invocation in (
        ("romper-exec-0123abcd.scope", None),
        ("romper-run-0123abcd-1.scope/../x", None),
        ("romper-run-0123abcd-1.service", None),
        (UNIT, "not-an-id"),
        (UNIT, ""),
    ):
        with pytest.raises(ValueError):
            ScopeRecord(unit, invocation)


def test_launch_argv_runs_the_worker_in_its_recorded_scope():
    assert scopes.launch_argv(
        ScopeRecord(UNIT), ["/usr/bin/setpriv", "--", "worker"]
    ) == [
        "systemd-run",
        "--system",
        "--scope",
        "--quiet",
        "--collect",
        "--no-ask-password",
        "--expand-environment=no",
        "--slice=system.slice",
        f"--unit={UNIT}",
        "--property=KillMode=control-group",
        "--property=KillSignal=SIGKILL",
        "--property=TimeoutStopSec=5",
        f"--property=BindsTo={SERVICE}",
        f"--property=Before={SERVICE}",
        "--",
        "/usr/bin/setpriv",
        "--",
        "worker",
    ]


def test_stop_signals_owned_scope_then_waits_for_drain(host):
    host.shows(show())
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert host.stop() == Drained()
    assert host.calls() == [SHOW, kill("SIGTERM")]
    assert host.populated() == "populated 0"


def test_stop_escalates_to_sigkill_after_grace(host):
    host.shows(show())
    host.populate(1)
    host.on_kill("SIGKILL", "drain")

    started = time.monotonic()
    assert host.stop() == Drained()
    assert time.monotonic() - started >= GRACE
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW, kill("SIGKILL")]


def test_stop_refuses_scope_that_never_drains(host):
    host.shows(show())
    host.populate(1)

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW, kill("SIGKILL")]
    assert host.populated() == "populated 1"


@pytest.mark.parametrize(
    "record,reply",
    [
        (RECORD, show(invocation="f" * 32)),
        (ScopeRecord(UNIT), show(invocation="f" * 32)),
        (RECORD, show(binds="romper-mcp.service")),
        (RECORD, show(group="/system.slice/romper-run-0123abcd-2.scope")),
    ],
    ids=["invocation_id", "unrecorded_invocation_id", "binds_to", "control_group"],
)
def test_stop_checks_identity_again_before_sigkill(host, record, reply):
    host.shows(show(), reply)
    host.populate(1)
    host.on_kill("SIGKILL", "drain")

    assert isinstance(host.stop(record=record), Refused)
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW]
    assert host.populated() == "populated 1"


@pytest.mark.parametrize(
    "reply",
    [
        show(binds="romper-mcp.service"),
        show(group="/system.slice/romper-run-0123abcd-2.scope"),
        show(invocation="f" * 32),
    ],
    ids=["binds_to", "control_group", "invocation_id"],
)
def test_stop_refuses_scope_with_wrong_identity(host, reply):
    host.shows(reply)
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW]
    assert host.populated() == "populated 1"


def test_stop_refuses_unit_without_invocation_id(host):
    host.shows(show(invocation=""))
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert isinstance(host.stop(record=ScopeRecord(UNIT)), Refused)
    assert host.calls() == [SHOW]
    assert host.populated() == "populated 1"


def test_stop_skips_invocation_check_when_none_was_recorded(host):
    host.shows(show(invocation="f" * 32))
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert host.stop(record=ScopeRecord(UNIT)) == Drained()
    assert host.calls() == [SHOW, kill("SIGTERM")]


def test_stop_counts_unloaded_unit_without_cgroup_as_drained(host):
    host.shows(NOT_FOUND)

    assert host.stop() == Drained()
    assert host.calls() == [SHOW]


def test_stop_refuses_unloaded_unit_with_live_cgroup(host):
    host.shows(NOT_FOUND)
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW, SHOW]
    assert host.populated() == "populated 1"


@pytest.mark.parametrize(
    "first",
    [NOT_FOUND, show(active="inactive", group="")],
    ids=["not_found", "queued_start"],
)
def test_stop_reads_again_when_unit_appears_during_the_read(host, first):
    host.shows(first, show())
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert host.stop() == Drained()
    assert host.calls() == [SHOW, SHOW, kill("SIGTERM")]
    assert host.populated() == "populated 0"


def test_stop_reads_cgroup_again_when_it_appears_after_a_failed_read(
    host, on_missing_events
):
    on_missing_events(lambda: host.populate(1))
    host.shows(NOT_FOUND, show())
    host.on_kill("SIGTERM", "drain")

    assert host.stop() == Drained()
    assert host.calls() == [SHOW, SHOW, kill("SIGTERM")]
    assert host.populated() == "populated 0"


@pytest.mark.parametrize(
    "fault,value",
    [("show-exit", "1"), ("show.0.delay", "30")],
    ids=["exits_nonzero", "hangs"],
)
def test_stop_refuses_when_systemctl_show_fails(host, fault, value):
    host.shows(show())
    host.populate(1)
    host.on_kill("SIGTERM", "drain")
    (host.state / fault).write_text(value)

    started = time.monotonic()
    assert isinstance(host.stop(), Refused)
    assert time.monotonic() - started < scopes.SYSTEMCTL_TIMEOUT_SECONDS + 5
    assert host.calls() == [SHOW]
    assert host.populated() == "populated 1"


@pytest.mark.parametrize(
    "reply",
    [
        show().replace(f"InvocationID={INVOCATION}\n", ""),
        show() + "warning: extra line\n",
        "ControlGroup=\n" + show(),
    ],
    ids=["missing_property", "extra_line", "repeated_property"],
)
def test_stop_refuses_malformed_show_output(host, reply):
    host.shows(reply)
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW]
    assert host.populated() == "populated 1"


@pytest.mark.parametrize("load", ["masked", "error", "bad-setting"])
def test_stop_refuses_unit_in_another_unloaded_state(host, load):
    host.shows(show(load=load, active="inactive", group="", binds="", invocation=""))

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW]


@pytest.mark.parametrize("damage", ["no_system_slice", "no_cgroup_v2_events"])
def test_stop_refuses_without_a_cgroup_v2_system_slice(host, damage):
    host.shows(show())
    if damage == "no_system_slice":
        shutil.rmtree(host.cgroup.parent)
    else:
        (host.cgroup.parent / "cgroup.events").unlink()

    assert isinstance(host.stop(), Refused)
    assert host.calls() == []


def test_stop_refuses_unreadable_system_slice_and_reaps_launcher(host, spawn):
    host.shows(show())
    process = spawn(["sleep", "60"])
    host.cgroup.parent.chmod(0)
    try:
        result = host.stop(process)
    finally:
        host.cgroup.parent.chmod(0o755)

    assert isinstance(result, Refused)
    assert process.returncode == -signal.SIGKILL
    assert host.calls() == []


@pytest.mark.parametrize("damage", ["events_is_a_directory", "no_events_file"])
def test_stop_refuses_scope_whose_cgroup_cannot_be_read(host, damage):
    host.shows(show())
    host.cgroup.mkdir()
    if damage == "events_is_a_directory":
        (host.cgroup / "cgroup.events").mkdir()
    host.on_kill("SIGKILL", "drain")

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW]


def test_stop_refuses_scope_whose_cgroup_turns_unreadable_after_sigterm(host):
    host.shows(show())
    host.populate(1)
    host.on_kill("SIGTERM", "break")

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW, kill("SIGTERM")]


def test_stop_counts_vanished_cgroup_as_drained_once_unit_is_gone(host):
    host.shows(show(), NOT_FOUND)
    host.populate(1)
    host.on_kill("SIGTERM", "vanish")

    assert host.stop() == Drained()
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW]


def test_stop_reads_unit_when_cgroup_goes_later_in_the_grace(host):
    host.shows(show(), NOT_FOUND)
    host.populate(1)
    host.on_kill("SIGTERM", "vanish-later")
    grace = 4

    started = time.monotonic()
    assert host.stop(grace=grace) == Drained()
    assert time.monotonic() - started < grace / 2
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW]


def test_stop_reads_unit_again_while_its_cgroup_is_gone(host):
    host.shows(show(), show(), NOT_FOUND)
    host.populate(1)
    host.on_kill("SIGTERM", "vanish")
    grace = 6

    started = time.monotonic()
    assert host.stop(grace=grace) == Drained()
    assert time.monotonic() - started < grace / 2
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW, SHOW]


def test_stop_counts_cgroup_removed_during_its_read_as_gone(host, on_missing_events):
    raced = []

    def removed_after_open():
        raced.append(True)
        raise OSError(errno.ENODEV, os.strerror(errno.ENODEV))

    on_missing_events(removed_after_open)
    host.shows(show(), NOT_FOUND)
    host.populate(1)
    host.on_kill("SIGTERM", "vanish")

    assert host.stop() == Drained()
    assert raced
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW]


@pytest.mark.parametrize(
    "later,calls,graces",
    [
        (
            show(),
            [SHOW, kill("SIGTERM"), SHOW, SHOW, SHOW, kill("SIGKILL"), SHOW, SHOW],
            2,
        ),
        (show(invocation="f" * 32), [SHOW, kill("SIGTERM"), SHOW, SHOW, SHOW], 1),
    ],
    ids=["owned_unit", "foreign_unit"],
)
def test_stop_refuses_vanished_cgroup_while_unit_is_loaded(host, later, calls, graces):
    host.shows(show(), later)
    host.populate(1)
    host.on_kill("SIGTERM", "vanish")

    started = time.monotonic()
    assert isinstance(host.stop(), Refused)
    assert time.monotonic() - started >= graces * GRACE
    assert host.calls() == calls


def test_stop_ends_a_hung_unit_read_with_the_grace(host):
    host.shows(show(), show(), NOT_FOUND)
    (host.state / "show.1.delay").write_text("30")
    host.populate(1)
    host.on_kill("SIGTERM", "vanish")

    started = time.monotonic()
    assert host.stop() == Drained()
    assert time.monotonic() - started < scopes.SYSTEMCTL_TIMEOUT_SECONDS
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW, SHOW]


def test_stop_counts_scope_first_seen_gone_after_the_grace_as_drained(host):
    host.shows(show(), show(), NOT_FOUND)
    host.populate(1)
    host.on_kill("SIGKILL", "vanish")

    assert host.stop(grace=0) == Drained()
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW, kill("SIGKILL"), SHOW]


@pytest.mark.parametrize("delay", [None, "30"], ids=["unit_still_loaded", "read_hangs"])
def test_stop_reads_unit_again_at_the_end_of_the_sigkill_grace(host, delay):
    host.shows(show(), show(), show(), NOT_FOUND)
    if delay is not None:
        (host.state / "show.2.delay").write_text(delay)
    host.populate(1)
    host.on_kill("SIGKILL", "vanish")

    started = time.monotonic()
    assert host.stop() == Drained()
    assert time.monotonic() - started < scopes.SYSTEMCTL_TIMEOUT_SECONDS
    assert host.calls() == [
        SHOW,
        kill("SIGTERM"),
        SHOW,
        kill("SIGKILL"),
        SHOW,
        SHOW,
    ]


@pytest.mark.parametrize("active", ["inactive", "failed"])
def test_stop_counts_dead_scope_before_collection_as_drained(host, active):
    host.shows(show(active=active, group=""))

    assert host.stop() == Drained()
    assert host.calls() == [SHOW]


def test_stop_refuses_dead_scope_with_live_cgroup(host):
    host.shows(show(active="inactive", group=""))
    host.populate(1)
    host.on_kill("SIGTERM", "drain")

    assert isinstance(host.stop(), Refused)
    assert host.calls() == [SHOW, SHOW]
    assert host.populated() == "populated 1"


@pytest.mark.parametrize(
    "replies,populated,vanish,verdict",
    [
        ((show(), NOT_FOUND), 1, True, Drained),
        ((show(),), 0, False, Drained),
        ((show(),), 1, False, Refused),
    ],
    ids=["vanished_unit", "empty_owned_scope", "live_owned_scope"],
)
def test_stop_reads_unit_again_after_kill_error(
    host, replies, populated, vanish, verdict
):
    host.shows(*replies)
    host.populate(populated)
    host.kill_exits(1)
    if vanish:
        host.on_kill("SIGTERM", "vanish")

    assert isinstance(host.stop(), verdict)
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW]


def test_stop_reads_unit_again_when_cgroup_goes_after_kill_error(host):
    host.shows(show(), show(), NOT_FOUND)
    host.populate(1)
    host.kill_exits(1)
    host.on_kill("SIGTERM", "vanish")

    assert host.stop() == Drained()
    assert host.calls() == [SHOW, kill("SIGTERM"), SHOW, SHOW]


def test_stop_kills_and_reaps_live_launcher_when_unit_not_found(host, launcher):
    host.shows(NOT_FOUND)
    process = launcher(1.0)

    assert host.stop(process, grace=5) == Drained()
    assert process.returncode == -signal.SIGKILL
    assert not (host.state / "launched").exists()
    assert host.calls() == [SHOW, SHOW]


def test_stop_without_launcher_handle_misses_a_late_start(host, launcher):
    host.shows(NOT_FOUND)
    process = launcher(1.0)

    assert host.stop() == Drained()
    assert process.wait(timeout=10) == 0
    assert (host.state / "launched").exists()


def test_stop_signals_unit_that_appears_after_launcher_is_killed(host, launcher):
    host.shows(NOT_FOUND, (show(), 1))
    host.on_kill("SIGTERM", "drain")
    process = launcher(30)

    assert host.stop(process) == Drained()
    assert process.returncode == -signal.SIGKILL
    assert host.calls() == [SHOW, SHOW, kill("SIGTERM")]


def test_stop_refuses_foreign_unit_that_appears_after_launcher_is_killed(
    host, launcher
):
    host.shows(NOT_FOUND, (show(invocation="f" * 32), 1))
    host.on_kill("SIGTERM", "drain")
    process = launcher(30)

    assert isinstance(host.stop(process), Refused)
    assert process.returncode == -signal.SIGKILL
    assert host.calls() == [SHOW, SHOW]
    assert host.populated() == "populated 1"


@pytest.mark.parametrize(
    "argv,returncode",
    [(["sleep", "60"], -signal.SIGKILL), (["sleep", "0.1"], 0)],
    ids=["lingers", "exits"],
)
def test_stop_kills_launcher_still_alive_after_grace(host, spawn, argv, returncode):
    host.shows(show())
    host.populate(1)
    host.on_kill("SIGTERM", "drain")
    process = spawn(argv)

    assert host.stop(process) == Drained()
    assert process.returncode == returncode
    assert host.calls() == [SHOW, kill("SIGTERM")]


@pytest.mark.parametrize(
    "reply,populated",
    [(NOT_FOUND, None), (show(), 1), (show(invocation="f" * 32), 1)],
    ids=["unit_not_found", "owned_scope", "foreign_unit"],
)
def test_stop_refuses_when_launcher_survives_sigkill(host, spawn, reply, populated):
    host.shows(reply)
    if populated is not None:
        host.populate(populated)
    host.on_kill("SIGTERM", "drain")
    process = spawn(["sleep", "5"], Unkillable)

    started = time.monotonic()
    assert isinstance(host.stop(process), Refused)
    assert time.monotonic() - started < 3


def test_stop_reaps_its_own_launcher_when_it_refuses_the_unit(host, spawn):
    host.shows(show(invocation="f" * 32))
    host.populate(1)
    process = spawn(["sleep", "60"])

    started = time.monotonic()
    assert isinstance(host.stop(process, grace=5), Refused)
    assert time.monotonic() - started < 2.5
    assert process.returncode == -signal.SIGKILL
    assert host.calls() == [SHOW]
    assert host.populated() == "populated 1"


def test_stop_lets_a_launcher_kill_error_surface(host, spawn):
    host.shows(NOT_FOUND)
    process = spawn(["sleep", "60"], SignalFailsOnce)

    with pytest.raises(PermissionError):
        host.stop(process)
    assert host.calls() == [SHOW]


def test_wait_invocation_id_polls_until_loaded(host, spawn):
    host.shows(NOT_FOUND, NOT_FOUND, show())
    process = spawn(["sleep", "60"])

    assert (
        scopes.wait_invocation_id(process, ScopeRecord(UNIT), timeout=10) == INVOCATION
    )
    assert host.calls() == [SHOW, SHOW, SHOW]


@pytest.mark.parametrize(
    "reply",
    [
        show(binds="romper-mcp.service", invocation="f" * 32),
        show(group="/system.slice/romper-run-0123abcd-2.scope", invocation="f" * 32),
        show(active="inactive", group="", invocation="f" * 32),
    ],
    ids=["binds_to", "control_group", "no_cgroup_yet"],
)
def test_wait_invocation_id_waits_for_the_owned_scope(host, spawn, reply):
    host.shows(reply, show())
    process = spawn(["sleep", "60"])

    assert (
        scopes.wait_invocation_id(process, ScopeRecord(UNIT), timeout=10) == INVOCATION
    )
    assert host.calls() == [SHOW, SHOW]


def test_wait_invocation_id_returns_none_when_launcher_exits_first(host, spawn):
    host.shows(NOT_FOUND)
    process = spawn(["true"])
    process.wait()

    started = time.monotonic()
    assert scopes.wait_invocation_id(process, ScopeRecord(UNIT), timeout=30) is None
    assert time.monotonic() - started < 10
    assert host.calls() == [SHOW]


def test_wait_invocation_id_returns_none_after_timeout(host, spawn):
    host.shows(NOT_FOUND)
    process = spawn(["sleep", "60"])

    started = time.monotonic()
    assert scopes.wait_invocation_id(process, ScopeRecord(UNIT), timeout=GRACE) is None
    assert time.monotonic() - started >= GRACE
    assert process.poll() is None


def test_helper_never_lists_globs_or_stops_units(host, spawn):
    host.shows(NOT_FOUND, show())
    host.populate(1)
    host.on_kill("SIGKILL", "drain")
    process = spawn(["sleep", "60"])

    assert (
        scopes.wait_invocation_id(process, ScopeRecord(UNIT), timeout=10) == INVOCATION
    )
    assert host.stop(process) == Drained()

    calls = host.calls()
    assert {call[0] for call in calls} == {"show", "kill"}
    for call in calls:
        assert call[-1] == UNIT
        assert not any("*" in arg or arg in {"list-units", "stop"} for arg in call)

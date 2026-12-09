"""Test-only bootstrap that runs romper with one pause point or injected fault.

CLI mode runs the installed romper console script. Owner mode runs the local
run owner module; CLI mode starts the owner that way when given --owner-*.
"""

import argparse
import fcntl
import os
import runpy
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

RELEASE_TOKEN = b"go\n"
MAX_RELEASE_BYTES = 64
LOCAL_OWNER_MODULE = "romper.runs._local_owner"
PAUSE_POINTS = (
    "owner-launch",
    "validate-base-tree",
    "stop-row-read",
    "exclusive-lock",
    "owner-running",
)
FAULT_POINTS = ("append-event", "sigterm-after-publish", "sigterm-after-settle")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write on launch gate pipe")
        written += count


def _read_bounded_release(fd: int, *, timeout: float) -> bytes:
    deadline = time.monotonic() + timeout
    buf = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while b"\n" not in buf and len(buf) < MAX_RELEASE_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for launch gate release pipe")
            if not selector.select(timeout=remaining):
                raise TimeoutError("timed out waiting for launch gate release pipe")
            chunk = os.read(fd, MAX_RELEASE_BYTES - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
    finally:
        selector.unregister(fd)
        selector.close()
    return bytes(buf)


def _extract_local_owner_run_id(cmd: object) -> str | None:
    if not isinstance(cmd, (list, tuple)):
        return None
    if not all(isinstance(part, str) for part in cmd):
        return None
    has_owner_module = False
    run_id: str | None = None
    for index, part in enumerate(cmd):
        if (
            part == "-m"
            and index + 1 < len(cmd)
            and cmd[index + 1] == LOCAL_OWNER_MODULE
        ):
            has_owner_module = True
        elif part == "--run-id" and index + 1 < len(cmd):
            candidate = cmd[index + 1]
            if candidate:
                run_id = candidate
    return run_id if has_owner_module else None


class _Gate:
    def __init__(self, ready_fd: int, release_fd: int, timeout: float) -> None:
        os.set_inheritable(ready_fd, False)
        os.set_inheritable(release_fd, False)
        self.fds: list[int | None] = [ready_fd, release_fd]
        self.timeout = timeout
        self.paused = False

    def pause(self, line: str) -> None:
        if self.paused:
            return
        self.paused = True
        ready_fd, release_fd = self.fds
        if ready_fd is None or release_fd is None:
            raise RuntimeError("launch gate pipes already closed")
        _write_all(ready_fd, f"{line}\n".encode())
        self.close_fd(0)
        try:
            token = _read_bounded_release(release_fd, timeout=self.timeout)
        finally:
            self.close_fd(1)
        if token != RELEASE_TOKEN:
            raise RuntimeError("launch gate release pipe did not receive release token")

    def close_fd(self, index: int) -> None:
        fd = self.fds[index]
        if fd is not None:
            self.fds[index] = None
            os.close(fd)


def _wrap(
    owner: object,
    name: str,
    *,
    before: Callable[..., None] | None = None,
    after: Callable[[], None] | None = None,
) -> None:
    original = getattr(owner, name)

    def wrapped(*args: object, **kwargs: object) -> object:
        if before is not None:
            before(*args, **kwargs)
        result = original(*args, **kwargs)
        if after is not None:
            after()
        return result

    setattr(owner, name, wrapped)


def _install_pause(point: str, gate: _Gate) -> None:
    def pause(*_args: object, **_kwargs: object) -> None:
        gate.pause(point)

    if point == "validate-base-tree":
        from romper.runs import manager

        _wrap(manager, "validate_base_tree", before=pause)
    elif point == "stop-row-read":
        from romper.runs.store import RunStore

        _wrap(RunStore, "read_run_for_stop", before=pause)
    elif point == "owner-running":
        from romper.runs.store import RunStore

        _wrap(RunStore, "mark_running", after=pause)
    elif point == "exclusive-lock":

        def pause_exclusive(_fd: object, operation: int) -> None:
            if operation == fcntl.LOCK_EX | fcntl.LOCK_NB:
                gate.pause(point)

        _wrap(fcntl, "flock", before=pause_exclusive)


def _install_fault(point: str) -> None:
    from romper.runs import worktree
    from romper.runs.store import RunStore

    def fault(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"injected test fault at {point}")

    if point == "append-event":
        _wrap(RunStore, "append_event", before=fault)
    elif point == "sigterm-after-publish":
        _wrap(
            worktree,
            "publish_snapshot_refs",
            after=lambda: signal.raise_signal(signal.SIGTERM),
        )
    elif point == "sigterm-after-settle":
        _wrap(
            RunStore,
            "settle_background_run",
            after=lambda: signal.raise_signal(signal.SIGTERM),
        )


def _install_owner_launch_hooks(
    *,
    gate: _Gate | None,
    pause_at: str | None,
    owner_argv: list[str],
    owner_fds: tuple[int, ...],
) -> None:
    original_popen = subprocess.Popen
    gate_script = str(Path(__file__).resolve())

    class _OwnerLaunchPopen(original_popen):  # type: ignore[valid-type, misc]
        def __init__(self, *init_args: object, **init_kwargs: object) -> None:
            args = list(init_args)
            cmd = args[0] if args else init_kwargs.get("args")
            run_id = _extract_local_owner_run_id(cmd)
            if run_id is not None and gate is not None and pause_at == "owner-launch":
                gate.pause(run_id)
            if run_id is not None and owner_argv:
                assert isinstance(cmd, list)
                module_at = cmd.index("-m")
                cmd = [
                    *cmd[:module_at],
                    gate_script,
                    "--owner",
                    *owner_argv,
                    "--",
                    *cmd[module_at + 2 :],
                ]
                if args:
                    args[0] = cmd
                else:
                    init_kwargs["args"] = cmd
                pass_fds = tuple(init_kwargs.get("pass_fds", ()))  # type: ignore[arg-type]
                init_kwargs["pass_fds"] = pass_fds + owner_fds
            super().__init__(*args, **init_kwargs)
            if run_id is not None:
                for fd in owner_fds:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    subprocess.Popen = _OwnerLaunchPopen  # type: ignore[misc]


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw_argv:
        raise SystemExit("launch gate requires '--' before the wrapped arguments")
    split_index = raw_argv.index("--")
    driver_argv = raw_argv[:split_index]
    wrapped_argv = raw_argv[split_index + 1 :]

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--owner", action="store_true")
    parser.add_argument("--romper-bin", type=Path)
    parser.add_argument("--ready-fd", type=int)
    parser.add_argument("--release-fd", type=int)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--pause-at", choices=PAUSE_POINTS)
    parser.add_argument("--raise-at", choices=FAULT_POINTS)
    parser.add_argument("--owner-ready-fd", type=int)
    parser.add_argument("--owner-release-fd", type=int)
    parser.add_argument("--owner-pause-at", choices=PAUSE_POINTS)
    parser.add_argument("--owner-raise-at", choices=FAULT_POINTS)
    parsed = parser.parse_args(driver_argv)

    gate: _Gate | None = None
    if parsed.ready_fd is not None and parsed.release_fd is not None:
        gate = _Gate(parsed.ready_fd, parsed.release_fd, parsed.timeout)
    pause_at = parsed.pause_at
    if pause_at is None and gate is not None and not parsed.owner:
        pause_at = "owner-launch"
    if pause_at is not None and gate is None:
        raise SystemExit("--pause-at requires --ready-fd and --release-fd")

    owner_argv: list[str] = []
    owner_fds: tuple[int, ...] = ()
    if parsed.owner_pause_at is not None:
        if parsed.owner_ready_fd is None or parsed.owner_release_fd is None:
            raise SystemExit("--owner-pause-at requires owner gate pipes")
        owner_fds = (parsed.owner_ready_fd, parsed.owner_release_fd)
        owner_argv += [
            "--pause-at",
            parsed.owner_pause_at,
            "--ready-fd",
            str(parsed.owner_ready_fd),
            "--release-fd",
            str(parsed.owner_release_fd),
        ]
    if parsed.owner_raise_at is not None:
        owner_argv += ["--raise-at", parsed.owner_raise_at]
    if owner_argv:
        owner_argv += ["--timeout", str(parsed.timeout)]

    try:
        if pause_at not in (None, "owner-launch"):
            assert gate is not None
            _install_pause(pause_at, gate)
        if parsed.raise_at is not None:
            _install_fault(parsed.raise_at)
        if parsed.owner:
            sys.argv = [LOCAL_OWNER_MODULE, *wrapped_argv]
            runpy.run_module(LOCAL_OWNER_MODULE, run_name="__main__", alter_sys=True)
            return 0
        if parsed.romper_bin is None or not (
            parsed.romper_bin.is_file() and os.access(parsed.romper_bin, os.X_OK)
        ):
            raise SystemExit(
                f"installed romper console script not found: {parsed.romper_bin}"
            )
        _install_owner_launch_hooks(
            gate=gate,
            pause_at=pause_at,
            owner_argv=owner_argv,
            owner_fds=owner_fds,
        )
        sys.argv = [str(parsed.romper_bin), *wrapped_argv]
        runpy.run_path(str(parsed.romper_bin), run_name="__main__")
        return 0
    finally:
        if gate is not None:
            gate.close_fd(0)
            gate.close_fd(1)


if __name__ == "__main__":
    raise SystemExit(main())

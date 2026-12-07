"""Test-only child bootstrap for pausing local background owner launch once."""

import argparse
import os
import runpy
import selectors
import subprocess
import sys
import time
from pathlib import Path

RELEASE_TOKEN = b"go\n"
MAX_RELEASE_BYTES = 64
LOCAL_OWNER_MODULE = "romper.runs._local_owner"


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


def _install_launch_gate(
    *,
    ready_fd: int,
    release_fd: int,
    timeout: float,
) -> list[int | None]:
    os.set_inheritable(ready_fd, False)
    os.set_inheritable(release_fd, False)
    open_fds: list[int | None] = [ready_fd, release_fd]

    original_popen = subprocess.Popen
    paused = False

    class _LaunchGatedPopen(original_popen):  # type: ignore[valid-type, misc]
        def __init__(self, *init_args: object, **init_kwargs: object) -> None:
            nonlocal paused
            cmd = init_args[0] if init_args else init_kwargs.get("args")
            run_id = _extract_local_owner_run_id(cmd) if not paused else None
            if run_id is not None:
                paused = True
                if open_fds[0] is not None:
                    _write_all(open_fds[0], f"{run_id}\n".encode())
                    os.close(open_fds[0])
                    open_fds[0] = None
                if open_fds[1] is None:
                    raise RuntimeError("launch gate release pipe already closed")
                try:
                    token = _read_bounded_release(open_fds[1], timeout=timeout)
                finally:
                    if open_fds[1] is not None:
                        os.close(open_fds[1])
                        open_fds[1] = None
                if token != RELEASE_TOKEN:
                    raise RuntimeError(
                        "launch gate release pipe did not receive release token"
                    )
            super().__init__(*init_args, **init_kwargs)

    subprocess.Popen = _LaunchGatedPopen  # type: ignore[misc]
    return open_fds


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw_argv:
        raise SystemExit("launch gate requires '--' before romper CLI arguments")
    split_index = raw_argv.index("--")
    driver_argv = raw_argv[:split_index]
    cli_argv = raw_argv[split_index + 1 :]

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--ready-fd", type=int, required=True)
    parser.add_argument("--release-fd", type=int, required=True)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--romper-bin", type=Path, required=True)
    parsed = parser.parse_args(driver_argv)

    if not parsed.romper_bin.is_file() or not os.access(parsed.romper_bin, os.X_OK):
        raise SystemExit(
            f"installed romper console script not found: {parsed.romper_bin}"
        )

    open_fds = _install_launch_gate(
        ready_fd=parsed.ready_fd,
        release_fd=parsed.release_fd,
        timeout=parsed.timeout,
    )
    try:
        sys.argv = [str(parsed.romper_bin), *cli_argv]
        runpy.run_path(str(parsed.romper_bin), run_name="__main__")
        return 0
    finally:
        for index, fd in enumerate(open_fds):
            if fd is not None:
                os.close(fd)
                open_fds[index] = None


if __name__ == "__main__":
    raise SystemExit(main())

"""Test-only child bootstrap for observing romper CLI codex fixture launches."""

import argparse
import json
import os
import runpy
import sys
from pathlib import Path


def _append_observer_line(observer_path: Path, payload: dict[str, object]) -> None:
    """Append one JSON line and sync it, so a later SIGKILL keeps the record."""
    with observer_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _install_frame_observer(frames_path: Path) -> None:
    """Record one line per JSON-RPC frame, with the direction it travelled. The
    protocol test reads them back and checks each frame against the pinned
    schema, so it needs no Codex binary. Frames go to their own file: the
    launch observer's callers compare its lines one by one."""
    from romper.runs.adapters import codex as codex_mod

    original_send = codex_mod._send_frame

    def wrapped_send(proc: object, payload: dict[str, object]) -> None:
        _append_observer_line(frames_path, {"direction": "to_worker", "frame": payload})
        original_send(proc, payload)

    codex_mod._send_frame = wrapped_send

    original_parse = codex_mod._parse_frame

    def wrapped_parse(raw_line: bytes) -> dict[str, object]:
        frame = original_parse(raw_line)
        _append_observer_line(frames_path, {"direction": "from_worker", "frame": frame})
        return frame

    codex_mod._parse_frame = wrapped_parse


def _install_fixture_observer(observer_path: Path) -> None:
    """Record one line per worker launch: its worktree, its home, the argv the
    session really ran, and the PID it started. In the sandbox that PID is the
    only one this host can see, because the worker's own PIDs belong to the
    sandbox PID namespace."""
    from romper.runs.adapters import codex as codex_mod

    original_start = codex_mod.CodexSession.start

    def wrapped_start(*args: object, **kwargs: object) -> object:
        session = original_start(*args, **kwargs)
        _append_observer_line(
            observer_path,
            {
                "call": "fixture.start",
                "worktree": str(kwargs["worktree"]),
                "home": str(kwargs["home_dir"]),
                "argv": [str(part) for part in session.proc.args],
                "pid": session.proc.pid,
            },
        )
        return session

    codex_mod.CodexSession.start = wrapped_start


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw_argv:
        raise SystemExit("fixture observer requires '--' before romper CLI arguments")
    split_index = raw_argv.index("--")
    driver_argv = raw_argv[:split_index]
    cli_argv = raw_argv[split_index + 1 :]

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--observer", type=Path, required=True)
    parser.add_argument("--romper-bin", type=Path, required=True)
    parser.add_argument("--frames", type=Path)
    parsed = parser.parse_args(driver_argv)

    if not parsed.romper_bin.is_file() or not os.access(parsed.romper_bin, os.X_OK):
        raise SystemExit(
            f"installed romper console script not found: {parsed.romper_bin}"
        )

    _install_fixture_observer(parsed.observer)
    if parsed.frames is not None:
        _install_frame_observer(parsed.frames)
    sys.argv = [str(parsed.romper_bin), *cli_argv]
    runpy.run_path(str(parsed.romper_bin), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

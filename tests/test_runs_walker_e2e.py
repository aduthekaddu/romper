"""The snapshot walker: a standalone subprocess streams the worker checkout.

The walker runs under a plain interpreter with no `romper` on its path, so
these tests run the installed script directly from an empty directory, and
drive the parent's side through the CLI.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS
from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _create_args,
    _fault_launcher,
    _observer_lines,
    _ref_exists,
    _run_id_args,
)

from romper.runs import worktree

pytest_plugins = ["test_runs_core_e2e"]

LATEST_REF = "refs/romper/latest"
TREE_FILES = {
    "README.md": b"top\n",
    "empty.txt": b"",
    "nested/deep.txt": b"deep\n",
    "nested/more/deeper.txt": b"deeper\n",
    "tool.sh": b"#!/bin/sh\n",
}
# Every file this tree holds, in the order a sorted walk reaches them.
TREE_ORDER = (
    "README.md",
    "empty.txt",
    "nested/deep.txt",
    "nested/more/deeper.txt",
    "tool.sh",
)
GENEROUS = {"max_files": 10, "max_file_bytes": 4096, "max_depth": 8}


def _installed_walker(tmp_path: Path) -> Path:
    """The bundled walker, copied into a directory that holds nothing else, so
    a run of it can reach neither `romper` nor any installed package."""
    script = Path(worktree.__file__).resolve().with_name("_snapshot_walker.py")
    assert script.is_file() and not script.is_symlink(), (
        f"the bundled snapshot walker is missing: {script}"
    )
    alone = tmp_path / "walker-alone"
    alone.mkdir()
    copy = alone / script.name
    copy.write_bytes(script.read_bytes())
    assert sorted(path.name for path in alone.iterdir()) == [script.name]
    return copy


def _seed_tree(root: Path) -> None:
    """A checkout with a nested path, an empty file, an executable file, and a
    top .git the walker must skip."""
    root.mkdir()
    for rel_path, content in TREE_FILES.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (root / "tool.sh").chmod(0o700)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_bytes(b"[core]\n")


def _run_walker(
    script: Path, root: Path, *extra: str, **limits: int
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(script),
            "--root",
            str(root),
            "--max-files",
            str(limits["max_files"]),
            "--max-file-bytes",
            str(limits["max_file_bytes"]),
            "--max-depth",
            str(limits["max_depth"]),
            *extra,
        ],
        cwd=script.parent,
        capture_output=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
    )


def _frames(raw: bytes) -> list[dict[str, object]]:
    """Read the stream the way the parent does: a JSON line, and for an entry
    the exact number of bytes its header names."""
    frames: list[dict[str, object]] = []
    position = 0
    while position < len(raw):
        line_end = raw.find(b"\n", position)
        assert line_end != -1, raw[position:]
        frame = json.loads(raw[position:line_end])
        assert isinstance(frame, dict), frame
        position = line_end + 1
        if "path" in frame:
            size = frame["size"]
            assert isinstance(size, int), frame
            frame["content"] = raw[position : position + size]
            position += size
        frames.append(frame)
    return frames


def test_walker_runs_standalone_with_limits_from_argv(tmp_path: Path) -> None:
    """The walker needs only the standard library and its argv: it streams
    every file under --root once, with its mode and its exact bytes, skips the
    checkout's own .git, and ends with a complete frame."""
    script = _installed_walker(tmp_path)
    root = tmp_path / "worktree"
    _seed_tree(root)

    result = _run_walker(script, root, **GENEROUS)
    assert result.returncode == 0, result.stderr
    assert result.stderr == b"", result.stderr
    frames = _frames(result.stdout)
    assert frames[-1] == {"end": "complete", "files": len(TREE_ORDER)}
    assert [frame["path"] for frame in frames[:-1]] == list(TREE_ORDER)
    assert [frame["content"] for frame in frames[:-1]] == [
        TREE_FILES[path] for path in TREE_ORDER
    ]
    assert [frame["mode"] for frame in frames[:-1]] == [
        "100755" if path == "tool.sh" else "100644" for path in TREE_ORDER
    ]
    assert ".git" not in result.stdout.decode("utf-8", "replace")


@pytest.mark.parametrize(
    ("limits", "reason", "entries"),
    (
        ({**GENEROUS, "max_files": 2}, "max_files", 2),
        ({**GENEROUS, "max_depth": 1}, "max_depth", 3),
        ({**GENEROUS, "max_file_bytes": 4}, "max_file_bytes", 2),
    ),
)
def test_walker_stops_at_the_limits_in_its_argv(
    tmp_path: Path, limits: dict[str, int], reason: str, entries: int
) -> None:
    """Each limit stops the walk with a refusal frame and a non-zero exit."""
    script = _installed_walker(tmp_path)
    root = tmp_path / "worktree"
    _seed_tree(root)

    result = _run_walker(script, root, **limits)
    assert result.returncode != 0, result.stdout
    frames = _frames(result.stdout)
    assert frames[-1] == {"end": "refused", "reason": reason}
    assert len(frames) - 1 == entries, frames


@pytest.mark.parametrize("unsafe", ("symlink", "fifo", "nested_dot_git"))
def test_walker_refuses_an_unsafe_checkout_entry(tmp_path: Path, unsafe: str) -> None:
    """O_NOFOLLOW under the root: a symbolic link, a special file and a .git
    below the top are refused, and the walker reads neither."""
    script = _installed_walker(tmp_path)
    root = tmp_path / "worktree"
    _seed_tree(root)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"SYNTHETIC-WALKER-OUTSIDE\n")
    if unsafe == "symlink":
        (root / "escape.txt").symlink_to(outside)
        reason = "symbolic_link"
    elif unsafe == "fifo":
        os.mkfifo(root / "pipe", 0o600)
        reason = "special_file"
    else:
        (root / "nested" / ".git").mkdir()
        reason = "dot_git_path"

    result = _run_walker(script, root, **GENEROUS)
    assert result.returncode != 0, result.stdout
    assert _frames(result.stdout)[-1] == {"end": "refused", "reason": reason}
    assert b"SYNTHETIC-WALKER-OUTSIDE" not in result.stdout


@pytest.mark.parametrize("label", ["another inode", "another device"])
def test_walker_refuses_a_checkout_that_is_not_the_one_it_was_sent_to(
    tmp_path: Path, label: str
) -> None:
    """The parent checks the checkout's owner through a descriptor and the
    walker opens the path, so the walker is told which directory that was. A
    path that names another directory by then is refused, whoever owns it."""
    script = _installed_walker(tmp_path)
    root = tmp_path / "worktree"
    _seed_tree(root)
    identity = root.stat()

    # The control: the walk runs when the path still names that directory.
    good = _run_walker(
        script,
        root,
        "--expect-dev",
        str(identity.st_dev),
        "--expect-ino",
        str(identity.st_ino),
        **GENEROUS,
    )
    assert good.returncode == 0, good.stderr
    assert _frames(good.stdout)[-1] == {"end": "complete", "files": len(TREE_ORDER)}

    device = identity.st_dev + (label == "another device")
    inode = identity.st_ino + (label == "another inode")
    result = _run_walker(
        script,
        root,
        "--expect-dev",
        str(device),
        "--expect-ino",
        str(inode),
        **GENEROUS,
    )
    assert result.returncode != 0, result.stdout
    assert _frames(result.stdout)[-1] == {"end": "refused", "reason": "root_changed"}


def _entry(
    path: str, content: bytes, *, mode: str = "100644", size: int | None = None
) -> bytes:
    header = {
        "mode": mode,
        "path": path,
        "size": len(content) if size is None else size,
    }
    return json.dumps(header, sort_keys=True).encode("utf-8") + b"\n" + content


def _end(**frame: object) -> bytes:
    return json.dumps(frame, sort_keys=True).encode("utf-8") + b"\n"


GOOD_ENTRY = _entry("README.md", b"top\n")
UNSAFE_STREAMS = {
    "escaping_path": _entry("../escape.txt", b"out\n") + _end(end="complete", files=1),
    "dot_git_path": _entry(".git/config", b"[core]\n") + _end(end="complete", files=1),
    "symlink_mode": _entry("link", b"target", mode="120000")
    + _end(end="complete", files=1),
    "short_content": _entry("README.md", b"top\n", size=99)
    + _end(end="complete", files=1),
    "oversized_file": _entry("big.bin", b"", size=64 * 1024 * 1024 + 1)
    + _end(end="complete", files=1),
    "repeated_path": GOOD_ENTRY + GOOD_ENTRY + _end(end="complete", files=2),
    "wrong_count": GOOD_ENTRY + _end(end="complete", files=2),
    "no_end_frame": GOOD_ENTRY,
    "refused": GOOD_ENTRY + _end(end="refused", reason="max_files"),
    # Every frame is checked, and nothing may follow the last one.
    "trailing_bytes": GOOD_ENTRY
    + _end(end="complete", files=1)
    + GOOD_ENTRY
    + _end(end="complete", files=2),
}


@pytest.mark.parametrize("unsafe", sorted(UNSAFE_STREAMS))
def test_snapshot_refuses_a_stream_its_walker_should_not_send(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path, unsafe: str
) -> None:
    """The reader is the trust boundary: on the host the walk runs as the
    worker, so every frame is checked here against this side's own limits. A
    stream that breaks one of them fails the run closed and publishes nothing,
    whatever the walker said about it."""
    runs_env = unserved_runs_env
    stream = tmp_path / "walker-stream"
    stream.write_bytes(UNSAFE_STREAMS[unsafe])
    observer = tmp_path / "walker-stream.jsonl"
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("walker_sends_file", observer, stream),
    )
    assert daemon.notify == "READY=1", daemon.output()

    result, payload = _cli_payload(
        runs_env, _create_args(runs_env, f"SYNTHETIC-WALKER-{unsafe}", "--wait")
    )
    assert result.returncode == 1, _cli_output(result)
    assert payload["error"] == "snapshot_unsafe", payload
    assert _observer_lines(observer) == [{"fault": "walker_sends_file"}]

    run_id = str(payload["run_id"])
    _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
    assert shown["state"] == "failed", shown
    assert shown["snapshot_status"] == "failed", shown
    assert shown["revision_sha"] is None, shown
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    assert not _ref_exists(runs_env, snapshots_git, LATEST_REF)


def test_snapshot_fails_closed_when_the_walker_stops_sending(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A walker that sends nothing ends the snapshot, instead of holding the
    run's thread open.

    The walk is unbounded work on a tree the worker wrote: a directory with
    enough entries keeps the walker busy without reaching any limit, and the
    reader has no way to tell that from a walker that hangs. Either way the
    run must settle, so the reader waits a bounded time for the next bytes.
    """
    runs_env = unserved_runs_env
    observer = tmp_path / "walker-stalls.jsonl"
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("walker_stalls", observer),
    )
    assert daemon.notify == "READY=1", daemon.output()

    started = time.monotonic()
    result, payload = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-WALKER-STALLED", "--wait")
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 1, _cli_output(result)
    assert payload["error"] == "snapshot_unsafe", payload
    assert _observer_lines(observer) == [{"fault": "walker_stalls"}]
    assert elapsed < CLI_TIMEOUT_SECONDS / 2, f"the run took {elapsed:.1f}s to settle"

    run_id = str(payload["run_id"])
    _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
    assert shown["state"] == "failed", shown
    assert shown["snapshot_status"] == "failed", shown
    assert shown["revision_sha"] is None, shown
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    assert not _ref_exists(runs_env, snapshots_git, LATEST_REF)


def test_snapshot_fails_closed_when_walker_dies(
    unserved_runs_env: LocalRunsEnv, run_daemon, tmp_path: Path
) -> None:
    """A walker that streams part of a checkout and dies leaves the run failed
    with nothing published: the parent trusts the end frame, not the bytes it
    already read."""
    runs_env = unserved_runs_env
    observer = tmp_path / "walker-dies.jsonl"
    daemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_fault_launcher("walker_dies_mid_stream", observer),
    )
    assert daemon.notify == "READY=1", daemon.output()

    result, payload = _cli_payload(
        runs_env, _create_args(runs_env, "SYNTHETIC-WALKER-KILLED", "--wait")
    )
    assert result.returncode == 1, _cli_output(result)
    assert payload["error"] == "snapshot_unsafe", payload
    run_id = str(payload["run_id"])
    assert _observer_lines(observer) == [{"fault": "walker_dies_mid_stream"}]

    _, shown = _cli_payload(runs_env, _run_id_args(runs_env, "show", run_id))
    assert shown["state"] == "failed", shown
    assert shown["snapshot_status"] == "failed", shown
    assert shown["revision_sha"] is None, shown
    assert shown["tree_sha"] is None, shown
    assert shown["resumable"] is False, shown
    snapshots_git = runs_env.state_dir / "runs" / run_id / "snapshots.git"
    assert not _ref_exists(runs_env, snapshots_git, LATEST_REF)

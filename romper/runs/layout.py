"""Where run data lives on disk, and who must own it."""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from romper.runs import (
    check_private_dir,
    open_local_root,
    open_private_subdir,
    open_validated_local_root,
    verify_local_root_path,
)

DATABASE = "runs.sqlite3"
AUDIT_FILE = "runs-audit.jsonl"
WORKTREE = "worktree"
HOME = "home"
SNAPSHOTS = "snapshots.git"

_STATE_DIR = "state"
_RUNS_DIR = "runs"
_LOGS_DIR = "logs"
_RESERVED_DIRS = frozenset({_LOGS_DIR, _STATE_DIR})


@dataclass(frozen=True)
class RunsLayout:
    """The run root, a descriptor opened on it, and the worktree owner.

    Every run path and every directory under the root comes from here.
    """

    root: Path
    root_fd: int
    worker_uid: int

    @classmethod
    def local(cls, root: Path) -> Self:
        root_fd, resolved_root = open_local_root(root)
        return cls(root=resolved_root, root_fd=root_fd, worker_uid=os.geteuid())

    @property
    def database(self) -> Path:
        return self.root / _STATE_DIR / DATABASE

    @property
    def reserved_dirs(self) -> frozenset[str]:
        """Top-level names under the root that hold run data, not repositories."""
        return _RESERVED_DIRS

    def run_dir(self, run_id: str) -> Path:
        return self.root / _STATE_DIR / _RUNS_DIR / run_id

    def verify_root(self) -> None:
        verify_local_root_path(self.root_fd, self.root)

    def reopen_root(self) -> int:
        """Open the root again by path, checking its ancestry."""
        return open_validated_local_root(self.root)

    def open_state_dir(self, *, create: bool) -> int:
        return open_private_subdir(self.root_fd, _STATE_DIR, create=create)

    def open_run_dir(self, run_id: str, *, create: bool) -> int:
        """Open a run's directory. With create, the run directory must be new."""
        state_fd = self.open_state_dir(create=create)
        try:
            runs_fd = open_private_subdir(state_fd, _RUNS_DIR, create=create)
        finally:
            os.close(state_fd)
        try:
            return open_private_subdir(runs_fd, run_id, create=create, exclusive=create)
        finally:
            os.close(runs_fd)

    def open_logs_dir(self) -> int:
        check_private_dir(self.root_fd, "audit directory")
        try:
            os.mkdir(_LOGS_DIR, 0o700, dir_fd=self.root_fd)
        except FileExistsError:
            pass
        logs_fd = os.open(
            _LOGS_DIR,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=self.root_fd,
        )
        try:
            check_private_dir(logs_fd, "audit directory")
            return logs_fd
        except BaseException:
            os.close(logs_fd)
            raise

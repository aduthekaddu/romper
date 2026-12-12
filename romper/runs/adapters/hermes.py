"""The standalone Hermes runtime a coding run drives.

Hermes ships an install script, not a binary, and the install the desktop uses
is in the romper account's home, which no sandbox mounts and whose sign-ins
are the desktop's. So `96-runs.sh` builds a second copy of the same pinned
tree under `/opt`, root-owned and writable by nobody else, and a run binds
that copy read-only.

The row for `hermes` has no `binary_sha256` to check, because a script is
pinned by its commit and setup is where that commit is verified. What is left
for a run to check, every time, is that the tree setup built is still there
and is still only root's to change. This module is the one place that answers
both: where the program is, and why it cannot be used.
"""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from romper import catalog
    from romper.runs.layout import RunsLayout
    from romper.runs.readiness import Reason

# The folder install.sh makes and setup refuses to share with anyone. Every
# check below starts here: a path says nothing about the tree at it while a
# directory above it may be a link to somewhere else.
RUNTIME_ROOT = Path("/opt/romper")
# One tree per catalog version, beside the apps `romper apps` installs and
# outside every account's home.
RUNTIME_PARENT = RUNTIME_ROOT / "apps" / "hermes-run"
# The one reason code this module reports: a run cannot tell a missing tree
# from a tree it may not trust, and neither is a missing sign-in.
RUNTIME_ABSENT = "runtime_absent"


@dataclass(frozen=True)
class Runtime:
    """One version of the runtime: romper's own folder, the tree setup builds
    inside it, and the program a run launches inside that."""

    root: Path
    tree: Path
    binary: Path

    @property
    def version(self) -> str:
        return self.tree.name

    @property
    def sandbox_tree(self) -> Path:
        return RUNTIME_PARENT / self.version

    @property
    def chain(self) -> tuple[Path, ...]:
        """The program and every directory from romper's own folder down to it.

        Each has to be the trusted user's own, a directory and no link, and
        writable by nobody else. A directory anyone else may write is a
        directory they can put another program in, and the pin would then
        cover a file a run does not run. A link anywhere on the chain is a
        whole other tree at the recorded path, whose own contents say nothing
        about who may change what the link points at, so the chain starts at
        the folder install.sh made rather than at the version directory.
        """
        parts = self.binary.relative_to(self.root).parts
        return tuple(
            self.root.joinpath(*parts[:depth]) for depth in range(len(parts) + 1)
        )


def runtime(layout: RunsLayout, recipe: catalog.Recipe) -> Runtime:
    """Where setup put the runtime this recipe pins.

    Both paths come from the recipe's own home-relative paths, against the
    home setup gives the install script, so the tree a run reads and the tree
    setup builds cannot drift apart. A catalog version bump names a tree no
    setup has built yet, which reads as absent until setup runs again.
    """
    tree = layout.host_path(RUNTIME_PARENT / recipe.version)
    source = recipe.source
    if source.binary is None or not source.binary.startswith("~/"):
        raise ValueError(f"{recipe.id} names no program inside its install home")
    return Runtime(
        root=layout.host_path(RUNTIME_ROOT),
        tree=tree,
        binary=tree / source.binary.removeprefix("~/"),
    )


def runtime_reason(layout: RunsLayout, recipe: catalog.Recipe) -> Reason | None:
    """Why `hermes` runs cannot start, or None when the runtime is usable."""
    from romper.runs.readiness import Reason

    paths = runtime(layout, recipe)
    for path in paths.chain:
        wanted = "program" if path == paths.binary else "directory"
        try:
            info = path.lstat()
        except OSError as error:
            return Reason(
                RUNTIME_ABSENT,
                f"the Hermes runtime a run drives has no {wanted} at {path} "
                f"({error.strerror}), so run setup again to build it",
            )
        kind = (
            stat.S_ISREG(info.st_mode)
            if path == paths.binary
            else stat.S_ISDIR(info.st_mode)
        )
        if not kind:
            return Reason(
                RUNTIME_ABSENT,
                f"{path} is not the {wanted} setup built for the Hermes "
                "runtime, so romper will not run what is there",
            )
        if info.st_uid != layout.trusted_uid or info.st_mode & 0o022:
            return Reason(
                RUNTIME_ABSENT,
                f"{path} is not owned by uid {layout.trusted_uid} alone, or "
                "another account may write it, so romper will not run the "
                "Hermes runtime it is part of",
            )
    return None

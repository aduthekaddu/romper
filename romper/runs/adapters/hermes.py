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

The program is not the launcher the catalog names. That one looks for its
packages under the home of the account that runs it, and a run's home is its
own and holds none. The install script records which package environment it
built, and the program inside that environment carries its packages with it.
"""

from __future__ import annotations

import json
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from romper.runs import RunError

if TYPE_CHECKING:
    from romper import catalog
    from romper.runs.layout import RunsLayout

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
# Where the install script keeps its record of a checkout's package environment,
# beside the checkout, and the program inside that environment.
INSTALLS = "installs"
RECORDS = "*/facts.json"
PROGRAM = "bin/hermes"


@dataclass(frozen=True)
class Runtime:
    """One version of the runtime: the tree setup builds and the program a run
    launches inside it."""

    tree: Path
    binary: Path

    @property
    def version(self) -> str:
        return self.tree.name

    @property
    def sandbox_tree(self) -> Path:
        return RUNTIME_PARENT / self.version


def _absent(message: str) -> RunError:
    return RunError(RUNTIME_ABSENT, message)


def _require_own(layout: RunsLayout, path: Path, *, directory: bool) -> None:
    """Refuse a path that another account could change or stand in for.

    Every directory from romper's own folder down to it, and the path itself,
    has to be the trusted user's own, no link, and writable by nobody else. A
    directory anyone else may write is a directory they can put another
    program in. A link anywhere on the chain is a whole other tree at the
    recorded path, whose own contents say nothing about who may change what
    the link points at, so the chain starts at the folder install.sh made
    rather than at the version directory.
    """
    root = layout.host_path(RUNTIME_ROOT)
    parts = path.relative_to(root).parts
    for depth in range(len(parts) + 1):
        step = root.joinpath(*parts[:depth])
        plain = stat.S_ISDIR if directory or depth < len(parts) else stat.S_ISREG
        wanted = "directory" if plain is stat.S_ISDIR else "file"
        try:
            info = step.lstat()
        except OSError as error:
            raise _absent(
                f"the Hermes runtime a run drives has no {wanted} at {step} "
                f"({error.strerror}), so run setup again to build it"
            ) from None
        if not plain(info.st_mode):
            raise _absent(
                f"{step} is not the {wanted} setup built for the Hermes "
                "runtime, so romper will not run what is there"
            )
        if info.st_uid != layout.trusted_uid or info.st_mode & 0o022:
            raise _absent(
                f"{step} is not owned by uid {layout.trusted_uid} alone, or "
                "another account may write it, so romper will not run the "
                "Hermes runtime it is part of"
            )


def _environment(record: Path, sandbox_tree: Path) -> PurePosixPath:
    """The package environment this record names, relative to the tree. A path
    with a character no terminal prints is none the install script makes, and
    some of those characters no file system call takes."""
    try:
        recorded = json.loads(record.read_bytes())["packages"]["venv"]["environment"]
        environment = PurePosixPath(recorded).relative_to(sandbox_tree)
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        environment = None
    if (
        environment is None
        or ".." in environment.parts
        or not str(environment).isprintable()
    ):
        raise _absent(
            f"{record} names no package environment inside {sandbox_tree}, so "
            "remove that tree and run setup again to build it"
        )
    return environment


def runtime(layout: RunsLayout, recipe: catalog.Recipe) -> Runtime:
    """The runtime setup built for this recipe, or `runtime_absent`.

    The paths come from the recipe's own home-relative checkout, against the
    home setup gives the install script, and from the record that script left
    beside it, so the tree a run reads and the tree setup builds cannot drift
    apart. A catalog version bump names a tree no setup has built yet, which
    reads as absent until setup runs again. The record is read only once
    nobody else could have written it, and so is the program it leads to.
    """
    source = recipe.source
    if source.checkout is None or not source.checkout.startswith("~/"):
        raise ValueError(f"{recipe.id} names no checkout inside its install home")
    sandbox_tree = RUNTIME_PARENT / recipe.version
    tree = layout.host_path(sandbox_tree)
    installs = (tree / source.checkout.removeprefix("~/")).with_name(INSTALLS)
    _require_own(layout, installs, directory=True)
    records = sorted(installs.glob(RECORDS))
    if len(records) != 1:
        raise _absent(
            f"the Hermes runtime at {tree} holds {len(records)} records of a "
            "package environment and a run needs one, so remove that tree and "
            "run setup again to build it"
        )
    _require_own(layout, records[0], directory=False)
    binary = tree / _environment(records[0], sandbox_tree) / PROGRAM
    _require_own(layout, binary, directory=False)
    return Runtime(tree=tree, binary=binary)

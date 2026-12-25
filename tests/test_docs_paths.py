"""The documents name only host paths romper's own code holds.

`docs/host.md`, `docs/threat-model.md`, `docs/runs.md` and `ARCHITECTURE.md`
tell an operator where romper keeps things on the host. A path that is wrong
there is worse than no path: the operator reads the wrong file, or trusts an
owner and a mode that nothing sets. So every absolute path those documents
print in backticks, under the trees romper writes to, has to be a path the
code itself names.

The paths the code names are collected, never listed here. A test that held
the same strings as the documents would only prove the two copies agree. They
come from importing every module of the `romper` package and reading its
`Path` and path-shaped string constants, and from the literal paths in
`remote/`, which is the code that creates them on the host. A document may
also name a parent of such a path, because `/etc/romper/secrets` is where
`/etc/romper/secrets/runs-webhook.key` lives whether or not a constant spells
the directory out.
"""

import importlib
import pathlib
import pkgutil
import re
import subprocess
from pathlib import Path

import pytest

import romper

ROOT = Path(__file__).resolve().parent.parent
DOCUMENTS = (
    "docs/host.md",
    "docs/threat-model.md",
    "docs/runs.md",
    "ARCHITECTURE.md",
)
# The trees romper writes to on a host. A path outside them, such as
# `/etc/ssl/certs`, belongs to the distribution and is not romper's to hold.
# `/opt/romper` is in the list because the Hermes runtime a run executes and
# the sandbox copy it runs inside both live there.
TREES = (
    "/etc/romper",
    "/opt/romper",
    "/run",
    "/var/lib/romper",
    "/var/log/romper",
)
BACKTICKED = re.compile(r"`([^`\n]+)`")
# An absolute path as a document or a shell script writes one. A shell variable
# or a brace makes it not a literal path, so those characters end the match.
LITERAL = re.compile(r"/[A-Za-z0-9._/-]+")


def _under_a_tree(text: str) -> bool:
    return any(text == tree or text.startswith(f"{tree}/") for tree in TREES)


def documented_paths(text: str) -> set[str]:
    """Every absolute path under those trees this document backticks."""
    found = set()
    for match in BACKTICKED.finditer(text):
        token = match.group(1).rstrip("/")
        if LITERAL.fullmatch(token) and _under_a_tree(token):
            found.add(token)
    return found


def _module_strings() -> set[str]:
    """Every path-shaped constant the `romper` package holds, module level and
    class level, so a dataclass field default counts as the code naming it."""
    found: set[str] = set()

    def keep(value: object) -> None:
        if isinstance(value, pathlib.PurePath):
            value = str(value)
        if isinstance(value, str) and _under_a_tree(value.rstrip("/")):
            found.add(value.rstrip("/"))

    for found_module in pkgutil.walk_packages(romper.__path__, "romper."):
        module = importlib.import_module(found_module.name)
        for name, value in vars(module).items():
            if name.startswith("__"):
                continue
            keep(value)
            if isinstance(value, type):
                for attribute, inner in vars(value).items():
                    if not attribute.startswith("__"):
                        keep(inner)
    return found


def _remote_literals() -> set[str]:
    """Every absolute path written out in `remote/`, which is what makes these
    directories, units and files on the host."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "remote"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    found: set[str] = set()
    for name in filter(None, listed):
        try:
            text = (ROOT / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in LITERAL.finditer(text):
            token = match.group(0).rstrip("/")
            if _under_a_tree(token):
                found.add(token)
    return found


@pytest.fixture(scope="module")
def named() -> frozenset[str]:
    return frozenset(_module_strings() | _remote_literals())


def unnamed(paths: set[str], named: frozenset[str]) -> list[str]:
    """The paths of `paths` the code does not name, nor name anything inside."""
    return sorted(
        path
        for path in paths
        if path not in named and not any(held.startswith(f"{path}/") for held in named)
    )


@pytest.mark.parametrize("document", DOCUMENTS)
def test_host_documents_name_only_paths_the_code_holds(
    document: str, named: frozenset[str]
) -> None:
    paths = documented_paths((ROOT / document).read_text(encoding="utf-8"))
    assert paths, f"{document} backticks no host path at all"
    assert unnamed(paths, named) == [], document


def test_a_path_the_code_does_not_hold_is_reported(named: frozenset[str]) -> None:
    """The fault gate: a plausible path nothing creates is found, while the
    real one beside it and a parent of a real one both pass."""
    planted = (
        "`/etc/romper/secrets/runs-token` and `/var/lib/romper/run` "
        "and `/opt/romper/apps/hermes-runtime`"
    )
    real = (
        "`/etc/romper/secrets/runs-tokens` and `/var/lib/romper/runs` "
        "and `/opt/romper/apps/hermes-run`"
    )
    assert unnamed(documented_paths(planted), named) == [
        "/etc/romper/secrets/runs-token",
        "/opt/romper/apps/hermes-runtime",
        "/var/lib/romper/run",
    ]
    assert unnamed(documented_paths(real), named) == []
    assert unnamed(documented_paths("`/etc/romper/secrets`"), named) == []


def test_only_backticked_absolute_paths_under_those_trees_are_read() -> None:
    text = (
        "`/etc/romper/romper.toml` and /etc/romper/loose and `/etc/ssl/certs` "
        "and `romper run serve` and `/run/romper-runs/` and `$ETC/romper.toml`"
    )
    assert documented_paths(text) == {
        "/etc/romper/romper.toml",
        "/run/romper-runs",
    }

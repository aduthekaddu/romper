"""Only romper/runs/layout.py names the places where run data lives."""

import ast
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAYOUT = ROOT / "romper/runs/layout.py"
SOURCES = [
    *sorted((ROOT / "romper/runs").rglob("*.py")),
    ROOT / "romper/commands/run.py",
]
# Names of git's own directories inside a repository's .git, not run paths.
GIT_LAYOUT_NAMES = frozenset({"OPTIONAL_TOP_DIRS"})
# Constants that name something a client sends or a protocol carries, not a
# place on disk: the run service's route table, its query filters, and the ASGI
# scope key its gate leaves a grant in. A word like `state` or `runs` means a
# run directory in a path and a URL segment in a route, and only a path is this
# module's business.
WIRE_NAMES = frozenset(
    {"ROUTES", "LIST_FILTERS", "REPO_FILTER", "STATE_FILTER", "SCOPE_STATE"}
)
EXEMPT_NAMES = GIT_LAYOUT_NAMES | WIRE_NAMES
RUN_PATH_NAMES = frozenset(
    {
        "state",
        "runs",
        "logs",
        "runs.sqlite3",
        "daemon.lock",
        "worker.lock",
        "runs-audit.jsonl",
        "runs-audit.jsonl.1",
        "snapshots.git",
        "worktree",
        "home",
        "runs-tokens",
    }
)


def _path_literals(source: Path) -> list[str]:
    return _literals_in(source.read_text(encoding="utf-8"), source.relative_to(ROOT))


def _literals_in(text: str, label: object) -> list[str]:
    """Run path names used where a path is built: a / or + operand, an
    f-string part, a call argument, an assigned value or a default, including
    inside a tuple, list or set. Dict keys, subscripts and comparisons do not
    count. Each string counts when any of its / separated parts is a name."""
    tree = ast.parse(text, filename=str(label))
    exempt_lines = {
        line
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and any(
            isinstance(target, ast.Name) and target.id in EXEMPT_NAMES
            for target in (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
        )
        for line in range(node.lineno, (node.end_lineno or node.lineno) + 1)
    }
    seen: dict[tuple[int, int], ast.Constant] = {}
    for node in ast.walk(tree):
        for value in _built_values(node):
            for constant in _strings(value):
                seen[(constant.lineno, constant.col_offset)] = constant
    return [
        f"{label}:{constant.lineno}: {constant.value!r}"
        for _, constant in sorted(seen.items())
        if constant.lineno not in exempt_lines
        and any(part in RUN_PATH_NAMES for part in constant.value.split("/"))
    ]


def _built_values(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div | ast.Add):
        return [node.left, node.right]
    if isinstance(node, ast.Call):
        return [*node.args, *(keyword.value for keyword in node.keywords)]
    if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
        return [node.value]
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        return [*node.args.defaults, *filter(None, node.args.kw_defaults)]
    if isinstance(node, ast.JoinedStr):
        return [node]
    return []


def _strings(node: ast.AST) -> Iterator[ast.Constant]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node
    elif isinstance(node, ast.JoinedStr):
        for part in node.values:
            yield from _strings(part)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div | ast.Add):
        yield from _strings(node.left)
        yield from _strings(node.right)
    elif isinstance(node, ast.Tuple | ast.List | ast.Set):
        for element in node.elts:
            yield from _strings(element)
    elif isinstance(node, ast.Starred):
        yield from _strings(node.value)
    elif isinstance(node, ast.Call):
        for value in _built_values(node):
            yield from _strings(value)


def test_no_module_but_the_layout_builds_a_run_path():
    found = [
        hit for source in SOURCES if source != LAYOUT for hit in _path_literals(source)
    ]
    assert found == []


def test_the_check_finds_the_layout_paths():
    found = _path_literals(LAYOUT)
    for name in (
        "state",
        "runs",
        "logs",
        "runs.sqlite3",
        "daemon.lock",
        "worker.lock",
        "runs-audit.jsonl",
        "runs-tokens",
    ):
        assert any(hit.endswith(f": {name!r}") for hit in found), name


HIDDEN_RUN_PATHS = """\
database = f"{root}/state/runs.sqlite3"
runs_dir = root / "state/runs"
audit = "logs" + "/runs-audit.jsonl"
reserved = frozenset({"logs", "state"})
def snapshots(run_dir, name="snapshots.git"):
    return run_dir / name
"""


def test_the_check_finds_hidden_path_constructions():
    found = _literals_in(HIDDEN_RUN_PATHS, "example.py")
    for line in range(1, 6):
        assert any(hit.startswith(f"example.py:{line}: ") for hit in found), line

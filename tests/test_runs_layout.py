"""Only romper/runs/layout.py names the places where run data lives."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAYOUT = ROOT / "romper/runs/layout.py"
SOURCES = [
    *sorted((ROOT / "romper/runs").glob("*.py")),
    ROOT / "romper/commands/run.py",
]
RUN_PATH_NAMES = frozenset(
    {
        "state",
        "runs",
        "logs",
        "runs.sqlite3",
        "runs-audit.jsonl",
        "runs-audit.jsonl.1",
        "snapshots.git",
        "worktree",
        "home",
    }
)


def _path_literals(source: Path) -> list[str]:
    return _literals_in(source.read_text(encoding="utf-8"), source.relative_to(ROOT))


def _literals_in(text: str, label: object) -> list[str]:
    """Run path names used where a path is built: a / operand, a call
    argument, or an assigned constant. Dict keys and row fields do not count."""
    tree = ast.parse(text, filename=str(label))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            values = [node.left, node.right]
        elif isinstance(node, ast.Call):
            values = [*node.args, *(keyword.value for keyword in node.keywords)]
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            values = [node.value]
        else:
            continue
        found.extend(
            f"{label}:{value.lineno}: {value.value!r}"
            for value in values
            if isinstance(value, ast.Constant) and value.value in RUN_PATH_NAMES
        )
    return found


def test_no_module_but_the_layout_builds_a_run_path():
    found = [
        hit for source in SOURCES if source != LAYOUT for hit in _path_literals(source)
    ]
    assert found == []


def test_the_check_finds_the_layout_paths():
    found = _path_literals(LAYOUT)
    for name in ("state", "runs", "logs", "runs.sqlite3", "runs-audit.jsonl"):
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

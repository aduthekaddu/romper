"""One path for every run mutation, and one table for every run error.

Two of these tests read romper's own source. They are the levers that keep a
later transport from growing its own copy of a mutation's steps, and keep a new
refusal from reaching a client with no status: a REST route and an MCP tool each
answer from `romper/runs/errors.py`, so a code with no row there would have no
answer at all.

The third test is the prompt bound. It lives in the operations layer, so the
CLI and every later transport accept the same prompts.
"""

import ast
import hashlib
import json
from pathlib import Path

from test_runs_core_e2e import (
    LocalRunsEnv,
    _cli_output,
    _read_audit_records,
)
from test_runs_resume_e2e import _completed_run, _turn_rows

from romper.runs import MAX_PROMPT_BYTES, RunError
from romper.runs.errors import (
    FALLBACK_STATUS,
    HOST_FAILED_MESSAGE,
    HTTP_STATUS,
    LOCAL_ONLY,
    error_status,
    remote_body,
)

pytest_plugins = ["test_runs_core_e2e"]

PACKAGE = Path(__file__).resolve().parent.parent / "romper"
# A run id of the right shape, and a path of this host's as a message the
# daemon's own work carries one.
RUN_ID = "0123456789abcdef"
HOST_PATH_MARKER = "/usr/bin/synthetic-host-program"
# What a mutation writes before it acts. Only the operations layer may write
# one, so that every transport's record carries the same fields.
MUTATION_RECORDS = (
    "record_create",
    "record_denied_create",
    "record_denied",
    "record_turn",
    "record_control",
)
MUTATION_PATH = "romper/runs/operations.py"
# The two names romper raises a refusal through: the error itself, and the
# refusal a transition returns for a caller to raise.
RAISERS = ("RunError", "Refusal")
# A first argument the scan cannot read is a code another site produced and
# this one passes on. These node types are the pass-through shapes; a formatted
# or built-up code would be none of them, and no site may invent one.
PASS_THROUGH = (ast.Name, ast.Attribute, ast.Subscript, ast.Call)


def _sources() -> dict[Path, ast.Module]:
    return {
        path: ast.parse(path.read_text(encoding="utf-8"), str(path))
        for path in sorted(PACKAGE.rglob("*.py"))
    }


def _where(path: Path, node: ast.AST) -> str:
    return f"{path.relative_to(PACKAGE.parent)}:{node.lineno}"


def _module_strings(trees: dict[Path, ast.Module]) -> dict[str, set[str]]:
    """Every module-level name bound to a string, or to a mapping of strings.

    `WORKER_PROTOCOL_ERROR` and `SETTLED_RUN_ERRORS[state]` are codes as much
    as a literal is, so the scan resolves both.
    """
    found: dict[str, set[str]] = {}
    for tree in trees.values():
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if not isinstance(target, ast.Name):
                continue
            values = (
                node.value.values if isinstance(node.value, ast.Dict) else [node.value]
            )
            for value in values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    found.setdefault(target.id, set()).add(value.value)
    return found


def _literal_arguments(call: ast.Call) -> dict[object, str]:
    """This call's string arguments, by position and by keyword."""
    given: dict[object, str] = {}
    for index, argument in enumerate(call.args):
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            given[index] = argument.value
    for keyword in call.keywords:
        value = keyword.value
        if (
            keyword.arg is not None
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            given[keyword.arg] = value.value
    return given


def _call_arguments(
    trees: dict[Path, ast.Module],
) -> dict[str, list[dict[object, str]]]:
    sites: dict[str, list[dict[object, str]]] = {}
    for tree in trees.values():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            name = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr
                if isinstance(function, ast.Attribute)
                else None
            )
            if name is not None:
                sites.setdefault(name, []).append(_literal_arguments(node))
    return sites


def _parameter_strings(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    parameter: str,
    sites: dict[str, list[dict[object, str]]],
) -> set[str]:
    """The strings that reach one parameter: its default, and every literal a
    caller inside romper passes for it."""
    arguments = function.args
    positional = arguments.posonlyargs + arguments.args
    names = [one.arg for one in positional]
    index = names.index(parameter) if parameter in names else None
    defaults: dict[str, ast.expr | None] = dict(
        zip(
            names[len(names) - len(arguments.defaults) :],
            arguments.defaults,
            strict=True,
        )
    )
    defaults.update(
        {
            one.arg: default
            for one, default in zip(
                arguments.kwonlyargs, arguments.kw_defaults, strict=True
            )
        }
    )
    found: set[str] = set()
    default = defaults.get(parameter)
    if isinstance(default, ast.Constant) and isinstance(default.value, str):
        found.add(default.value)
    for site in sites.get(function.name, []):
        for key in (parameter, index):
            if key is not None and key in site:
                found.add(site[key])
    return found


def _enclosing_function(
    node: ast.AST, parents: dict[ast.AST, ast.AST]
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node
    return None


def _error_codes() -> tuple[dict[str, list[str]], list[str]]:
    """Every run error code romper's own source raises, and the sites whose
    code the scan could not read."""
    trees = _sources()
    strings = _module_strings(trees)
    sites = _call_arguments(trees)
    codes: dict[str, list[str]] = {}
    indirect: list[str] = []
    for path, tree in trees.items():
        parents = {
            child: node
            for node in ast.walk(tree)
            for child in ast.iter_child_nodes(node)
        }
        subclass_bodies = {
            inner
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef)
            and any(
                isinstance(base, ast.Name) and base.id == "RunError"
                for base in node.bases
            )
            for inner in ast.walk(node)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            function = node.func
            name = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr
                if isinstance(function, ast.Attribute)
                else None
            )
            # A subclass of RunError names its own code where it calls up to
            # RunError's own constructor.
            if name == "__init__" and node in subclass_bodies:
                pass
            elif name not in RAISERS:
                continue
            first = node.args[0]
            pieces = first.values if isinstance(first, ast.BoolOp) else [first]
            for piece in pieces:
                if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                    codes.setdefault(piece.value, []).append(_where(path, node))
                    continue
                read: set[str] = set()
                if isinstance(piece, ast.Name) and piece.id in strings:
                    read = strings[piece.id]
                elif (
                    isinstance(piece, ast.Subscript)
                    and isinstance(piece.value, ast.Name)
                    and piece.value.id in strings
                ):
                    read = strings[piece.value.id]
                elif isinstance(piece, ast.Name):
                    enclosing = _enclosing_function(node, parents)
                    if enclosing is not None:
                        read = _parameter_strings(enclosing, piece.id, sites)
                if read:
                    for code in read:
                        codes.setdefault(code, []).append(_where(path, node))
                else:
                    assert isinstance(piece, PASS_THROUGH), (
                        f"{_where(path, node)} builds its error code instead of "
                        "naming one; every code is a literal or a constant, so "
                        f"{MUTATION_PATH}'s callers can map it to a status"
                    )
                    indirect.append(_where(path, node))
    return codes, indirect


def test_every_run_error_code_has_a_status() -> None:
    codes, indirect = _error_codes()
    assert codes, "the scan read no error code at all"
    # Every site the scan could not read passes on a code another site named.
    assert all(isinstance(one, str) for one in indirect)

    classified = set(HTTP_STATUS) | set(LOCAL_ONLY)
    missing = sorted(set(codes) - classified)
    assert not missing, (
        "every run error code needs a row in romper/runs/errors.py: give each "
        f"of these a status in HTTP_STATUS, or name it in LOCAL_ONLY: {missing}"
    )
    stale = sorted(classified - set(codes))
    assert not stale, f"romper/ raises none of these codes any more: {stale}"
    both = sorted(set(HTTP_STATUS) & set(LOCAL_ONLY))
    assert not both, f"a code answers either a status or nothing: {both}"
    assert all(100 <= status <= 599 for status in HTTP_STATUS.values())


def test_every_five_hundred_answers_one_fixed_message() -> None:
    """Every code the host answers 500 for, read from romper's own source.

    A 500 is the host saying that its own work failed. Those messages are
    written for the operator's terminal and some name a path or a program of
    this host; the daemon's own codes, which no route answers on purpose, are
    500 as well. So a remote answer carries the code, this module's own
    message, and only the fields that name what the client asked about.
    """
    codes, _ = _error_codes()
    fixed = sorted(code for code in codes if error_status(code) == FALLBACK_STATUS)
    assert fixed, "the scan read no code the host answers 500 for"
    assert set(LOCAL_ONLY) <= set(fixed), "a code no route answers must answer 500"
    for code in fixed:
        error = RunError(
            code,
            f"{HOST_PATH_MARKER} could not answer",
            run_id=RUN_ID,
            state="failed",
        )
        assert remote_body(error) == {
            "error": code,
            "message": HOST_FAILED_MESSAGE,
            "run_id": RUN_ID,
            "state": "failed",
        }, code
    # Every other class still says what it refused, which is what a client
    # acts on: a request it got wrong, a scope it lacks, or a state to wait
    # out. Those messages are romper's own fixed text.
    told = RunError("run_not_found", "no run of this root has that id")
    assert remote_body(told) == {
        "error": "run_not_found",
        "message": "no run of this root has that id",
    }


def test_only_operations_writes_mutation_audit_records() -> None:
    writers: dict[str, list[str]] = {}
    for path, tree in _sources().items():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATION_RECORDS
            ):
                writers.setdefault(node.func.attr, []).append(_where(path, node))
    assert sorted(writers) == sorted(MUTATION_RECORDS), (
        f"a mutation record nobody writes: {sorted(set(MUTATION_RECORDS) - set(writers))}"
    )
    outside = sorted(
        where
        for sites in writers.values()
        for where in sites
        if not where.startswith(f"{MUTATION_PATH}:")
    )
    assert not outside, (
        f"only {MUTATION_PATH} writes a mutation's audit record, so that every "
        f"transport's record carries the same fields; these write one: {outside}"
    )


def test_create_refuses_a_prompt_over_the_limit(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    # A daemon serving this root would create the state this test checks is
    # absent, so none runs here.
    runs_env = unserved_runs_env
    marker = "SYNTHETIC-LONG-PROMPT-MARKER"
    prompt = marker + "x" * (MAX_PROMPT_BYTES + 1 - len(marker))
    assert len(prompt.encode("utf-8")) == MAX_PROMPT_BYTES + 1

    result = runs_env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )

    assert result.returncode == 1, _cli_output(result)
    assert json.loads(result.stdout).get("error") == "prompt_too_long"

    assert not (runs_env.state_dir / "runs.sqlite3").exists()
    assert not list(runs_env.local_root.rglob("*.sqlite3*"))
    assert not (runs_env.state_dir / "runs").exists()
    assert not list(runs_env.local_root.rglob("worktree"))

    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert marker not in raw_audit
    [record] = records
    assert record.get("action") == "create"
    assert record.get("outcome") == "denied"
    assert record.get("reason") == "prompt_too_long"
    assert record.get("repo") == "scratch"
    raw_prompt = prompt.encode("utf-8")
    assert record.get("prompt") == {
        "length": len(raw_prompt),
        "sha256": hashlib.sha256(raw_prompt).hexdigest(),
    }


def test_create_accepts_a_prompt_at_the_limit(
    unserved_runs_env: LocalRunsEnv,
) -> None:
    """The bound is the limit itself, not one byte under it. With no daemon the
    run is refused for want of an owner, which is the next step after the
    prompt is accepted."""
    runs_env = unserved_runs_env
    prompt = "SYNTHETIC-LIMIT-PROMPT-MARKER".ljust(MAX_PROMPT_BYTES, "x")
    assert len(prompt.encode("utf-8")) == MAX_PROMPT_BYTES

    result = runs_env.run_cli(
        "run",
        "create",
        "--repo",
        "scratch",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--config",
        str(runs_env.config_path),
        "--local-root",
        str(runs_env.local_root),
        "--json",
    )

    assert result.returncode == 1, _cli_output(result)
    assert json.loads(result.stdout).get("error") == "daemon_unavailable"


def test_every_turn_path_refuses_a_prompt_over_the_limit(
    runs_env: LocalRunsEnv,
) -> None:
    """`message`, `resume` and `steer` share the bound `create` has, because
    they share the operation layer that holds it. Each refusal is recorded and
    queues nothing."""
    run = _completed_run(runs_env, "SYNTHETIC-TURN-LIMIT-FIRST-PROMPT")
    run_id = str(run["run_id"])
    turns_before = _turn_rows(runs_env, run_id)
    records_before = len(_read_audit_records(runs_env.audit_log)[1])
    marker = "SYNTHETIC-TURN-LONG-PROMPT-MARKER"
    prompt = marker + "x" * (MAX_PROMPT_BYTES + 1 - len(marker))

    for action in ("message", "resume", "steer"):
        result = runs_env.run_cli(
            "run",
            action,
            run_id,
            "--prompt",
            prompt,
            "--local-root",
            str(runs_env.local_root),
            "--json",
        )
        assert result.returncode == 1, _cli_output(result)
        assert json.loads(result.stdout).get("error") == "prompt_too_long", action

    assert _turn_rows(runs_env, run_id) == turns_before
    raw_audit, records = _read_audit_records(runs_env.audit_log)
    assert marker not in raw_audit
    denied = records[records_before:]
    assert [record.get("action") for record in denied] == [
        "message",
        "resume",
        "steer",
    ]
    raw_prompt = prompt.encode("utf-8")
    for record in denied:
        assert record.get("outcome") == "denied"
        assert record.get("reason") == "prompt_too_long"
        assert record.get("run_id") == run_id
        assert record.get("prompt") == {
            "length": len(raw_prompt),
            "sha256": hashlib.sha256(raw_prompt).hexdigest(),
        }

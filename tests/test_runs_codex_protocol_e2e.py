"""Every frame between romper and a worker is a frame codex 0.163.0 defines.

`tests/fixtures/codex-app-server-0.163.0.json` is the pinned protocol's own
schema, reduced to the methods romper uses by
`scripts/codex_protocol_subset.py`. These tests drive two real runs through the
real CLI, record every frame in both directions, and check each one against
that file: the method is known for the direction it travelled, every required
key is there, no key is one the protocol does not define, and every enum value
is one the protocol allows.

Tier 1 needs no Codex binary for this. The binary is needed only to regenerate
the subset, which a pull request that adds a frame does in the same commit.
"""

import json
import sys
from pathlib import Path
from typing import Any

from conftest import RunDaemon
from test_runs_core_e2e import (
    FIXTURE_OBSERVER_SCRIPT,
    LocalRunsEnv,
    _cli_output,
    _cli_payload,
    _observer_lines,
    _romper_executable,
    _run_id_args,
    _seed_hold_scratch_repo,
    _start_background_run,
    _wait_for_hold_ready,
    _wait_for_run_state,
)

pytest_plugins = ["test_runs_core_e2e"]

SUBSET_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "codex-app-server-0.163.0.json"
)
SCALAR_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "object": dict,
    "array": list,
}
# What one run of the fixture says, in both directions.
NORMAL_METHODS = {
    "initialize",
    "initialized",
    "thread/start",
    "turn/start",
    "turn/started",
    "item/completed",
    "turn/completed",
}
# A stop adds the interrupt that ends the running turn.
STOPPED_METHODS = NORMAL_METHODS | {"turn/interrupt"}


def _subset() -> dict[str, Any]:
    return json.loads(SUBSET_PATH.read_text(encoding="utf-8"))


def _frame_launcher(observer: Path, frames: Path) -> list[str]:
    """Run the romper entry point under the fixture observer with its frame log
    on. Frames keep their own file, so every other test that compares the
    launch observer's lines one by one is untouched."""
    assert (
        FIXTURE_OBSERVER_SCRIPT.is_file() and not FIXTURE_OBSERVER_SCRIPT.is_symlink()
    )
    return [
        sys.executable,
        "-P",
        str(FIXTURE_OBSERVER_SCRIPT),
        "--observer",
        str(observer),
        "--frames",
        str(frames),
        "--romper-bin",
        str(_romper_executable()),
        "--",
    ]


class Checker:
    """Reads one frame against the pinned protocol's reduced schema."""

    def __init__(self, subset: dict[str, Any]) -> None:
        self.methods = subset["methods"]
        self.types = subset["types"]

    def problems(self, node: dict[str, Any], value: object, path: str) -> list[str]:
        if value is None and node.get("nullable"):
            return []
        kind = node["kind"]
        if kind == "unchecked":
            return []
        if kind == "ref":
            return self.problems(self.types[node["name"]], value, path)
        if kind == "enum":
            if value not in node["values"]:
                return [f"{path}: {value!r} is not one of {node['values']}"]
            return []
        if kind == "oneOf":
            for variant in node["variants"]:
                if not self.problems(variant, value, path):
                    return []
            return [f"{path}: {value!r} matches no variant the protocol defines"]
        if kind == "array":
            if not isinstance(value, list):
                return [f"{path}: expected an array, got {type(value).__name__}"]
            found: list[str] = []
            for index, item in enumerate(value):
                found += self.problems(node["items"], item, f"{path}[{index}]")
            return found
        if kind == "object":
            if not isinstance(value, dict):
                return [f"{path}: expected an object, got {type(value).__name__}"]
            found = [
                f"{path}.{name}: required key is missing"
                for name in node["required"]
                if name not in value
            ]
            found += [
                f"{path}.{name}: the protocol defines no such key"
                for name in value
                if name not in node["properties"]
            ]
            for name, child in node["properties"].items():
                if name in value:
                    found += self.problems(child, value[name], f"{path}.{name}")
            return found
        allowed: tuple[type, ...] = ()
        for name in node["types"]:
            kinds = SCALAR_TYPES[name]
            allowed += kinds if isinstance(kinds, tuple) else (kinds,)
        if isinstance(value, bool) and bool not in allowed:
            return [f"{path}: expected {node['types']}, got a boolean"]
        if not isinstance(value, allowed):
            return [f"{path}: expected {node['types']}, got {type(value).__name__}"]
        return []

    def frame_problems(
        self, direction: str, frame: dict[str, Any], sent: dict[object, str]
    ) -> tuple[list[str], str | None]:
        """What is wrong with one frame, and the method it belongs to."""
        method = frame.get("method")
        if "error" in frame:
            return ([f"{direction} frame carried an error: {frame['error']}"], None)
        if isinstance(method, str):
            known = self.methods.get(method)
            if known is None:
                return ([f"{direction} frame names unknown method {method}"], None)
            is_request = "id" in frame
            expected = {
                ("to_worker", True): "client_request",
                ("to_worker", False): "client_notification",
                ("from_worker", True): "server_request",
                ("from_worker", False): "server_notification",
            }[(direction, is_request)]
            if known["direction"] != expected:
                return (
                    [f"{method} travelled as {expected}, not {known['direction']}"],
                    method,
                )
            return (
                self.problems(known["params"], frame.get("params"), f"{method}.params"),
                method,
            )
        if "result" in frame:
            method = sent.get(frame.get("id"))
            if method is None:
                return ([f"{direction} reply has no request: {frame.get('id')}"], None)
            return (
                self.problems(
                    self.methods[method]["result"], frame["result"], f"{method}.result"
                ),
                method,
            )
        return ([f"{direction} frame is neither a method nor a reply"], None)


def _check_frames(lines: list[dict[str, Any]]) -> tuple[list[str], set[str]]:
    checker = Checker(_subset())
    sent: dict[object, str] = {}
    problems: list[str] = []
    methods: set[str] = set()
    for line in lines:
        frame = line["frame"]
        direction = str(line["direction"])
        if direction == "to_worker" and "id" in frame and "method" in frame:
            sent[frame["id"]] = str(frame["method"])
        found, method = checker.frame_problems(direction, frame, sent)
        problems += found
        if method is not None:
            methods.add(method)
    return problems, methods


def test_fixture_frames_match_codex_0163_protocol(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    """A whole run's frames, in both directions, are frames the pin defines."""
    runs_env = unserved_runs_env
    launches = tmp_path.resolve() / "protocol-launches.jsonl"
    frames = tmp_path.resolve() / "protocol-frames.jsonl"
    daemon: RunDaemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_frame_launcher(launches, frames),
    )
    assert daemon.notify == "READY=1", daemon.output()

    run_id = _start_background_run(runs_env, "SYNTHETIC-PROTOCOL-NORMAL")
    settled = _wait_for_run_state(runs_env, run_id, frozenset({"completed", "failed"}))
    assert settled["state"] == "completed", settled

    problems, methods = _check_frames(_observer_lines(frames))
    assert problems == []
    assert methods == NORMAL_METHODS


def test_stopped_turn_frames_match_codex_0163_protocol(
    unserved_runs_env: LocalRunsEnv,
    run_daemon,
    tmp_path: Path,
) -> None:
    """A stop interrupts the running turn with the pin's own interrupt, and
    the turn it ends reports a status the pin's TurnStatus defines."""
    runs_env = unserved_runs_env
    _seed_hold_scratch_repo(runs_env)
    launches = tmp_path.resolve() / "protocol-stop-launches.jsonl"
    frames = tmp_path.resolve() / "protocol-stop-frames.jsonl"
    daemon: RunDaemon = run_daemon(
        runs_env.local_root,
        runs_env.config_path,
        launcher=_frame_launcher(launches, frames),
    )
    assert daemon.notify == "READY=1", daemon.output()

    run_id = _start_background_run(runs_env, "SYNTHETIC-PROTOCOL-STOP")
    _wait_for_hold_ready(runs_env, run_id)
    result, payload = _cli_payload(runs_env, _run_id_args(runs_env, "stop", run_id))
    assert result.returncode == 0, _cli_output(result)
    assert payload.get("state") == "stopped", payload

    problems, methods = _check_frames(_observer_lines(frames))
    assert problems == []
    assert methods == STOPPED_METHODS

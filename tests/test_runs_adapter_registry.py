import ast
from pathlib import Path

from test_runs_transitions import _create, _store

from romper import catalog
from romper.runs import store
from romper.usage.model import AGENTS

RUNS = Path(store.__file__).parent


def test_every_adapter_row_is_total() -> None:
    from romper.runs.adapters import ADAPTERS, TRANSPORTS
    from romper.runs.adapters.base import (
        BoundData,
        Interrupt,
        Resume,
        Steer,
        TmpfsFile,
        Transport,
        Usage,
    )

    recipes = catalog.load(catalog.REPO_CATALOG)
    assert {"codex", "fixture"} <= ADAPTERS.keys()
    for key, spec in ADAPTERS.items():
        assert spec.key == key
        assert isinstance(spec.transport, Transport)
        assert spec.transport in TRANSPORTS
        adapter = TRANSPORTS[spec.transport]()
        assert callable(adapter.session)
        assert callable(adapter.readiness)
        assert spec.catalog_id is None or spec.catalog_id in recipes
        assert spec.ledger_agent is None or spec.ledger_agent in AGENTS
        assert isinstance(spec.steer, Steer)
        assert isinstance(spec.interrupt, Interrupt)
        assert isinstance(spec.resume, Resume)
        assert isinstance(spec.usage, Usage)
        assert isinstance(spec.gui, bool)
        if spec.credential is not None:
            assert isinstance(spec.credential, (BoundData, TmpfsFile))
            assert spec.credential.path.is_absolute()


def test_driver_names_no_adapter_module() -> None:
    for name in ("driver.py", "daemon.py"):
        tree = ast.parse((RUNS / name).read_text())
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level == 1:
                    module = "romper.runs" + ("." + module if module else "")
                imports.append(module)
                if module in ("romper.runs", "romper.runs.adapters"):
                    imports.extend(f"{module}.{alias.name}" for alias in node.names)
        forbidden = [
            mod
            for mod in imports
            if mod == "romper.runs.codex"
            or (
                mod.startswith("romper.runs.adapters.")
                and (RUNS / "adapters" / (mod.split(".")[3] + ".py")).is_file()
                and mod != "romper.runs.adapters.base"
            )
        ]
        assert not forbidden, (name, forbidden)


def test_capabilities_reach_the_transition_view(tmp_path, monkeypatch) -> None:
    layout, runs = _store(tmp_path)
    run_id = "01J00000000000000000000000"
    _create(runs, layout, run_id)
    original = store.transitions.apply
    views = []

    def apply(view, event):
        views.append(view)
        return original(view, event)

    monkeypatch.setattr(store.transitions, "apply", apply)
    assert runs.claim_run(run_id) is not None
    assert len(views) == 1
    assert views[0].capabilities.key == "fixture"
    from romper.runs.adapters import ADAPTERS

    assert views[0].capabilities is ADAPTERS["fixture"]

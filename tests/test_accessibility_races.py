import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, local

import pytest

from romper.mcp.accessibility import Accessibility


def test_concurrent_trees_preserve_each_displays_control_ids():
    snapshots = Barrier(2)
    reference_reads = Barrier(2)
    first_finished = Event()
    context = local()
    actions = []

    class InterleavedReferences(dict):
        def items(self):
            entries = list(super().items())
            reference_reads.wait(timeout=5)
            if context.display == ":79":
                assert first_finished.wait(timeout=5)
            return entries

    def run(argv, env):
        if "getactivewindow" in argv:
            return b"123"
        if "snapshot" in argv:
            if getattr(context, "tree_request", False):
                snapshots.wait(timeout=5)
            return json.dumps(
                {"data": {"tree": [{"ref": "e1", "name": "Save", "role": "button"}]}}
            ).encode()
        actions.append((env["DISPLAY"], argv))
        return b'{"ok":true}'

    backend = Accessibility(
        run, lambda display: {"DISPLAY": display, "ROMPER_DISPLAY_GENERATION": display}
    )
    backend.references = InterleavedReferences()

    def inspect(display):
        context.display = display
        context.tree_request = True
        try:
            return backend.tree(display)
        finally:
            if display == ":78":
                first_finished.set()

    with ThreadPoolExecutor(max_workers=2) as workers:
        trees = list(workers.map(inspect, [":78", ":79"]))

    for tree in trees:
        backend.action(tree["display"], tree["controls"][0]["control_id"], "click")

    assert actions == [
        (":78", ["agent-desktop", "click", "e1"]),
        (":79", ["agent-desktop", "click", "e1"]),
    ]


@pytest.mark.parametrize(
    "recreate_during", ["window_before", "snapshot", "window_after", None]
)
def test_action_rejects_display_recreated_during_inspection(recreate_during):
    generation = 1
    inspecting_action = False
    snapshot_returned = False
    actions = []

    def run(argv, env):
        nonlocal generation, snapshot_returned
        if "getactivewindow" in argv:
            stage = "window_after" if snapshot_returned else "window_before"
            if inspecting_action and recreate_during == stage:
                generation += 1
            return b"123"
        if "snapshot" in argv:
            if inspecting_action:
                snapshot_returned = True
                if recreate_during == "snapshot":
                    generation += 1
            return json.dumps(
                {"data": {"tree": [{"ref": "e1", "name": "Save", "role": "button"}]}}
            ).encode()
        actions.append((env["DISPLAY"], argv))
        return b'{"ok":true}'

    backend = Accessibility(
        run,
        lambda display: {"DISPLAY": display, "ROMPER_DISPLAY_GENERATION": generation},
    )
    tree = backend.tree(":78")
    control_id = tree["controls"][0]["control_id"]
    inspecting_action = True

    if recreate_during is None:
        assert backend.action(":78", control_id, "click") == {"ok": True}
        assert actions == [(":78", ["agent-desktop", "click", "e1"])]
    else:
        with pytest.raises(ValueError):
            backend.action(":78", control_id, "click")
        assert actions == []

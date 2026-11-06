import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, local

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

    def run(argv, display):
        if "getactivewindow" in argv:
            return b"123"
        if "snapshot" in argv:
            if getattr(context, "tree_request", False):
                snapshots.wait(timeout=5)
            return json.dumps(
                {"data": {"tree": [{"ref": "e1", "name": "Save", "role": "button"}]}}
            ).encode()
        actions.append((display, argv))
        return b'{"ok":true}'

    backend = Accessibility(run)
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

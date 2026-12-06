import hashlib
import json
import secrets


def _stable(value):
    if isinstance(value, dict):
        return {
            key: _stable(item)
            for key, item in value.items()
            if key not in {"ref", "ref_id", "snapshot_id"}
        }
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def _nodes(value, path=()):
    if isinstance(value, dict):
        if value.get("ref") or value.get("ref_id"):
            yield path, value
        for key, item in value.items():
            yield from _nodes(item, (*path, key))
    elif isinstance(value, list):
        for key, item in enumerate(value):
            yield from _nodes(item, (*path, key))


class Accessibility:
    def __init__(self, run, session):
        self.run = run
        self.session = session
        self.references = {}

    def _snapshot(self, env):
        before = self.run(["xdotool", "getactivewindow"], env).decode().strip()
        result = json.loads(
            self.run(["agent-desktop", "snapshot", "--include-bounds"], env)
        )
        if result.get("ok") is False or not isinstance(result.get("data"), dict):
            raise ValueError("accessibility snapshot failed")
        data = result["data"]
        if data.get("complete") is False or "tree" not in data:
            raise ValueError("accessibility tree is incomplete")
        after = self.run(["xdotool", "getactivewindow"], env).decode().strip()
        if before != after:
            raise ValueError("active window changed during accessibility inspection")
        stable = {key: _stable(data.get(key)) for key in ("tree", "window", "app")}
        fingerprint = hashlib.sha256(
            json.dumps(stable, sort_keys=True).encode()
        ).hexdigest()
        return after, fingerprint, data

    def tree(self, display=":77"):
        env = self.session(display)
        generation = env["ROMPER_DISPLAY_GENERATION"]
        window, fingerprint, data = self._snapshot(env)
        if self.session(display)["ROMPER_DISPLAY_GENERATION"] != generation:
            raise ValueError("accessibility display changed during inspection")
        references = {}
        controls = []
        snapshot = data.get("snapshot_id")
        for path, node in _nodes(data["tree"]):
            if len(controls) >= 1000:
                raise ValueError("accessibility tree has too many controls")
            ident = secrets.token_hex(16)
            ref = node.get("ref_id") or node["ref"]
            if snapshot and not ref.startswith("@s"):
                ref = f"@{snapshot}:{ref.lstrip('@')}"
            references[ident] = (
                display,
                window,
                fingerprint,
                path,
                generation,
            )
            controls.append({**node, "control_id": ident, "ref": ref})
        self.references[display] = references
        return {
            "display": display,
            "window": window,
            "controls": controls,
            "tree": data["tree"],
        }

    def action(self, display, control_id, action, value=None):
        record = self.references.get(display, {}).get(control_id)
        if record is None or record[0] != display:
            raise ValueError("unknown or stale accessibility control")
        env = self.session(display)
        if env["ROMPER_DISPLAY_GENERATION"] != record[4]:
            raise ValueError("accessibility display was recreated")
        window, fingerprint, data = self._snapshot(env)
        if self.session(display)["ROMPER_DISPLAY_GENERATION"] != record[4]:
            raise ValueError("accessibility display was recreated")
        if (window, fingerprint) != record[1:3]:
            raise ValueError("accessibility control is stale")
        node = data["tree"]
        for key in record[3]:
            node = node[key]
        ref = node.get("ref_id") or node.get("ref")
        if not isinstance(ref, str) or not ref:
            raise ValueError("accessibility control is stale")
        if data.get("snapshot_id") and not ref.startswith("@s"):
            ref = f"@{data['snapshot_id']}:{ref.lstrip('@')}"
        argv = ["agent-desktop", action, ref]
        if value is not None:
            argv.extend(["--", value])
        result = json.loads(self.run(argv, env))
        if result.get("ok") is False:
            raise ValueError("accessibility action refused")
        return result

"""Reduce the pinned Codex app-server JSON schema to the methods romper uses.

    scripts/codex_protocol_subset.py --binary PATH --out FILE

`codex app-server generate-json-schema --out DIR` writes the whole protocol,
which is far larger than romper's share of it and changes with every release.
This keeps one file: for each method romper sends or receives, the keys of its
params and of its result, which of them are required, and the values of every
enum romper has to get right. Tier 1 then checks real fixture frames against
it without a Codex binary in sight.

Run it against the binary `catalog/codex.toml` pins, with the digest checked
first, and commit the output. A pull request that adds a frame adds it here in
the same commit (plan decision Q18).
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# The protocol document that defines the thread and turn methods.
V2_SCHEMA = "codex_app_server_protocol.v2.schemas.json"
# The one that still defines initialize, where the v2 document has no reply.
V1_SCHEMA = "codex_app_server_protocol.schemas.json"
SCHEMA_TIMEOUT_SECONDS = 120.0

# What romper sends to a worker.
CLIENT_REQUESTS = (
    "initialize",
    "account/login/start",
    "account/read",
    "thread/start",
    "thread/resume",
    "turn/start",
    "turn/steer",
    "turn/interrupt",
)
CLIENT_NOTIFICATIONS = ("initialized",)
# What a worker sends to romper and romper reads.
SERVER_NOTIFICATIONS = (
    "turn/started",
    "turn/completed",
    "item/started",
    "item/completed",
    "thread/tokenUsage/updated",
)
# What a worker asks romper for. Every one of these is denied (Decision 16),
# so romper needs the shape of the refusal each one accepts.
SERVER_REQUESTS = (
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "execCommandApproval",
    "applyPatchApproval",
    "item/permissions/requestApproval",
    "mcpServer/elicitation/request",
    "item/tool/requestUserInput",
    "item/tool/call",
    "account/chatgptAuthTokens/refresh",
    "attestation/generate",
)

# The named types this subset spells out. Anything else a kept method refers
# to is recorded as unchecked, so the file stays about romper's own frames.
EXPANDED_TYPES = frozenset(
    {
        "AskForApproval",
        "ApprovalsReviewer",
        "ClientInfo",
        "CommandExecutionApprovalDecision",
        "CommandExecutionStatus",
        "FileChangeApprovalDecision",
        "FileUpdateChange",
        "McpServerElicitationAction",
        "PatchApplyStatus",
        "PatchChangeKind",
        "ReviewDecision",
        "SandboxMode",
        "SandboxPolicy",
        "SessionSource",
        "Thread",
        "ThreadItem",
        "ThreadStatus",
        "ThreadTokenUsage",
        "TokenUsageBreakdown",
        "Turn",
        "TurnItemsView",
        "TurnStatus",
        "UserInput",
    }
)

Node = dict[str, Any]


def _title(method: str) -> str:
    """The schema title a client request's params and result carry."""
    parts = method.split("/")
    return "".join(part[:1].upper() + part[1:] for part in parts)


def generate_schema(binary: Path, work: Path) -> Path:
    """Run the pinned binary's own schema dump into a private directory."""
    out = work / "schema"
    home = work / "home"
    out.mkdir()
    home.mkdir(mode=0o700)
    subprocess.run(
        [str(binary), "app-server", "generate-json-schema", "--out", str(out)],
        check=True,
        capture_output=True,
        timeout=SCHEMA_TIMEOUT_SECONDS,
        env={
            "CODEX_HOME": str(home),
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
        },
    )
    return out


class Reducer:
    """Turns one schema document into the nodes this subset records."""

    def __init__(self, definitions: dict[str, Any]) -> None:
        self.definitions = definitions
        self.types: dict[str, Node] = {}

    def inline(self, schema: Any) -> Node:
        """The shape of one method's params or result, spelled out even when
        the schema names it, because a method's own shape is the subject."""
        if isinstance(schema, dict) and "$ref" in schema:
            name = str(schema["$ref"]).rsplit("/", 1)[-1]
            return self.node(self.definitions[name])
        return self.node(schema)

    def node(self, schema: Any) -> Node:
        if not isinstance(schema, dict):
            return {"kind": "unchecked"}
        if "$ref" in schema:
            return self.reference(str(schema["$ref"]).rsplit("/", 1)[-1])
        if "allOf" in schema and len(schema["allOf"]) == 1:
            return self.node(schema["allOf"][0])
        if "enum" in schema:
            return {"kind": "enum", "values": sorted(str(v) for v in schema["enum"])}
        for key in ("oneOf", "anyOf"):
            if key in schema:
                return self.union(schema[key])
        kinds = schema.get("type")
        kinds = [kinds] if isinstance(kinds, str) else list(kinds or ())
        nullable = "null" in kinds
        plain = [kind for kind in kinds if kind != "null"]
        if "properties" in schema or plain == ["object"]:
            return self.object(schema, nullable=nullable)
        if plain == ["array"]:
            return {
                "kind": "array",
                "items": self.node(schema.get("items")),
                "nullable": nullable,
            }
        if not plain:
            return {"kind": "unchecked"}
        return {"kind": "scalar", "types": plain, "nullable": nullable}

    def union(self, variants: list[Any]) -> Node:
        reduced = [
            self.node(variant) for variant in variants if variant != {"type": "null"}
        ]
        nullable = len(reduced) != len(variants)
        if len(reduced) == 1:
            only = dict(reduced[0])
            only["nullable"] = nullable or bool(only.get("nullable"))
            return only
        return {"kind": "oneOf", "variants": reduced, "nullable": nullable}

    def object(self, schema: dict[str, Any], *, nullable: bool = False) -> Node:
        properties = schema.get("properties") or {}
        return {
            "kind": "object",
            "required": sorted(str(name) for name in schema.get("required") or ()),
            "properties": {
                str(name): self.node(value) for name, value in properties.items()
            },
            "nullable": nullable,
        }

    def reference(self, name: str) -> Node:
        if name not in EXPANDED_TYPES:
            return {"kind": "unchecked", "name": name}
        if name not in self.types:
            # Claim the name before walking it, so a type that refers to
            # itself does not walk forever.
            self.types[name] = {"kind": "unchecked", "name": name}
            self.types[name] = self.node(self.definitions[name])
        return {"kind": "ref", "name": name}


def _variant_params(document: dict[str, Any], method: str) -> Any:
    """The params schema one oneOf document gives this method."""
    for variant in document.get("oneOf", ()):
        properties = variant.get("properties") or {}
        values = (properties.get("method") or {}).get("enum") or []
        if method in [str(value) for value in values]:
            return properties.get("params")
    raise KeyError(f"{method} is not in this schema document")


def build(out: Path) -> dict[str, Any]:
    v2 = json.loads((out / V2_SCHEMA).read_text(encoding="utf-8"))["definitions"]
    v1 = json.loads((out / V1_SCHEMA).read_text(encoding="utf-8"))["definitions"]
    reducer = Reducer(v2)
    methods: dict[str, Node] = {}

    for method in CLIENT_REQUESTS:
        title = _title(method)
        params = v2.get(f"{title}Params") or v1.get(f"{title}Params")
        result = v2.get(f"{title}Response") or v1.get(f"{title}Response")
        if params is None or result is None:
            raise KeyError(f"{method} has no params or response in the schema")
        methods[method] = {
            "direction": "client_request",
            "params": reducer.inline(params),
            "result": reducer.inline(result),
        }
    client_notifications = json.loads(
        (out / "ClientNotification.json").read_text(encoding="utf-8")
    )
    for method in CLIENT_NOTIFICATIONS:
        params = _variant_params(client_notifications, method)
        methods[method] = {
            "direction": "client_notification",
            "params": reducer.inline(params),
        }
    for method in SERVER_NOTIFICATIONS:
        params = _variant_params({"oneOf": v2["ServerNotification"]["oneOf"]}, method)
        methods[method] = {
            "direction": "server_notification",
            "params": reducer.inline(params),
        }

    server_requests = json.loads(
        (out / "ServerRequest.json").read_text(encoding="utf-8")
    )
    request_reducer = Reducer(server_requests["definitions"])
    for method in SERVER_REQUESTS:
        params = _variant_params(server_requests, method)
        name = str((params or {}).get("$ref", "")).rsplit("/", 1)[-1]
        if not name.endswith("Params"):
            raise KeyError(f"{method} has no params type in ServerRequest.json")
        reply_file = out / f"{name[: -len('Params')]}Response.json"
        reply = json.loads(reply_file.read_text(encoding="utf-8"))
        reply_reducer = Reducer(reply.get("definitions") or {})
        methods[method] = {
            "direction": "server_request",
            "params": request_reducer.inline(server_requests["definitions"][name]),
            "result": reply_reducer.inline(reply),
        }
        for type_name, node in reply_reducer.types.items():
            reducer.types.setdefault(type_name, node)
    for type_name, node in request_reducer.types.items():
        reducer.types.setdefault(type_name, node)

    return {
        "source": "codex app-server generate-json-schema",
        "generator": "scripts/codex_protocol_subset.py",
        "methods": methods,
        "types": reducer.types,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="codex-schema-") as raw:
        subset = build(generate_schema(args.binary.resolve(), Path(raw)))
    text = json.dumps(subset, indent=2, sort_keys=True) + "\n"
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

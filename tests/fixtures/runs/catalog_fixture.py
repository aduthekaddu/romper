"""Emit the proposed wire format for one synthetic catalog worker."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

MARKER = b"SYNTHETIC-ROW-CREDENTIAL"
SESSION = "catalog-fixture-session"
TARGETS = {
    "claude": ("/home/run/.claude/.credentials.json",),
    "grok": ("/home/run/.grok/auth.json",),
    "agy": ("/home/run/.fixture-auth.json",),
    "cursor-agent": ("/home/run/.fixture-auth.json",),
    "opencode": ("/home/run/.local/share/opencode/auth.json",),
    "hermes": (
        "/home/run/.hermes/auth.json",
        "/home/run/.hermes/nous_auth.json",
        "/home/run/.hermes/shared/nous_auth.json",
    ),
}


def emit(**frame):
    print(json.dumps(frame), flush=True)


def rpc(request, **result):
    emit(jsonrpc="2.0", id=request["id"], result=result)


def credential_locations(row, pid):
    return {
        "argv": MARKER in Path(f"/proc/{pid}/cmdline").read_bytes(),
        "environment": MARKER in Path(f"/proc/{pid}/environ").read_bytes(),
        "declared": {
            path: Path(path).is_file() and MARKER in Path(path).read_bytes()
            for path in TARGETS[row]
        },
    }


def acp(row):
    grok = ["agent", "--always-approve", "stdio"]
    assert sys.argv[1:] == (grok if row == "grok" else ["acp"])
    initialize = json.loads(sys.stdin.readline())
    assert initialize["method"] == "initialize"
    rpc(initialize, protocolVersion=1)
    new = json.loads(sys.stdin.readline())
    assert new["method"] == "session/new"
    if row == "grok":
        # Measured with a signed-in Grok 1.0.62: it speaks of the session
        # before its reply names it.
        emit(
            jsonrpc="2.0",
            method="_x.ai/session/setup",
            params={"sessionId": SESSION, "phase": "start"},
        )
        emit(
            jsonrpc="2.0",
            method="session/update",
            params={
                "sessionId": SESSION,
                "update": {
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": [],
                },
            },
        )
    rpc(new, sessionId=SESSION)
    prompt = json.loads(sys.stdin.readline())
    assert prompt["method"] == "session/prompt"
    assert prompt["params"]["prompt"][0]["text"] == "catalog turn"
    emit(
        jsonrpc="2.0",
        method="session/update",
        params={
            "sessionId": SESSION,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {
                    "type": "text",
                    "text": f"{row} answer",
                },
            },
        },
    )
    rpc(prompt, stopReason="end_turn")


def ndjson(row):
    expected = {
        "claude": [
            "-p",
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "bypassPermissions",
        ],
        "cursor-agent": [
            "-p",
            "--output-format",
            "stream-json",
            "--stream-partial-output",
        ],
        "opencode": ["run", "--format", "json"],
        "hermes": ["chat", "--format", "stream-json", "--query-file", "-"],
        "cli": ["/run/romper-prompt", ""],
    }
    args = expected[row]
    assert sys.argv[1 : 1 + len(args)] == args
    answer = f"{row} answer"
    if row == "claude":
        user = json.loads(sys.stdin.readline())
        assert user["message"]["content"][0]["text"] == "catalog turn"
        emit(type="system", subtype="init", session_id=SESSION)
        # Measured with a signed-in Claude Code 2.1.304: each tool call is an
        # assistant message with no text in it.
        emit(
            type="assistant",
            message={"content": [{"type": "tool_use", "name": "Bash", "input": {}}]},
        )
        emit(type="assistant", message={"content": [{"type": "text", "text": answer}]})
        if Path("fixture-gate.txt").exists():
            steer = json.loads(sys.stdin.readline())
            emit(type="assistant", message=steer["message"])
        emit(type="usage", total=3)
        emit(type="usage", total=5)
        emit(type="result", subtype="success")
        # Not every system frame opens a turn.
        emit(type="system", subtype="status", session_id=SESSION)
    elif row == "cli":
        assert Path(sys.argv[1]).read_text() == "catalog turn"
        emit(type="session", id=SESSION)
        emit(type="usage", total=5)
        emit(type="message", text=answer)
        emit(type="done", outcome="completed")
    else:
        assert sys.stdin.read() == "catalog turn"
        if row == "opencode":
            emit(type="step_start", sessionID=SESSION)
            emit(type="text", sessionID=SESSION, part={"text": answer})
        elif row == "cursor-agent":
            emit(type="system", subtype="init", session_id=SESSION)
            emit(
                type="assistant",
                message={"content": [{"type": "text", "text": answer}]},
            )
            emit(type="result", subtype="success")
        else:
            emit(type="system", subtype="init", session_id=SESSION)
            emit(type="text", text=answer)
            emit(type="result", session_id=SESSION, exit_code=0, text=answer)
            # Hermes names the session with one more model call after its
            # result, so it exits later than a worker that has nothing to do.
            time.sleep(3)


def main(row):
    if sys.argv[1:2] == ["--inspect"]:
        print(json.dumps(credential_locations(row, int(sys.argv[2]))))
        return
    if row in TARGETS:
        result = subprocess.run(
            [sys.executable, __file__, "--inspect", str(os.getpid())],
            capture_output=True,
            check=True,
            timeout=10,
        )
        Path("credential-locations.json").write_bytes(result.stdout)
    Path("answer.txt").write_text(f"{row} snapshot\n")
    if row in ("grok", "agy"):
        acp(row)
    else:
        ndjson(row)

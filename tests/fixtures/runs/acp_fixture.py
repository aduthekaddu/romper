#!/usr/bin/python3
"""An ACP peer that never calls a provider."""

import json
import sys
import time
from pathlib import Path

SESSION = "acp-fixture-session"
STATE = Path.home() / ".fixture-acp-session"


def receive():
    return json.loads(sys.stdin.readline())


def send(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)


def reply(request, **result):
    send(id=request["id"], result=result)


def update(**value):
    send(method="session/update", params={"sessionId": SESSION, "update": value})


def record(**fields):
    with Path("acp-turns.jsonl").open("a") as stream:
        stream.write(json.dumps(fields) + "\n")


def main():
    initialize = receive()
    assert initialize["method"] == "initialize"
    fast_resume = Path("acp-resume-capability").exists()
    reply(
        initialize,
        protocolVersion=1,
        agentCapabilities={
            "loadSession": True,
            "sessionCapabilities": {
                "resume": {} if fast_resume else None,
            },
        },
    )
    opening = receive()
    method = opening["method"]
    assert opening["params"]["cwd"] == "/work"
    if method == "session/new":
        reply(opening, sessionId=SESSION)
    else:
        assert method == ("session/resume" if fast_resume else "session/load")
        assert opening["params"]["sessionId"] == SESSION
        if not STATE.is_file() or Path("acp-forget-session").exists():
            send(
                id=opening["id"], error={"code": -32602, "message": "Session not found"}
            )
            return
        if method == "session/load":
            update(
                sessionUpdate="agent_message_chunk",
                content={"type": "text", "text": "replay"},
            )
        reply(opening)

    request = receive()
    assert request["method"] == "session/prompt"
    assert request["params"]["sessionId"] == SESSION
    [content] = request["params"]["prompt"]
    assert content["type"] == "text"
    prompt = content["text"]
    STATE.touch()
    record(opened_by=method)
    Path("answer.txt").write_text("ACP snapshot\n")
    update(
        sessionUpdate="agent_message_chunk", content={"type": "text", "text": "answer"}
    )
    update(
        sessionUpdate="tool_call",
        toolCallId="fixture-tool",
        title="Fixture",
        status="in_progress",
    )
    update(
        sessionUpdate="tool_call_update",
        toolCallId="fixture-tool",
        status="completed",
        content=[
            {"type": "content", "content": {"type": "text", "text": "fixture output"}},
            {"type": "diff", "path": "/work/answer.txt", "newText": "ACP snapshot\n"},
        ],
    )

    if prompt in ("hold", "cancel-permission", "ignore-cancel"):
        cancel = receive()
        assert cancel == {
            "jsonrpc": "2.0",
            "method": "session/cancel",
            "params": {"sessionId": SESSION},
        }
        Path("cancel-received.txt").touch()
        if prompt == "ignore-cancel":
            time.sleep(60)
        if prompt == "cancel-permission":
            permission()
        time.sleep(0.3)
        Path("cancel-acknowledged.txt").touch()
        reply(request, stopReason="cancelled")
    elif prompt == "permission":
        permission()
        reply(request, stopReason="end_turn")
    elif prompt == "unknown-request":
        send(
            id="fixture-request",
            method="fixture/unknown",
            params={"text": "private request"},
        )
        refusal = receive()
        assert refusal["error"]["code"] == -32601
        reply(request, stopReason="end_turn")
    else:
        reply(request, stopReason="end_turn")

    for _ in sys.stdin:
        pass


def permission():
    send(
        id="fixture-request",
        method="session/request_permission",
        params={
            "sessionId": SESSION,
            "toolCall": {"toolCallId": "fixture-tool", "title": "private request"},
            "options": [
                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
            ],
        },
    )
    record(permission_reply=receive())


if __name__ == "__main__":
    main()

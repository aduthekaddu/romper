"""ACP v1 sessions over the sandboxed worker's stdin and stdout."""

from __future__ import annotations

import json
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING

from romper.runs import THREAD_MISSING, RunError, valid_thread_id
from romper.runs.adapters.approval import recorded_method, request_digest
from romper.runs.adapters.base import (
    AdapterSpec,
    Interrupt,
    LaunchContext,
    ProbeContext,
    ProbeResult,
    Resume,
    WorkerAbandoned,
)
from romper.runs.adapters.command import start_command
from romper.runs.adapters.stdio import (
    WORKER_PROTOCOL_ERROR,
    FrameReader,
    FrameWriter,
    WorkerExited,
    _reap_process_group,
)
from romper.runs.layout import WORKTREE_MOUNT
from romper.runs.transitions import Control, TurnOutcome

if TYPE_CHECKING:
    from romper.runs import usage

HANDSHAKE_SECONDS = 30.0
CANCEL_GRACE_SECONDS = 10.0
MAX_SERVER_REQUESTS = 21
PERMISSION = "session/request_permission"
# Every way the protocol says a prompt can end.
STOP_REASONS = ("cancelled", "end_turn", "max_tokens", "max_turn_requests", "refusal")
CANCELLED = {"outcome": {"outcome": "cancelled"}}
REFUSAL = {"code": -32601, "message": "romper grants no approval"}
FINISHED_TOOL = ("completed", "failed")
REJECT_OPTION = ("reject_once", "reject_always")
# The updates that show an agent at work on its prompt. The others tell of the
# session itself, such as the commands it offers, and may come at any time.
TURN_UPDATES = (
    "user_message_chunk",
    "agent_message_chunk",
    "agent_thought_chunk",
    "tool_call",
    "tool_call_update",
    "plan",
)


def _parse_frame(line: bytes) -> dict[str, object]:
    try:
        frame = json.loads(line)
    except (ValueError, RecursionError):
        raise RunError(
            WORKER_PROTOCOL_ERROR, "worker emitted malformed JSON-RPC"
        ) from None
    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
        raise RunError(
            WORKER_PROTOCOL_ERROR, "worker emitted an invalid JSON-RPC frame"
        )
    return frame


def _permission_denial(params: object, cancelled: bool) -> dict[str, object] | None:
    if cancelled:
        return CANCELLED
    options = params.get("options") if isinstance(params, dict) else None
    if not isinstance(options, list):
        return None
    ids = Counter(
        option["optionId"]
        for option in options
        if isinstance(option, dict) and isinstance(option.get("optionId"), str)
    )
    # A repeated ID could also identify an allow option. Never select it.
    for option in options:
        if isinstance(option, dict) and option.get("kind") in REJECT_OPTION:
            option_id = option.get("optionId")
            if isinstance(option_id, str) and option_id and ids[option_id] == 1:
                return {"outcome": {"outcome": "selected", "optionId": option_id}}
    return None


def _checkout_path(path: object) -> str | None:
    if not isinstance(path, str) or "\0" in path:
        return None
    if path.startswith("/"):
        prefix = f"{WORKTREE_MOUNT}/"
        if not path.startswith(prefix):
            return None
        path = path.removeprefix(prefix)
    if not path or any(
        part in ("", ".", "..") or part.lower() == ".git" for part in path.split("/")
    ):
        return None
    return path


def _update_events(
    update: dict[str, object], emit: Callable[[str, dict[str, object]], None]
) -> None:
    kind = update.get("sessionUpdate")
    content = update.get("content")
    if kind == "agent_message_chunk":
        if (
            isinstance(content, dict)
            and content.get("type") == "text"
            and isinstance(content.get("text"), str)
        ):
            emit("message.assistant", {"text": content["text"]})
        return
    if kind not in ("tool_call", "tool_call_update"):
        return
    item_id = update.get("toolCallId")
    if not isinstance(item_id, str) or not 0 < len(item_id) <= 128:
        raise RunError(WORKER_PROTOCOL_ERROR, "ACP reported an invalid tool call id")
    status = update.get("status")
    if kind == "tool_call":
        title = update.get("title")
        emit(
            "tool.started",
            {"item_id": item_id, "title": title if isinstance(title, str) else ""},
        )
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            block = part.get("content")
            if (
                part.get("type") == "content"
                and isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                emit("command.output", {"item_id": item_id, "text": block["text"]})
            if part.get("type") == "diff" and status == "completed":
                path = _checkout_path(part.get("path"))
                if path is not None:
                    old, new = part.get("oldText"), part.get("newText")
                    change = (
                        "deleted"
                        if new is None
                        else ("added" if old is None else "modified")
                    )
                    emit("file.changed", {"path": path, "status": change})
    if status in FINISHED_TOOL:
        emit("tool.finished", {"item_id": item_id, "status": status})


class AcpAdapter:
    # ACP opens with `initialize`, but what a report wants to know, whether the
    # credential works, comes back only once a turn has started and reached the
    # provider. So this transport has no handshake a report may run, and a
    # report says so by listing no `handshake` among the checks that passed.
    has_handshake = False

    def readiness(self, spec: AdapterSpec, probe: ProbeContext) -> ProbeResult:
        return ProbeResult.SKIPPED

    def check_available(self, spec: AdapterSpec) -> None:
        return

    def session(self, spec: AdapterSpec, ctx: LaunchContext) -> AcpSession:
        assert ctx.settings is not None
        arguments = ctx.settings.arguments or spec.acp_arguments
        proc = start_command(spec, ctx, arguments)
        try:
            return AcpSession(
                proc, ctx.thread_id if spec.resume is Resume.SESSION else None
            )
        except BaseException:
            _reap_process_group(proc)
            raise


class AcpSession:
    def __init__(self, proc: subprocess.Popen[bytes], thread_id: str | None) -> None:
        assert proc.stdin is not None and proc.stdout is not None
        self.proc = proc
        self.thread_id = thread_id
        self.reader = FrameReader(proc.stdout.fileno(), _parse_frame)
        self.writer = FrameWriter(proc.stdin)

    def close(self) -> None:
        self.reader.close()
        _reap_process_group(self.proc)

    def verify_exited(self) -> None:
        # The driver drains the owned scope before it takes a snapshot.
        return

    def worker_counts(self) -> dict[str, int]:
        return {"frames": self.reader.frames_read, "bytes": self.reader.bytes_read}

    def _send(
        self, *, on_written: Callable[[], None] | None = None, **frame: object
    ) -> None:
        self.writer.send(
            (json.dumps({"jsonrpc": "2.0", **frame}) + "\n").encode(), on_written
        )

    def run_turn(
        self,
        *,
        prompt: str,
        on_event: Callable[[str, dict[str, object]], None],
        on_started: Callable[[], None],
        on_request: Callable[[dict[str, object]], None],
        on_usage: Callable[[usage.Advance | usage.Fault], None],
        read_control: Callable[[], tuple[Control, int | None]],
        check_egress: Callable[[], None] | None,
        should_abandon: Callable[[], bool] | None,
        claim_steer: Callable[[int], str | None] | None,
        on_steer: Callable[[int, str | None], None],
        interrupt: Interrupt,
        idle_timeout: float | None,
        turn_timeout: float,
        on_thread_id: Callable[[str], None] | None = None,
    ) -> TurnOutcome:
        if idle_timeout is None:
            idle_timeout = turn_timeout + CANCEL_GRACE_SECONDS
        setup_deadline = time.monotonic() + HANDSHAKE_SECONDS
        turn_deadline: float | None = None
        cancel_deadline: float | None = None
        cancel_outcome = TurnOutcome.INTERRUPTED
        accepted = False
        prompt_taken = False
        requests = 0
        resuming = self.thread_id is not None
        # The session a peer spoke of before its reply to `session/new` named
        # one. Grok lists a new session's commands first.
        early_session: str | None = None

        def mark_started() -> None:
            nonlocal accepted
            if prompt_taken and not accepted:
                on_started()
                accepted = True

        def mark_taken() -> None:
            nonlocal prompt_taken
            prompt_taken = True

        def poll() -> bool:
            nonlocal cancel_deadline, cancel_outcome
            if should_abandon is not None and should_abandon():
                raise WorkerAbandoned()
            if check_egress is not None:
                check_egress()
            now = time.monotonic()
            if cancel_deadline is not None and now >= cancel_deadline:
                return True
            self.writer.pump()
            control, _ = read_control()
            if (
                turn_deadline is not None
                and cancel_deadline is None
                and (control is not Control.RUN or now >= turn_deadline)
            ):
                if control is Control.RUN:
                    cancel_outcome = TurnOutcome.TURN_TIMEOUT
                self._send(
                    method="session/cancel", params={"sessionId": self.thread_id}
                )
                cancel_deadline = now + CANCEL_GRACE_SECONDS
            return False

        def handle_notification_or_request(frame: dict[str, object]) -> bool:
            nonlocal requests, early_session
            method, params = frame.get("method"), frame.get("params")
            if not isinstance(method, str):
                return False
            if "id" not in frame:
                if method == "session/update":
                    named = (
                        params.get("sessionId") if isinstance(params, dict) else None
                    )
                    if (
                        self.thread_id is None
                        and early_session is None
                        and isinstance(named, str)
                    ):
                        early_session = named
                    if named is None or named != (self.thread_id or early_session):
                        raise RunError(
                            WORKER_PROTOCOL_ERROR, "ACP updated the wrong session"
                        )
                    update = params.get("update")
                    if not isinstance(update, dict):
                        raise RunError(
                            WORKER_PROTOCOL_ERROR, "ACP session update is not an object"
                        )
                    if update.get("sessionUpdate") in TURN_UPDATES:
                        mark_started()
                    # A stored session's replay is recorded. A new session has
                    # nothing of this turn to tell before it has its prompt.
                    if resuming or prompt_taken:
                        _update_events(update, on_event)
                return True

            request_id = frame["id"]
            if type(request_id) not in (int, str):
                raise RunError(WORKER_PROTOCOL_ERROR, "ACP sent an invalid request id")
            is_permission = method == PERMISSION
            requests += 1
            denial = None
            if (
                is_permission
                and isinstance(params, dict)
                and self.thread_id is not None
                and params.get("sessionId") == self.thread_id
            ):
                mark_started()
                denial = _permission_denial(
                    params, cancelled=cancel_deadline is not None
                )
            code = (
                "approval_limit"
                if requests >= MAX_SERVER_REQUESTS
                else ("approval_refused" if denial is None else None)
            )
            on_request(
                {
                    "method": recorded_method(method),
                    "kind": "permissions" if is_permission else "other",
                    "decision": "declined" if code is None else "refused",
                    **(
                        {
                            "reason": "no_refusal_reply"
                            if code == "approval_refused"
                            else code
                        }
                        if code
                        else {}
                    ),
                    "request": request_digest(params),
                }
            )
            if denial is None:
                self._send(id=request_id, error=REFUSAL)
            else:
                self._send(id=request_id, result=denial)
            if code is not None:
                raise RunError(code, "ACP worker request was refused")
            return True

        def response(request_id: int) -> dict[str, object] | None:
            while True:
                self.writer.pump()
                deadline = (
                    setup_deadline
                    if turn_deadline is None
                    else (
                        float("inf")
                        if cancel_deadline is not None
                        else time.monotonic() + idle_timeout
                    )
                )
                try:
                    frame = self.reader.read_frame(deadline, on_poll=poll)
                except RunError as error:
                    if error.code != "worker_timeout" or cancel_deadline is None:
                        raise
                    # A poll during this read started cancellation. Read again
                    # under the cancellation deadline to allow the full grace.
                    continue
                if frame is None:
                    return None
                if handle_notification_or_request(frame):
                    continue
                answered = frame.get("id")
                whole = isinstance(frame.get("result"), dict) != isinstance(
                    frame.get("error"), dict
                )
                # romper numbers its requests. Grok puts the answers to requests
                # of its own on the wire as well, each under a name.
                if (
                    whole
                    and not ("result" in frame and "error" in frame)
                    and isinstance(answered, str)
                    and not answered.isdecimal()
                ):
                    continue
                if type(answered) is not int or answered != request_id:
                    raise RunError(
                        WORKER_PROTOCOL_ERROR, "ACP replied to the wrong request"
                    )
                if not whole:
                    raise RunError(WORKER_PROTOCOL_ERROR, "ACP sent an invalid reply")
                return frame

        self._send(
            id=1,
            method="initialize",
            params={"protocolVersion": 1, "clientCapabilities": {}},
        )
        initialized = response(1)
        assert initialized is not None
        result = initialized.get("result")
        if (
            not isinstance(result, dict)
            or type(result.get("protocolVersion")) is not int
            or result["protocolVersion"] != 1
        ):
            raise RunError(WORKER_PROTOCOL_ERROR, "worker did not negotiate ACP v1")
        capabilities = result.get("agentCapabilities", {})
        if not isinstance(capabilities, dict):
            raise RunError(
                WORKER_PROTOCOL_ERROR, "ACP agent capabilities are not an object"
            )

        params: dict[str, object] = {"cwd": WORKTREE_MOUNT, "mcpServers": []}
        method = "session/new"
        if resuming:
            session_capabilities = capabilities.get("sessionCapabilities")
            if isinstance(session_capabilities, dict) and isinstance(
                session_capabilities.get("resume"), dict
            ):
                method = "session/resume"
            elif capabilities.get("loadSession") is True:
                method = "session/load"
            else:
                raise RunError(
                    THREAD_MISSING, "ACP worker cannot reopen the stored session"
                )
            params["sessionId"] = self.thread_id
        self._send(id=2, method=method, params=params)
        opened = response(2)
        assert opened is not None
        error = opened.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            missing = (
                isinstance(message, str) and "session not found" in message.lower()
            )
            if resuming and (missing or error.get("code") == -32002):
                raise RunError(
                    THREAD_MISSING, "ACP worker could not find the stored session"
                )
            raise RunError("worker_failed", "ACP worker refused to open a session")
        if not resuming:
            result = opened.get("result")
            session = result.get("sessionId") if isinstance(result, dict) else None
            if not valid_thread_id(session):
                raise RunError(
                    WORKER_PROTOCOL_ERROR, "ACP worker reported an invalid session id"
                )
            if early_session not in (None, session):
                raise RunError(WORKER_PROTOCOL_ERROR, "ACP updated the wrong session")
            self.thread_id = str(session)

        requests = 0
        turn_deadline = time.monotonic() + turn_timeout
        self._send(
            id=3,
            method="session/prompt",
            params={
                "sessionId": self.thread_id,
                "prompt": [{"type": "text", "text": prompt}],
            },
            on_written=mark_taken,
        )
        try:
            prompted = response(3)
        except WorkerExited:
            if cancel_deadline is not None:
                return cancel_outcome
            raise
        if prompted is None:
            return cancel_outcome
        result = prompted.get("result")
        if not isinstance(result, dict):
            raise RunError("worker_failed", "ACP worker refused the prompt")
        reason = result.get("stopReason")
        if reason not in STOP_REASONS:
            raise RunError(
                WORKER_PROTOCOL_ERROR, "ACP worker reported an invalid stop reason"
            )
        if not prompt_taken and cancel_deadline is None:
            raise RunError("worker_failed", "ACP worker never took its prompt")
        mark_started()
        if reason == "cancelled" or cancel_deadline is not None:
            # The request has had its one answer. An end that crossed the cancel
            # is still the end of a turn romper asked to stop.
            return cancel_outcome
        return TurnOutcome.COMPLETED

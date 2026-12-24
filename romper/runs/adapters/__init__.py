"""Run adapter capabilities and transport selection."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from romper.runs import ACP_WORKER, CLI_WORKER, CODEX_WORKER, FIXTURE_WORKER
from romper.runs.adapters.base import (
    Adapter,
    AdapterSpec,
    BoundData,
    Interrupt,
    NdjsonEvent,
    NdjsonFrames,
    NdjsonInput,
    Resume,
    Steer,
    TmpfsFile,
    Transport,
    Usage,
)
from romper.runs.adapters.base import (
    LaunchContext as LaunchContext,
)
from romper.runs.adapters.base import (
    WorkerAbandoned as WorkerAbandoned,
)
from romper.runs.adapters.base import (
    WorkerSession as WorkerSession,
)
from romper.runs.adapters.base import (
    group_gone as group_gone,
)
from romper.runs.layout import HOME_MOUNT

SIGNAL_FIXTURE = "fixture-sigint"

CODEX_CREDENTIAL = TmpfsFile(Path("/run/codex/auth.json"), 0o600)

STREAM_JSON_FRAMES = NdjsonFrames(
    kind="/type",
    session=("system", "/session_id"),
    terminal=("result", "/subtype"),
    events=(
        NdjsonEvent(
            "assistant", "message.assistant", (("text", "/message/content/0/text"),)
        ),
    ),
    resume_arguments=("--resume", "{session}"),
    outcomes=(("success", "completed"), ("error_during_execution", "failed")),
    opening=("/subtype", "init"),
)

ADAPTERS = {
    ACP_WORKER: AdapterSpec(
        key=ACP_WORKER,
        catalog_id=None,
        transport=Transport.ACP,
        steer=Steer.NONE,
        interrupt=Interrupt.PROTOCOL,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=None,
        gui=False,
        ledger_agent=None,
    ),
    CLI_WORKER: AdapterSpec(
        key=CLI_WORKER,
        catalog_id=None,
        transport=Transport.NDJSON_ONESHOT,
        steer=Steer.NONE,
        interrupt=Interrupt.SIGINT,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=None,
        gui=False,
        ledger_agent=None,
        ndjson=NdjsonFrames(
            kind="/type",
            session=("session", "/id"),
            terminal=("done", "/outcome"),
            events=(NdjsonEvent("message", "message.assistant", (("text", "/text"),)),),
        ),
    ),
    CODEX_WORKER: AdapterSpec(
        key=CODEX_WORKER,
        catalog_id="codex",
        transport=Transport.APP_SERVER,
        steer=Steer.PROTOCOL,
        interrupt=Interrupt.PROTOCOL,
        resume=Resume.THREAD,
        usage=Usage.PROTOCOL,
        credential=CODEX_CREDENTIAL,
        gui=True,
        ledger_agent="codex",
    ),
    "claude": AdapterSpec(
        key="claude",
        catalog_id="claude-code",
        transport=Transport.NDJSON_BIDI,
        steer=Steer.STDIN,
        interrupt=Interrupt.SIGINT,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=BoundData(Path(HOME_MOUNT) / ".claude/.credentials.json"),
        gui=True,
        ledger_agent="claude",
        flags_verified=False,
        ndjson=replace(
            STREAM_JSON_FRAMES,
            arguments=(
                "-p",
                "--output-format",
                "stream-json",
                "--input-format",
                "stream-json",
                # `-p` refuses stream-json output without it.
                "--verbose",
                # Nobody is there to ask, and Claude refuses what it would ask
                # about. The sandbox is the boundary (decision 56).
                "--permission-mode",
                "bypassPermissions",
            ),
            input=NdjsonInput(
                template='{"type":"user","message":{"role":"user","content":[{"type":"text"}]}}',
                text="/message/content/0/text",
            ),
        ),
    ),
    "grok": AdapterSpec(
        key="grok",
        catalog_id="grok",
        transport=Transport.ACP,
        steer=Steer.NONE,
        interrupt=Interrupt.PROTOCOL,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=BoundData(Path(HOME_MOUNT) / ".grok/auth.json"),
        gui=True,
        ledger_agent="grok",
        flags_verified=False,
        # Without the option Grok asks before every command, and a refusal ends
        # its turn as cancelled (decision 56).
        acp_arguments=("agent", "--always-approve", "stdio"),
    ),
    "agy": AdapterSpec(
        key="agy",
        catalog_id="agy",
        transport=Transport.ACP,
        steer=Steer.NONE,
        interrupt=Interrupt.PROTOCOL,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=None,
        gui=True,
        ledger_agent="agy",
        flags_verified=False,
        acp_arguments=("acp",),
    ),
    "cursor-agent": AdapterSpec(
        key="cursor-agent",
        catalog_id="cursor-agent",
        transport=Transport.NDJSON_ONESHOT,
        steer=Steer.NONE,
        interrupt=Interrupt.SIGINT,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=None,
        gui=True,
        ledger_agent="cursor-agent",
        flags_verified=False,
        ndjson=replace(
            STREAM_JSON_FRAMES,
            arguments=(
                "-p",
                "--output-format",
                "stream-json",
                "--stream-partial-output",
            ),
            prompt_stdin=True,
        ),
    ),
    "opencode": AdapterSpec(
        key="opencode",
        catalog_id="opencode",
        transport=Transport.NDJSON_ONESHOT,
        steer=Steer.NONE,
        interrupt=Interrupt.SIGINT,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=BoundData(Path(HOME_MOUNT) / ".local/share/opencode/auth.json"),
        gui=True,
        ledger_agent="opencode",
        flags_verified=False,
        ndjson=NdjsonFrames(
            kind="/type",
            session=("step_start", "/sessionID"),
            terminal=None,
            events=(
                NdjsonEvent("text", "message.assistant", (("text", "/part/text"),)),
            ),
            arguments=("run", "--format", "json"),
            resume_arguments=("--session", "{session}"),
            prompt_stdin=True,
        ),
    ),
    "hermes": AdapterSpec(
        key="hermes",
        catalog_id="hermes",
        transport=Transport.NDJSON_ONESHOT,
        steer=Steer.NONE,
        interrupt=Interrupt.SIGINT,
        resume=Resume.SESSION,
        usage=Usage.NONE,
        credential=BoundData(
            Path(HOME_MOUNT) / ".hermes/auth.json",
            (
                Path(HOME_MOUNT) / ".hermes/nous_auth.json",
                Path(HOME_MOUNT) / ".hermes/shared/nous_auth.json",
            ),
        ),
        gui=True,
        ledger_agent="hermes",
        flags_verified=False,
        ndjson=NdjsonFrames(
            kind="/type",
            session=("system", "/session_id"),
            # Its `result` frame is not its last act: it names the session with
            # one more model call and exits after that, so the exit is the end.
            terminal=None,
            events=(NdjsonEvent("text", "message.assistant", (("text", "/text"),)),),
            arguments=("chat", "--format", "stream-json", "--query-file", "-"),
            resume_arguments=("--resume", "{session}"),
            prompt_stdin=True,
        ),
    ),
    FIXTURE_WORKER: AdapterSpec(
        key=FIXTURE_WORKER,
        catalog_id=None,
        transport=Transport.APP_SERVER,
        steer=Steer.PROTOCOL,
        interrupt=Interrupt.PROTOCOL,
        resume=Resume.THREAD,
        usage=Usage.PROTOCOL,
        credential=None,
        gui=True,
        ledger_agent="codex",
    ),
}

ADAPTERS[SIGNAL_FIXTURE] = replace(
    ADAPTERS[FIXTURE_WORKER],
    key=SIGNAL_FIXTURE,
    steer=Steer.NONE,
    interrupt=Interrupt.SIGINT,
)

AGENT_KEYS = tuple(
    key for key in ADAPTERS if key not in (FIXTURE_WORKER, SIGNAL_FIXTURE)
)


def _app_server() -> Adapter:
    from romper.runs.adapters.codex import CodexAdapter

    return CodexAdapter()


def _ndjson() -> Adapter:
    from romper.runs.adapters.ndjson import NdjsonAdapter

    return NdjsonAdapter()


def _acp() -> Adapter:
    from romper.runs.adapters.acp import AcpAdapter

    return AcpAdapter()


TRANSPORTS: dict[Transport, Callable[[], Adapter]] = {
    Transport.APP_SERVER: _app_server,
    Transport.ACP: _acp,
    Transport.NDJSON_ONESHOT: _ndjson,
    Transport.NDJSON_BIDI: _ndjson,
}


def adapter_for(spec: AdapterSpec) -> Adapter:
    return TRANSPORTS[spec.transport]()

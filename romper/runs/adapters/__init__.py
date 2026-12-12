"""Run adapter capabilities and transport selection."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from romper.runs import ACP_WORKER, CLI_WORKER, CODEX_WORKER, FIXTURE_WORKER
from romper.runs.adapters.base import (
    Adapter,
    AdapterSpec,
    Interrupt,
    NdjsonEvent,
    NdjsonFrames,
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

SIGNAL_FIXTURE = "fixture-sigint"

CODEX_CREDENTIAL = TmpfsFile(Path("/run/codex/auth.json"), 0o600)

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
        ledger_agent=None,
    ),
}

ADAPTERS[SIGNAL_FIXTURE] = replace(
    ADAPTERS[FIXTURE_WORKER],
    key=SIGNAL_FIXTURE,
    steer=Steer.NONE,
    interrupt=Interrupt.SIGINT,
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

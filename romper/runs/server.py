"""The run service's HTTP app: the one door a remote client has.

The gate outside the app authenticates one bearer per request and puts the
grant it holds where the handlers read it. A handler judges that grant against
the scope matrix, then calls the same store and operation functions the command
line calls, and serializes nothing of its own: the two surfaces answer from one
reader, so they cannot drift apart.

Every refusal is `romper/runs/errors.py`'s body with that table's status, and
the header ladder is `romper/web/server.py:private_sync_endpoint`'s, which is
also the MCP SDK's. One ladder and one error table for all three surfaces.

Nothing here opens a layout, loads a config or reads a token record of its own:
the daemon that owns the runs passes those in, and every blocking call they
make runs in a worker thread, so one slow read cannot stall the loop.
"""

import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import BinaryIO

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from romper.runs import (
    Caller,
    RunError,
    RunsConfig,
    Transport,
    operations,
    parse_count,
    valid_run_id,
    wakeup,
)
from romper.runs.authz import RunAction, authorize
from romper.runs.errors import error_status, remote_body
from romper.runs.layout import RunsLayout
from romper.runs.mcp_tools import TOOLS, ToolCall
from romper.runs.sse import (
    SSE_MAX_STREAMS,
    EventStream,
    too_many_streams,
)
from romper.runs.store import (
    EVENTS_DEFAULT_LIMIT,
    EVENTS_MAX_CURSOR,
    EVENTS_MAX_LIMIT,
    RunStore,
)
from romper.runs.tokens import Grant, RunsTokens
from romper.runs.transitions import STEER_DELIVERY, Action, Delivery

BASE_PATH = "/v1"
# The grant of the request being served. The gate sets it, and a handler reads
# it instead of being handed a principal through every call.
GRANT: ContextVar[Grant] = ContextVar("runs_grant")
# How many blocking calls the app may have in flight, how many of them may be
# a `git diff`, and how many may be a readiness probe. All three are sized to
# leave room beyond the stream cap D7 adds; no measurement backs any of the
# numbers. A probe runs a sandboxed handshake for each configured worker, so
# it is capped the way a diff is: a read token cannot make this host start a
# sandbox per agent as fast as it can send requests.
THREAD_LIMIT = 64
DIFF_LIMIT = 4
PROBE_LIMIT = 2
NO_STORE = {"Cache-Control": "no-store"}
# How much of an artifact one read takes. The file is a recording, so it is
# read in pieces rather than held in memory.
ARTIFACT_CHUNK_BYTES = 1024 * 1024
AUTHENTICATE = {"WWW-Authenticate": "Bearer"}
_SCHEME = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr]")
# The two filters a listing takes, as a client writes them.
REPO_FILTER = "repo"
STATE_FILTER = "state"
LIST_FILTERS = frozenset({REPO_FILTER, STATE_FILTER})
# Where the gate leaves the request's grant for the app behind it.
SCOPE_STATE = "state"
# The largest body any route reads, and the header that carries a replay key.
MAX_REQUEST_BYTES = 256 * 1024
IDEMPOTENCY_HEADER = "idempotency-key"
JSON_TYPE = "application/json"
# What a client asks for to get the live stream instead of one page, and the
# header it resumes with. `Last-Event-ID` is what an `EventSource` resends on
# its own, so it is the cursor when both it and the query are sent.
STREAM_TYPE = "text/event-stream"
LAST_EVENT_ID = "last-event-id"
# Where a tool client talks to this service, through the official SDK's
# transport. The REST routes and the mount take one pair of host and origin
# lists, so there is one guard and not two.
MCP_PATH = "/mcp"
MCP_METHODS = ["GET", "POST", "DELETE"]
# How a message is delivered: behind the turns the run has, or into the turn it
# is running now. Both words are the store's own, so one vocabulary reaches a
# client, the command line and the rows.
QUEUE_DELIVERY = Delivery.QUEUE.value


# What a handler answers with: one JSON response, or the event stream, which
# writes its frames as they are committed instead of a body.
type Reply = Response | EventStream


@dataclass(frozen=True)
class RestRoute:
    """One route of the service, and the action the scope matrix judges it by.

    The table is the whole route list: a path outside it is 404. It names an
    action rather than a scope, so a route cannot invent a rule of its own, and
    `tests/test_runs_mcp_e2e.py` can hold the tools to the same actions.
    """

    path: str
    method: str
    action: RunAction
    # Whether the route reads a JSON body. One that does not takes none: a
    # request that carries one is the caller's own mistake, not a body to
    # ignore.
    body: bool = False


ROUTES: tuple[RestRoute, ...] = (
    # Which agents this host could run. It names no run and no repository, so
    # it is the one read whose grant is judged on its scope alone.
    RestRoute("/agents", "GET", RunAction.AGENTS),
    RestRoute("/runs", "GET", RunAction.LIST),
    RestRoute("/runs", "POST", RunAction.CREATE, body=True),
    RestRoute("/runs/{run_id}", "GET", RunAction.GET),
    RestRoute("/runs/{run_id}/events", "GET", RunAction.EVENTS),
    RestRoute("/runs/{run_id}/diff", "GET", RunAction.DIFF),
    # The listing and the fetch are one action and one handler: both are a
    # read of the same run and both need the same grant, so the handler reads
    # the path to tell which of the two it was asked for.
    RestRoute("/runs/{run_id}/artifacts", "GET", RunAction.ARTIFACTS),
    RestRoute("/runs/{run_id}/artifacts/{artifact_id}", "GET", RunAction.ARTIFACTS),
    # `messages` reaches the steer row through its `delivery`, and the resume
    # row when the run it names has settled: the matrix judges what the
    # request turns out to be, not what the path is called.
    RestRoute("/runs/{run_id}/messages", "POST", RunAction.MESSAGE, body=True),
    RestRoute("/runs/{run_id}/resume", "POST", RunAction.RESUME, body=True),
    RestRoute("/runs/{run_id}/interrupt", "POST", RunAction.INTERRUPT),
    RestRoute("/runs/{run_id}/stop", "POST", RunAction.STOP),
)


class _Bodiless(Exception):
    """A refusal with no body, raised where the header or the body ladder finds
    it and carried out by the one handler that answers for a route."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


def _refused(error: RunError) -> Response:
    """What a refusal sends: the code, the fixed message, and the run where the
    refusal knows one. Never the prompt, never a path."""
    return JSONResponse(
        remote_body(error), status_code=error_status(error.code), headers=NO_STORE
    )


def _empty(status: int) -> Response:
    """A refusal that says nothing at all: a path or a method the app does not
    serve, and a header it will not answer."""
    return Response(status_code=status, headers=NO_STORE)


def _caller() -> Caller:
    return GRANT.get().caller(Transport.REST)


def _run_id(request: Request) -> str:
    run_id = request.path_params["run_id"]
    if not valid_run_id(run_id):
        raise RunError("invalid_run_id", "run id is invalid")
    return str(run_id)


def _named_run_id(request: Request) -> str:
    """The id a mutation names, as the caller sent it.

    A read refuses a malformed id here, because a read writes nothing. A
    mutation records its refusal before it judges anything, so the operations
    layer is where the id is checked and this is only how it gets there.
    """
    return str(request.path_params["run_id"])


def _only_query(request: Request, allowed: frozenset[str]) -> dict[str, str]:
    """This request's query, once it holds nothing unexpected. An unknown name
    or a repeated one is refused, so a client never gets an answer to a
    question the route did not read."""
    items = request.query_params.multi_items()
    if len(items) != len(request.query_params) or not request.query_params.keys() <= (
        allowed
    ):
        raise RunError("invalid_request", "query is not one of the route's filters")
    return dict(request.query_params)


def _count(text: str, *, code: str, low: int, high: int) -> int:
    """A whole number a client sent, in the range the field allows, by the
    rule the command line uses for the same field.

    The range is checked here and not left to the store, because a stream
    reads the store after its 200 has been sent: a cursor out of range has to
    be refused before anything is answered.
    """
    value = parse_count(text)
    if value is None or not low <= value <= high:
        raise RunError(code, f"value must be a whole number from {low} to {high}")
    return value


async def _in_thread[T](work: Callable[[], T]) -> T:
    """Every store, git and token call goes through here, so no handler blocks
    the loop that serves the other requests."""
    return await anyio.to_thread.run_sync(work)


def _artifact_chunks(handle: BinaryIO) -> Iterator[bytes]:
    """The bytes of one artifact, from the file the fetch opened and checked.

    Starlette reads a synchronous iterator in its own thread, so a large file
    does not block the loop, and the file is closed whether the client read
    it to the end or went away.
    """
    try:
        while chunk := handle.read(ARTIFACT_CHUNK_BYTES):
            yield chunk
    finally:
        handle.close()


def _wants_stream(request: Request) -> bool:
    """Whether this request asked for the stream. Anything else, including a
    request with no `Accept` at all, gets the JSON page."""
    return STREAM_TYPE in ",".join(request.headers.getlist("accept"))


def _idempotency_key(request: Request) -> str | None:
    """The replay key of a write request. The header is the only place one
    comes from: a body field named `idempotency_key` is refused with the rest
    of an unknown field, so a key is never read from two places."""
    keys = request.headers.getlist(IDEMPOTENCY_HEADER)
    if len(keys) > 1:
        raise RunError(
            "invalid_request", f"send one {IDEMPOTENCY_HEADER} header or none"
        )
    return keys[0] if keys else None


async def _json_body(
    request: Request, *, allowed: frozenset[str], required: frozenset[str]
) -> dict[str, str]:
    """The fields a write route takes, and nothing else.

    The body is read with a bound, because a `Content-Length` a client sent is
    a claim and not a fact. Every field this slice takes is a string, so a
    field of any other type is refused with the fields the route does not know.
    """
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise _Bodiless(413)
        body.extend(chunk)
    try:
        payload = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise RunError("invalid_request", "body is not JSON") from None
    if (
        not isinstance(payload, dict)
        or not payload.keys() <= allowed
        or not required <= payload.keys()
        or not all(isinstance(value, str) for value in payload.values())
    ):
        raise RunError("invalid_request", "body is not the fields this route takes")
    return payload


def create_app(
    layout: RunsLayout,
    config: RunsConfig,
    tokens: RunsTokens,
    *,
    tailnet_host: str | None,
    https_port: int,
):
    """The app a tailnet proxy reaches, gate and all.

    `layout` and `config` belong to the process that owns these runs, and the
    app holds them for its lifetime: a config change takes effect when that
    process restarts, as it already does for the daemon's own work.

    With no `tailnet_host` the app answers only to `localhost`, the name the
    proxy sends to a Unix socket target. A host whose Tailscale name romper
    never recorded is such a host, and it refuses every other name rather
    than accepting one nobody published.
    """
    # One wakeup registry serves one process, and it keeps the reason a
    # stopping service closed its streams with. Building an app is a service
    # starting, so it serves streams again from here.
    wakeup.reopen()
    allowed_hosts = ["localhost"]
    allowed_origins: list[str] = []
    if tailnet_host is not None:
        allowed_hosts.append(f"{tailnet_host}:{https_port}")
        allowed_origins.append(f"https://{tailnet_host}:{https_port}")
    diffs = anyio.Semaphore(DIFF_LIMIT)
    probes = anyio.Semaphore(PROBE_LIMIT)

    def _check_headers(request: Request, *, body: bool) -> None:
        """The ladder every route answers before it reads anything.

        `localhost` is an allowed host because a tailnet proxy sends it to a
        Unix socket target. There is no loopback listener, so no address and
        port of this host is in either list.

        A route that reads a body also holds the request to one media type and
        one length it will accept. A route that reads none refuses a body
        outright, so a field it would have ignored is the caller's mistake.
        """
        headers = request.headers
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0] not in allowed_hosts:
            raise _Bodiless(421)
        origins = headers.getlist("origin")
        if len(origins) > 1 or (origins and origins[0] not in allowed_origins):
            raise _Bodiless(403)
        lengths = headers.getlist("content-length")
        if len(lengths) > 1 or any(not one.isdigit() for one in lengths):
            raise RunError("invalid_request", "send one Content-Length or none")
        length = int(lengths[0]) if lengths else 0
        if not body:
            if length:
                raise RunError("invalid_request", "this route takes no body")
            return
        if headers.get("content-type", "").split(";", 1)[0].strip() != JSON_TYPE:
            raise _Bodiless(415)
        if length > MAX_REQUEST_BYTES:
            raise _Bodiless(413)

    def _guarded(handler: Callable[[Request], Awaitable[Reply]], *, body: bool):
        async def endpoint(request: Request) -> Reply:
            try:
                _check_headers(request, body=body)
                return await handler(request)
            except _Bodiless as refused:
                return _empty(refused.status)
            except RunError as error:
                return _refused(error)
            except (OSError, ValueError):
                # The host's own work failed. The body carries a fixed message
                # and nothing from the request.
                return _refused(RunError("run_failed", "run operation failed"))

        return endpoint

    async def probe_agents[T](caller: Caller, work: Callable[[], T]) -> T:
        authorize(caller, RunAction.AGENTS, None)
        try:
            probes.acquire_nowait()
        except anyio.WouldBlock:
            raise RunError(
                "readiness_busy", "all readiness probe slots are in use"
            ) from None
        try:
            return await _in_thread(work)
        finally:
            probes.release()

    async def list_agents(request: Request) -> Response:
        """Which agents this host could run. It takes no filter: the answer is
        every adapter row, and a client reads the row it cares about."""
        caller = _caller()
        _only_query(request, frozenset())
        listed = await probe_agents(
            caller, lambda: operations.read_agents(layout, config, caller=caller)
        )
        return JSONResponse(listed, headers=NO_STORE)

    async def list_runs(request: Request) -> Response:
        caller = _caller()
        query = _only_query(request, LIST_FILTERS)
        return JSONResponse(
            await _in_thread(
                lambda: operations.read_runs(
                    layout,
                    repo=query.get(REPO_FILTER),
                    state=query.get(STATE_FILTER),
                    caller=caller,
                )
            ),
            headers=NO_STORE,
        )

    async def get_run(request: Request) -> Response:
        caller = _caller()
        run_id = _run_id(request)
        return JSONResponse(
            await _in_thread(
                lambda: operations.read_run(layout, run_id=run_id, caller=caller)
            ),
            headers=NO_STORE,
        )

    async def run_events(request: Request) -> Reply:
        """One run's events: the page by default, the live stream for a client
        that asks for one.

        Both forms are this one route, because they answer from the same store
        reader with the same event objects. The stream takes its cursor from
        `Last-Event-ID` first, which is what an `EventSource` resends, and
        reads no `limit`: it sends every event there is.
        """
        if _wants_stream(request):
            return await _event_stream(request)
        query = _only_query(request, frozenset({"after_seq", "limit"}))
        after_seq = _count(
            query.get("after_seq", "0"),
            code="invalid_cursor",
            low=0,
            high=EVENTS_MAX_CURSOR,
        )
        limit = _count(
            query.get("limit", str(EVENTS_DEFAULT_LIMIT)),
            code="invalid_limit",
            low=1,
            high=EVENTS_MAX_LIMIT,
        )
        caller = _caller()
        run_id = _run_id(request)
        return JSONResponse(
            await _in_thread(
                lambda: operations.read_events(
                    layout,
                    run_id=run_id,
                    after_seq=after_seq,
                    limit=limit,
                    caller=caller,
                )
            ),
            headers=NO_STORE,
        )

    async def _event_stream(request: Request) -> Reply:
        query = _only_query(request, frozenset({"after_seq"}))
        cursor = request.headers.getlist(LAST_EVENT_ID)
        if len(cursor) > 1:
            raise RunError("invalid_cursor", f"send one {LAST_EVENT_ID} header or none")
        after_seq = _count(
            cursor[0] if cursor else query.get("after_seq", "0"),
            code="invalid_cursor",
            low=0,
            high=EVENTS_MAX_CURSOR,
        )
        caller = _caller()
        run = await _in_thread(
            lambda: operations.authorized_run(
                layout,
                action=RunAction.EVENTS,
                run_id=_run_id(request),
                caller=caller,
            )
        )
        # The ticket is taken before the first read, so no event committed
        # between that read and the registration can be missed, and it is this
        # stream's claim on one of the service's slots.
        ticket = wakeup.register(str(run["run_id"]), limit=SSE_MAX_STREAMS)
        if ticket is None:
            raise too_many_streams()
        return EventStream(
            RunStore(layout),
            tokens,
            ticket=ticket,
            grant=GRANT.get(),
            repo=str(run["repo"]),
            after_seq=after_seq,
        )

    async def run_diff(request: Request) -> Response:
        caller = _caller()
        run_id = _run_id(request)
        # One token cannot fill the thread pool with large patches: the git
        # subprocesses a diff runs are capped for the whole app.
        async with diffs:
            result = await _in_thread(
                lambda: operations.read_diff(layout, run_id=run_id, caller=caller)
            )
        return JSONResponse(result, headers=NO_STORE)

    async def run_artifacts(request: Request) -> Response:
        """A run's artifacts, or the bytes of one of them.

        The bytes stream from the one file the fetch opened and checked, with
        the content type the row carries, which came from the fixed
        media-type table and never from the file or the request. The file is
        never reopened by name, so what this answers is what was checked. A
        recording or a failed artifact answers 409 with its state instead of
        a partial file.
        """
        caller = _caller()
        run_id = _run_id(request)
        artifact_id = request.path_params.get("artifact_id")
        if artifact_id is None:
            return JSONResponse(
                await _in_thread(
                    lambda: operations.read_artifacts(
                        layout, run_id=run_id, caller=caller
                    )
                ),
                headers=NO_STORE,
            )
        fetched = await _in_thread(
            lambda: operations.read_artifact_file(
                layout, run_id=run_id, artifact_id=str(artifact_id), caller=caller
            )
        )
        return StreamingResponse(
            _artifact_chunks(fetched.handle),
            media_type=fetched.media_type,
            headers={
                **NO_STORE,
                "X-Content-Type-Options": "nosniff",
                "Content-Length": str(fetched.size),
            },
        )

    async def create_run(request: Request) -> Response:
        """Queue a run, and answer with the run as the request committed it.

        A replay of the same key and the same payload answers 200 with the run
        that key already named; a run this request created answers 201. No
        route waits for a run to settle, so a client learns the rest from the
        events it reads (O2).
        """
        caller = _caller()
        fields = frozenset({"repo", "agent", "prompt"})
        body = await _json_body(request, allowed=fields, required=fields)
        key = _idempotency_key(request)
        created = await _in_thread(
            lambda: operations.create(
                layout,
                config,
                repo=body["repo"],
                agent=body["agent"],
                prompt=body["prompt"],
                idempotency_key=key,
                wait=False,
                caller=caller,
            )
        )
        return JSONResponse(
            created.run,
            status_code=200 if created.replayed else 201,
            headers=NO_STORE,
        )

    async def run_message(request: Request) -> Response:
        """One more turn of a run, or a steer of the turn it runs now.

        `delivery` says which, and the run's state says whether a queued turn
        is a message or a resume. Both answer with what the write committed.
        """
        caller = _caller()
        body = await _json_body(
            request,
            allowed=frozenset({"prompt", "delivery"}),
            required=frozenset({"prompt"}),
        )
        delivery = body.get("delivery", QUEUE_DELIVERY)
        if delivery not in (QUEUE_DELIVERY, STEER_DELIVERY):
            raise RunError(
                "invalid_delivery",
                f"delivery is {QUEUE_DELIVERY} or {STEER_DELIVERY}",
            )
        run_id = _named_run_id(request)
        key = _idempotency_key(request)
        prompt = body["prompt"]
        if delivery == STEER_DELIVERY:
            return JSONResponse(
                await _in_thread(
                    lambda: operations.steer(
                        layout,
                        run_id=run_id,
                        prompt=prompt,
                        idempotency_key=key,
                        wait=False,
                        caller=caller,
                    )
                ),
                headers=NO_STORE,
            )
        return JSONResponse(
            await _in_thread(
                lambda: operations.queue_turn(
                    layout,
                    action=Action.MESSAGE,
                    run_id=run_id,
                    prompt=prompt,
                    idempotency_key=key,
                    wait=False,
                    caller=caller,
                )
            ),
            headers=NO_STORE,
        )

    async def run_resume(request: Request) -> Response:
        caller = _caller()
        body = await _json_body(
            request,
            allowed=frozenset({"prompt"}),
            required=frozenset({"prompt"}),
        )
        run_id = _named_run_id(request)
        key = _idempotency_key(request)
        return JSONResponse(
            await _in_thread(
                lambda: operations.queue_turn(
                    layout,
                    action=Action.RESUME,
                    run_id=run_id,
                    prompt=body["prompt"],
                    idempotency_key=key,
                    wait=False,
                    caller=caller,
                )
            ),
            headers=NO_STORE,
        )

    async def run_interrupt(request: Request) -> Response:
        caller = _caller()
        run_id = _named_run_id(request)
        return JSONResponse(
            await _in_thread(
                lambda: operations.interrupt(
                    layout, run_id=run_id, caller=caller, wait=False
                )
            ),
            headers=NO_STORE,
        )

    async def run_stop(request: Request) -> Response:
        caller = _caller()
        run_id = _named_run_id(request)
        return JSONResponse(
            await _in_thread(
                lambda: operations.stop(
                    layout, run_id=run_id, caller=caller, wait=False
                )
            ),
            headers=NO_STORE,
        )

    def _tool_refusal(error: RunError) -> types.CallToolResult:
        """A refused tool call: the code and the fixed message a route would
        answer with, and nothing else. Never the prompt, never a path."""
        return types.CallToolResult(
            content=[
                types.TextContent(type="text", text=json.dumps(remote_body(error)))
            ],
            isError=True,
        )

    mcp = Server("romper-runs")

    @mcp.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=name,
                description=tool.description,
                inputSchema=tool.arguments.model_json_schema(),
            )
            for name, tool in TOOLS.items()
        ]

    @mcp.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict):
        """One tool call: the registry's row, then the operation it names.

        The grant is the gate's, read from the context the request set, so a
        tool and a route act for the same principal. Every refusal is an
        error result holding the service's own body, because a tool call has
        no status line to carry one.
        """
        try:
            tool = TOOLS.get(name)
            if tool is None:
                raise RunError(
                    "invalid_request", "this service has no tool of that name"
                )
            try:
                values = tool.arguments.model_validate(arguments)
            except ValidationError:
                raise RunError(
                    "invalid_request", "arguments are not the fields this tool takes"
                ) from None
            call = ToolCall(layout, config, GRANT.get().caller(Transport.MCP))
            # The same caps the routes take: a token cannot fill the thread
            # pool with large patches, nor the host with readiness probes.
            if tool.action is RunAction.AGENTS:
                result = await probe_agents(
                    call.caller, lambda: tool.call(call, values)
                )
            elif tool.action is RunAction.DIFF:
                async with diffs:
                    result = await _in_thread(lambda: tool.call(call, values))
            else:
                result = await _in_thread(lambda: tool.call(call, values))
            return [types.TextContent(type="text", text=json.dumps(result))]
        except RunError as error:
            return _tool_refusal(error)
        except (OSError, ValueError):
            return _tool_refusal(RunError("run_failed", "run operation failed"))

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    sessions = StreamableHTTPSessionManager(
        mcp, json_response=True, stateless=True, security_settings=security
    )

    class Mount:
        """The mount the SDK's transport serves. It is inside the app, so the
        bearer gate outside the app covers it."""

        async def __call__(self, scope, receive, send) -> None:
            await sessions.handle_request(scope, receive, send)

    handlers: dict[RunAction, Callable[[Request], Awaitable[Reply]]] = {
        RunAction.LIST: list_runs,
        RunAction.AGENTS: list_agents,
        RunAction.GET: get_run,
        RunAction.EVENTS: run_events,
        RunAction.DIFF: run_diff,
        RunAction.ARTIFACTS: run_artifacts,
        RunAction.CREATE: create_run,
        RunAction.MESSAGE: run_message,
        RunAction.RESUME: run_resume,
        RunAction.INTERRUPT: run_interrupt,
        RunAction.STOP: run_stop,
    }

    @asynccontextmanager
    async def lifespan(app: Starlette):
        anyio.to_thread.current_default_thread_limiter().total_tokens = THREAD_LIMIT
        async with sessions.run():
            yield

    app = Starlette(
        routes=[
            *(
                Route(
                    f"{BASE_PATH}{route.path}",
                    _guarded(handlers[route.action], body=route.body),
                    methods=[route.method],
                )
                for route in ROUTES
            ),
            Route(MCP_PATH, Mount(), methods=MCP_METHODS),
        ],
        exception_handlers={
            # A path or a method the app does not serve says nothing about what
            # it does serve.
            404: lambda request, error: _empty(404),
            405: lambda request, error: _empty(405),
        },
        lifespan=lifespan,
    )
    logging.getLogger("mcp").setLevel(logging.WARNING)
    return RunsBearerGate(app, tokens)


class RunsBearerGate:
    """One bearer per request, read from the token records every time.

    It sits outside the app, as the desktop's own gate does, so an
    unauthenticated request reaches no route, no body parser and no store. A
    revoked or rotated token takes effect on the next request, which is the
    rule `docs/threat-model.md` states for the desktop's tokens too.
    """

    def __init__(self, app, tokens: RunsTokens) -> None:
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = [
            value for key, value in scope["headers"] if key.lower() == b"authorization"
        ]
        grant: Grant | None = None
        if len(headers) == 1:
            scheme, _, bearer = headers[0].decode("latin1").partition(" ")
            if _SCHEME.fullmatch(scheme) and bearer and " " not in bearer:
                grant = await anyio.to_thread.run_sync(
                    lambda: self.tokens.authenticate(bearer)
                )
        if grant is None:
            response = Response(status_code=401, headers=AUTHENTICATE)
            return await response(scope, receive, send)
        reset = GRANT.set(grant)
        scope[SCOPE_STATE] = {**scope.get(SCOPE_STATE, {}), "grant": grant}
        try:
            return await self.app(scope, receive, send)
        finally:
            GRANT.reset(reset)

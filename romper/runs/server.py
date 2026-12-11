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

import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from romper.runs import (
    Caller,
    RunError,
    RunsConfig,
    Transport,
    parse_count,
    valid_run_id,
)
from romper.runs.authz import RunAction, authorize
from romper.runs.errors import error_body, error_status
from romper.runs.layout import RunsLayout
from romper.runs.store import (
    EVENTS_DEFAULT_LIMIT,
    EVENTS_MAX_CURSOR,
    EVENTS_MAX_LIMIT,
    RUN_STATES,
    RUNS_PAGE_LIMIT,
    RunStore,
)
from romper.runs.tokens import Grant, RunsTokens
from romper.runs.worktree import read_snapshot_diff

BASE_PATH = "/v1"
# The grant of the request being served. The gate sets it, and a handler reads
# it instead of being handed a principal through every call.
GRANT: ContextVar[Grant] = ContextVar("runs_grant")
# How many blocking calls the app may have in flight, and how many of them may
# be a `git diff`. Both are sized to leave room beyond the stream cap D7 adds;
# no measurement backs either number.
THREAD_LIMIT = 64
DIFF_LIMIT = 4
NO_STORE = {"Cache-Control": "no-store"}
AUTHENTICATE = {"WWW-Authenticate": "Bearer"}
_SCHEME = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr]")
# The two filters a listing takes, as a client writes them.
REPO_FILTER = "repo"
STATE_FILTER = "state"
LIST_FILTERS = frozenset({REPO_FILTER, STATE_FILTER})
# Where the gate leaves the request's grant for the app behind it.
SCOPE_STATE = "state"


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


ROUTES: tuple[RestRoute, ...] = (
    RestRoute("/runs", "GET", RunAction.LIST),
    RestRoute("/runs/{run_id}", "GET", RunAction.GET),
    RestRoute("/runs/{run_id}/events", "GET", RunAction.EVENTS),
    RestRoute("/runs/{run_id}/diff", "GET", RunAction.DIFF),
)


def _refused(error: RunError) -> Response:
    """What a refusal sends: the code, the fixed message, and the run where the
    refusal knows one. Never the prompt, never a path."""
    return JSONResponse(
        error_body(error), status_code=error_status(error.code), headers=NO_STORE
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
    """A whole number a client sent, by the rule the command line uses for the
    same field. The store holds the range; this names the field's own code."""
    value = parse_count(text)
    if value is None:
        raise RunError(code, f"value must be a whole number from {low} to {high}")
    return value


async def _in_thread[T](work: Callable[[], T]) -> T:
    """Every store, git and token call goes through here, so no handler blocks
    the loop that serves the other requests."""
    return await anyio.to_thread.run_sync(work)


def create_app(
    layout: RunsLayout,
    config: RunsConfig,
    tokens: RunsTokens,
    *,
    tailnet_host: str,
    https_port: int,
):
    """The app a tailnet proxy reaches, gate and all.

    `layout` and `config` belong to the process that owns these runs, and the
    app holds them for its lifetime: a config change takes effect when that
    process restarts, as it already does for the daemon's own work.
    """
    allowed_hosts = ["localhost", f"{tailnet_host}:{https_port}"]
    allowed_origins = [f"https://{tailnet_host}:{https_port}"]
    diffs = anyio.Semaphore(DIFF_LIMIT)

    def _check_headers(request: Request) -> Response | None:
        """The ladder every route answers before it reads anything.

        `localhost` is an allowed host because a tailnet proxy sends it to a
        Unix socket target. There is no loopback listener, so no address and
        port of this host is in either list.
        """
        headers = request.headers
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0] not in allowed_hosts:
            return _empty(421)
        origins = headers.getlist("origin")
        if len(origins) > 1 or (origins and origins[0] not in allowed_origins):
            return _empty(403)
        return None

    def _guarded(handler: Callable[[Request], Awaitable[Response]]):
        async def endpoint(request: Request) -> Response:
            refused = _check_headers(request)
            if refused is not None:
                return refused
            try:
                return await handler(request)
            except RunError as error:
                return _refused(error)
            except (OSError, ValueError):
                # The host's own work failed. The body carries a fixed message
                # and nothing from the request.
                return _refused(RunError("run_failed", "run operation failed"))

        return endpoint

    async def _authorized_run(action: RunAction, request: Request) -> dict[str, object]:
        """The run a per-run route names, once its caller may act on it.

        The scope is checked first, because it needs no read. Then the run is
        resolved, and its own repository is checked: a run of another
        repository answers `repo_not_allowed` and one that does not exist
        answers `run_not_found`, so a caller that already holds an id can tell
        the two apart (5.3).
        """
        caller = _caller()
        authorize(caller, action, None)
        run_id = _run_id(request)
        run = await _in_thread(lambda: RunStore(layout).show_run(run_id))
        authorize(caller, action, str(run["repo"]))
        return run

    async def list_runs(request: Request) -> Response:
        caller = _caller()
        query = _only_query(request, LIST_FILTERS)
        state = query.get(STATE_FILTER)
        if state is not None and state not in RUN_STATES:
            raise RunError("invalid_request", "state is not a run state")
        repo = query.get(REPO_FILTER)
        authorize(caller, RunAction.LIST, repo)
        grant = GRANT.get()
        page = await _in_thread(
            lambda: RunStore(layout).list_runs(
                repo=repo, state=state, repos=grant.repos, limit=RUNS_PAGE_LIMIT
            )
        )
        return JSONResponse(
            {"runs": page.runs, "has_more": page.has_more}, headers=NO_STORE
        )

    async def get_run(request: Request) -> Response:
        return JSONResponse(
            await _authorized_run(RunAction.GET, request), headers=NO_STORE
        )

    async def run_events(request: Request) -> Response:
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
        run = await _authorized_run(RunAction.EVENTS, request)
        run_id = str(run["run_id"])
        page = await _in_thread(
            lambda: RunStore(layout).events_page(
                run_id, after_seq=after_seq, limit=limit
            )
        )
        return JSONResponse(page, headers=NO_STORE)

    async def run_diff(request: Request) -> Response:
        run = await _authorized_run(RunAction.DIFF, request)
        # One token cannot fill the thread pool with large patches: the git
        # subprocesses a diff runs are capped for the whole app.
        async with diffs:
            result = await _in_thread(lambda: read_snapshot_diff(layout, run))
        return JSONResponse(result, headers=NO_STORE)

    handlers: dict[RunAction, Callable[[Request], Awaitable[Response]]] = {
        RunAction.LIST: list_runs,
        RunAction.GET: get_run,
        RunAction.EVENTS: run_events,
        RunAction.DIFF: run_diff,
    }

    @asynccontextmanager
    async def lifespan(app: Starlette):
        anyio.to_thread.current_default_thread_limiter().total_tokens = THREAD_LIMIT
        yield

    app = Starlette(
        routes=[
            Route(
                f"{BASE_PATH}{route.path}",
                _guarded(handlers[route.action]),
                methods=[route.method],
            )
            for route in ROUTES
        ],
        exception_handlers={
            # A path or a method the app does not serve says nothing about what
            # it does serve.
            404: lambda request, error: _empty(404),
            405: lambda request, error: _empty(405),
        },
        lifespan=lifespan,
    )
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

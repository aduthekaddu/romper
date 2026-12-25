"""The run service's read routes, over a real socket.

Every test here drives a real uvicorn on the private Unix socket the layout
names, with `httpx`, so what is proven is the app a tailnet proxy would reach:
the bearer gate outside it, the header ladder, and the four read routes.

The test that matters most is `test_rest_and_cli_json_match`. The command line
and this app call the same store functions, so a route that grew its own
serializer, or a store read that answered differently, shows up there as two
objects that differ.
"""

import asyncio
import json
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from test_runs_core_e2e import (
    SHOW_ONLY_FIELDS,
    LocalRunsEnv,
    _cli_output,
    _read_audit_records,
    _seed_scratch_repo,
    _write_runs_config,
)
from test_runs_resume_e2e import _completed_run

from romper.runs import load_local_config, wakeup
from romper.runs.layout import RunsLayout
from romper.runs.server import create_app
from romper.runs.sse import close_open_streams
from romper.runs.store import RUNS_PAGE_LIMIT
from romper.runs.tokens import (
    SCOPE_CREATE,
    SCOPE_READ,
    SCOPE_STEER,
    RunsTokens,
)

pytest_plugins = ["test_runs_core_e2e"]

TAILNET_HOST = "node.example.com"
HTTPS_PORT = 8445
START_TIMEOUT_SECONDS = 20.0
READER = (SCOPE_READ,)
# A path of this host's, as a message the daemon's own work raises carries
# one. No answer to a client may hold it.
HOST_PATH_MARKER = "/usr/bin/synthetic-host-program"


@dataclass
class RestService:
    """A running run service, and the local root it serves."""

    env: LocalRunsEnv
    client: httpx.Client
    tokens: RunsTokens
    socket_path: Path

    def bearer(
        self,
        name: str = "proof-client",
        *,
        scopes: tuple[str, ...] = READER,
        repos: tuple[str, ...] = ("scratch",),
    ) -> str:
        return self.tokens.add(name, scopes, repos)

    def get(
        self,
        path: str,
        bearer: str | None,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: object,
    ) -> httpx.Response:
        sent = dict(headers or {})
        if bearer is not None:
            sent["Authorization"] = f"Bearer {bearer}"
        return self.client.get(path, headers=sent, **kwargs)  # type: ignore[arg-type]

    def post(
        self,
        path: str,
        bearer: str | None,
        *,
        json: dict[str, str] | None = None,
        content: bytes | None = None,
        key: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """A write request, with the replay key where a client sends one: the
        `Idempotency-Key` header, never the body."""
        sent = dict(headers or {})
        if bearer is not None:
            sent["Authorization"] = f"Bearer {bearer}"
        if key is not None:
            sent["Idempotency-Key"] = key
        return self.client.post(path, json=json, content=content, headers=sent)

    def cli_json(self, *args: str) -> dict[str, object]:
        result = self.env.run_cli(
            "run", *args, "--local-root", str(self.env.local_root), "--json"
        )
        assert result.returncode == 0, _cli_output(result)
        payload: dict[str, object] = json.loads(result.stdout)
        return payload


@pytest.fixture
def rest_env(
    unserved_runs_env: LocalRunsEnv, run_daemon, request: pytest.FixtureRequest
) -> LocalRunsEnv:
    """A local root with two approved repositories, served by a run daemon. The
    second repository is what a cross-repository refusal is about."""
    env = unserved_runs_env
    other = env.local_root / "repos" / "other"
    _seed_scratch_repo(other, ceiling=env.local_root)
    _write_runs_config(
        env.config_path,
        {"scratch": env.scratch_repo, "other": other},
        codex_max_concurrent=getattr(request, "param", None),
    )
    daemon = run_daemon(env.local_root, env.config_path)
    assert daemon.notify == "READY=1", daemon.output()
    return env


@pytest.fixture
def rest(rest_env: LocalRunsEnv):
    """The run service on its own Unix socket, with a client that speaks to it.

    Nothing listens on a port: the socket is the only way in, which is the
    whole of the listener story this slice has.
    """
    layout = RunsLayout.local(rest_env.local_root)
    config = load_local_config(layout, rest_env.local_root, rest_env.config_path)
    tokens = RunsTokens(layout.tokens_dir)
    app = create_app(
        layout, config, tokens, tailnet_host=TAILNET_HOST, https_port=HTTPS_PORT
    )
    path = layout.http_socket
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", access_log=False, server_header=False)
    )
    try:
        path.unlink(missing_ok=True)
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(16)
        listener.setblocking(False)
        thread = threading.Thread(
            target=lambda: asyncio.run(server.serve(sockets=[listener])),
            daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while not server.started:
            assert thread.is_alive(), "the run service thread stopped before it served"
            assert time.monotonic() < deadline, "the run service did not start"
            time.sleep(0.02)
        client = httpx.Client(
            transport=httpx.HTTPTransport(uds=str(path)),
            base_url="http://localhost",
            timeout=START_TIMEOUT_SECONDS,
        )
        try:
            yield RestService(
                env=rest_env, client=client, tokens=tokens, socket_path=path
            )
        finally:
            client.close()
            # What the daemon's own shutdown does: every open stream closes
            # before the server stops, so the thread has none to wait for.
            close_open_streams()
            server.should_exit = True
            thread.join(timeout=START_TIMEOUT_SECONDS)
            assert not thread.is_alive(), "the run service did not stop"
            assert wakeup.open_streams() == 0, "a stream kept its ticket"
    finally:
        listener.close()
        path.unlink(missing_ok=True)
        layout.close()


def _other_repo_run(rest: RestService, prompt: str) -> str:
    created = rest.env.run_cli(
        "run",
        "create",
        "--repo",
        "other",
        "--agent",
        "codex",
        "--prompt",
        prompt,
        "--wait",
        "--config",
        str(rest.env.config_path),
        "--local-root",
        str(rest.env.local_root),
        "--json",
    )
    assert created.returncode == 0, _cli_output(created)
    return str(json.loads(created.stdout)["run_id"])


def test_missing_token_gets_401_and_reads_nothing(rest: RestService) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-401")["run_id"])
    bearer = rest.bearer()
    records_before = len(_read_audit_records(rest.env.audit_log)[1])
    path = f"/v1/runs/{run_id}"

    refused = {
        "no header": rest.client.get(path),
        "no scheme": rest.client.get(path, headers={"Authorization": bearer}),
        "another scheme": rest.client.get(
            path, headers={"Authorization": f"Token {bearer}"}
        ),
        "no bearer at all": rest.client.get(path, headers={"Authorization": "Bearer"}),
        "a bearer with a space": rest.client.get(
            path, headers={"Authorization": f"Bearer {bearer} extra"}
        ),
        "an unknown bearer": rest.get(path, "not-a-run-token"),
        "two headers": rest.client.get(
            path,
            headers=[
                ("authorization", f"Bearer {bearer}"),
                ("authorization", f"Bearer {bearer}"),
            ],
        ),
    }
    for how, response in refused.items():
        assert response.status_code == 401, (how, response.text)
        assert response.content == b"", how
        assert response.headers.get("WWW-Authenticate") == "Bearer", how

    # The control: the same request with the bearer reads the run.
    allowed = rest.get(path, bearer)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["run_id"] == run_id
    # A refused request asked nothing of the run, so it recorded nothing.
    assert len(_read_audit_records(rest.env.audit_log)[1]) == records_before


def test_a_revoked_token_is_refused_on_its_next_request(rest: RestService) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-REVOKE")["run_id"])
    bearer = rest.bearer()
    assert rest.get(f"/v1/runs/{run_id}", bearer).status_code == 200

    assert rest.tokens.revoke("proof-client")

    refused = rest.get(f"/v1/runs/{run_id}", bearer)
    assert refused.status_code == 401, refused.text
    assert refused.content == b""


def test_rest_and_cli_json_match(rest: RestService) -> None:
    """One run, read three ways through each surface. The objects are equal, so
    neither surface serializes anything of its own."""
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-CLI-PARITY")["run_id"])
    bearer = rest.bearer()

    shown = rest.get(f"/v1/runs/{run_id}", bearer)
    events = rest.get(f"/v1/runs/{run_id}/events", bearer)
    diff = rest.get(f"/v1/runs/{run_id}/diff", bearer)
    for response in (shown, events, diff):
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("application/json")

    assert shown.json() == rest.cli_json("show", run_id)
    assert events.json() == rest.cli_json("events", run_id)
    assert diff.json() == rest.cli_json("diff", run_id)
    assert events.json()["events"] == shown.json()["events"]


def test_events_page_takes_the_cursor_and_limit_the_cli_takes(
    rest: RestService,
) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-EVENTS-PAGE")["run_id"])
    bearer = rest.bearer()
    whole = rest.get(f"/v1/runs/{run_id}/events", bearer).json()
    assert len(whole["events"]) > 1, whole

    first = rest.get(f"/v1/runs/{run_id}/events", bearer, params={"limit": "1"}).json()
    assert first["events"] == whole["events"][:1]
    assert first["has_more"] is True
    assert first["next_cursor"] == whole["events"][0]["seq"]

    rest_of_it = rest.get(
        f"/v1/runs/{run_id}/events",
        bearer,
        params={"after_seq": str(first["next_cursor"])},
    ).json()
    assert rest_of_it["events"] == whole["events"][1:]
    assert rest_of_it["has_more"] is False

    for params, code in (
        ({"after_seq": "-1"}, "invalid_cursor"),
        ({"after_seq": "1.5"}, "invalid_cursor"),
        ({"after_seq": "99999999999999999999"}, "invalid_cursor"),
        ({"limit": "0"}, "invalid_limit"),
        ({"limit": "two"}, "invalid_limit"),
        ({"limit": "1001"}, "invalid_limit"),
        ({"unknown": "1"}, "invalid_request"),
    ):
        refused = rest.get(f"/v1/runs/{run_id}/events", bearer, params=params)
        assert refused.status_code == 400, (params, refused.text)
        assert refused.json()["error"] == code, params


def test_cross_repo_get_events_and_diff_get_403(rest: RestService) -> None:
    """A token that names one repository reaches no run of another, and cannot
    tell a run it may not read from one that does not exist."""
    foreign = _other_repo_run(rest, "SYNTHETIC-REST-CROSS-REPO")
    bearer = rest.bearer()

    for path in (
        f"/v1/runs/{foreign}",
        f"/v1/runs/{foreign}/events",
        f"/v1/runs/{foreign}/diff",
    ):
        refused = rest.get(path, bearer)
        assert refused.status_code == 403, (path, refused.text)
        assert refused.json() == {
            "error": "repo_not_allowed",
            "message": "repository is not allowed",
        }, path

    # A run that does not exist is 404, and one that exists elsewhere is 403,
    # so a caller that already holds an id can tell the two apart (5.3).
    missing = rest.get("/v1/runs/0123456789abcdef", bearer)
    assert missing.status_code == 404, missing.text
    assert missing.json()["error"] == "run_not_found"

    # An id no run could have is the request's own fault.
    invalid = rest.get("/v1/runs/not!a!run!id", bearer)
    assert invalid.status_code == 400, invalid.text
    assert invalid.json()["error"] == "invalid_run_id"

    # The control: the token's own repository is readable.
    own = str(_completed_run(rest.env, "SYNTHETIC-REST-OWN-REPO")["run_id"])
    assert rest.get(f"/v1/runs/{own}", bearer).status_code == 200


def test_a_token_without_read_reaches_no_read_route(rest: RestService) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-NO-READ")["run_id"])
    bearer = rest.bearer(scopes=(SCOPE_CREATE, SCOPE_STEER))
    for path in (
        "/v1/runs",
        f"/v1/runs/{run_id}",
        f"/v1/runs/{run_id}/events",
        f"/v1/runs/{run_id}/diff",
    ):
        refused = rest.get(path, bearer)
        assert refused.status_code == 403, (path, refused.text)
        assert refused.json()["error"] == "insufficient_scope", path


def test_list_filters_to_the_token_repos_and_refuses_a_foreign_filter(
    rest: RestService,
) -> None:
    own = str(_completed_run(rest.env, "SYNTHETIC-REST-LIST-OWN")["run_id"])
    foreign = _other_repo_run(rest, "SYNTHETIC-REST-LIST-FOREIGN")
    bearer = rest.bearer()

    listed = rest.get("/v1/runs", bearer)
    assert listed.status_code == 200, listed.text
    page = listed.json()
    assert [run["run_id"] for run in page["runs"]] == [own]
    assert page["has_more"] is False
    # A listed run is the run's own row: what `get` adds is its turns and its
    # events, and nothing else differs.
    shown = rest.get(f"/v1/runs/{own}", bearer).json()
    assert page["runs"][0] == {
        key: value for key, value in shown.items() if key not in SHOW_ONLY_FIELDS
    }

    filtered = rest.get("/v1/runs", bearer, params={"repo": "scratch"}).json()
    assert [run["run_id"] for run in filtered["runs"]] == [own]
    by_state = rest.get("/v1/runs", bearer, params={"state": "completed"}).json()
    assert [run["run_id"] for run in by_state["runs"]] == [own]
    assert rest.get("/v1/runs", bearer, params={"state": "failed"}).json()["runs"] == []

    refused = rest.get("/v1/runs", bearer, params={"repo": "other"})
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"] == "repo_not_allowed"
    # A repository the host does not have answers the same way, so the list
    # tells a caller nothing about this host's repositories.
    unknown = rest.get("/v1/runs", bearer, params={"repo": "absent"})
    assert unknown.status_code == 403, unknown.text
    assert unknown.json()["error"] == "repo_not_allowed"

    for params in ({"state": "bogus"}, {"unknown": "1"}, {"repo": "a/b"}):
        bad = rest.get("/v1/runs", bearer, params=params)
        assert bad.status_code in (400, 403), (params, bad.text)

    # A token that names both repositories sees both runs, newest first.
    both = rest.bearer("both-client", repos=("other", "scratch"))
    assert [run["run_id"] for run in rest.get("/v1/runs", both).json()["runs"]] == [
        foreign,
        own,
    ]
    assert RUNS_PAGE_LIMIT == 500


def test_bad_host_header_gets_421_and_bad_origin_gets_403(rest: RestService) -> None:
    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-HEADERS")["run_id"])
    bearer = rest.bearer()
    path = f"/v1/runs/{run_id}"

    for host in ("evil.example.com", f"{TAILNET_HOST}:9999", "localhost:8445"):
        refused = rest.get(path, bearer, headers={"Host": host})
        assert refused.status_code == 421, (host, refused.text)
        assert refused.content == b"", host

    origin_refused = rest.get(
        path, bearer, headers={"Origin": "https://evil.example.com"}
    )
    assert origin_refused.status_code == 403, origin_refused.text
    assert origin_refused.content == b""

    # The controls: the two names a tailnet client sends are accepted.
    assert (
        rest.get(
            path, bearer, headers={"Host": f"{TAILNET_HOST}:{HTTPS_PORT}"}
        ).status_code
        == 200
    )
    assert (
        rest.get(
            path,
            bearer,
            headers={"Origin": f"https://{TAILNET_HOST}:{HTTPS_PORT}"},
        ).status_code
        == 200
    )


def test_unknown_path_gets_404_with_an_empty_body(rest: RestService) -> None:
    bearer = rest.bearer()
    for path in ("/", "/v1", "/v1/nope", "/v2/runs", "/v1/runs/one/two/three"):
        missing = rest.get(path, bearer)
        assert missing.status_code == 404, (path, missing.text)
        assert missing.content == b"", path

    # A route that exists refuses another method the same way, with no body.
    wrong_method = rest.client.request(
        "DELETE", "/v1/runs", headers={"Authorization": f"Bearer {bearer}"}
    )
    assert wrong_method.status_code in (404, 405), wrong_method.text
    assert wrong_method.content == b""

    # And a path outside the app still needs a token first.
    assert rest.client.get("/v1/nope").status_code == 401


def test_a_failure_of_the_hosts_own_work_says_nothing_of_the_host(
    rest: RestService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 500 carries the code and a fixed message, and nothing else.

    The messages romper raises are written for the operator's own terminal:
    some name a path or a program of this host, and the daemon's own codes,
    which no route is supposed to answer at all, are among them. A client on
    another machine learns the code and that the host failed, and no more.
    """
    from romper.runs import RunError, operations

    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-HOST-FAILURE")["run_id"])
    bearer = rest.bearer()
    answers = []
    for code, marker in (
        ("egress_unavailable", f"{HOST_PATH_MARKER} could not answer"),
        ("run_failed", f"the worker of {HOST_PATH_MARKER} stopped"),
    ):

        def failed(
            *_args: object, _code: str = code, _text: str = marker, **_fields: object
        ) -> dict[str, object]:
            raise RunError(_code, _text)

        monkeypatch.setattr(operations, "read_run", failed)
        refused = rest.get(f"/v1/runs/{run_id}", bearer)

        assert refused.status_code == 500, refused.text
        assert HOST_PATH_MARKER not in refused.text, refused.text
        answers.append(refused.json())

    # The code says which refusal it was; the message is the same text for
    # both, because it comes from romper's own table and not from the failure.
    assert [answer["error"] for answer in answers] == [
        "egress_unavailable",
        "run_failed",
    ]
    assert answers[0]["message"] == answers[1]["message"]
    assert sorted(answers[0]) == ["error", "message"]


def test_diff_over_the_limit_gets_413_with_files_and_no_patch(
    rest: RestService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The patch bound is the operation's, not the route's: with the bound set
    below the run's own patch, the route answers 413 with the file list and no
    patch at all."""
    from romper.runs import worktree

    run_id = str(_completed_run(rest.env, "SYNTHETIC-REST-DIFF-LIMIT")["run_id"])
    bearer = rest.bearer()
    whole = rest.get(f"/v1/runs/{run_id}/diff", bearer).json()
    assert whole["patch"], whole

    monkeypatch.setattr(worktree, "MAX_DIFF_PATCH_BYTES", 1)
    refused = rest.get(f"/v1/runs/{run_id}/diff", bearer)

    assert refused.status_code == 413, refused.text
    body = refused.json()
    assert body["error"] == "diff_too_large"
    assert "patch" not in body
    assert body["files"] == whole["files"]
    assert body["run_id"] == run_id

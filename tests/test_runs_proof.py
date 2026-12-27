"""Tier 1 gate for `tests/runs_smoke.py`, the Slice 3 host driver.

The driver runs only against an installed host, so these tests hold its
parity lever, its report and its failure path with fakes. The lever reads
what the code serves, so a tool, route, command or event type added later
fails here until the driver names a step for it.
"""

import copy
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def keep_umask():
    # The driver's main sets a private umask for its whole process.
    umask = os.umask(0o022)
    os.umask(umask)
    yield
    os.umask(umask)


def test_driver_covers_every_mcp_tool_and_rest_route(monkeypatch):
    import runs_smoke

    from romper.runs import mcp_tools, server
    from romper.runs.authz import RunAction

    assert runs_smoke.surface_gaps() == []

    tools = dict(mcp_tools.TOOLS)
    tools["run_publish"] = tools.pop("run_list")
    routes = (
        *server.ROUTES,
        server.RestRoute("/runs/{run_id}/pr", "POST", RunAction.CREATE),
    )
    monkeypatch.setattr(mcp_tools, "TOOLS", tools)
    monkeypatch.setattr(server, "ROUTES", routes)

    assert set(runs_smoke.surface_gaps()) == {
        "tool run_publish has no step",
        "route POST /v1/runs/{run_id}/pr has no step",
        "tool run_list is named by the driver but not served",
    }


def test_driver_covers_every_run_subcommand_or_names_its_reason(monkeypatch):
    import argparse

    import runs_smoke

    from romper.commands import run as run_command

    assert runs_smoke.command_gaps() == []

    register = run_command.register

    def with_publish(subparsers):
        register(subparsers)
        actions = next(
            action
            for action in subparsers.choices["run"]._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        actions.add_parser("publish")

    monkeypatch.setattr(run_command, "register", with_publish)
    monkeypatch.setitem(runs_smoke.COMMAND_SKIPS, "run serve enable", " ")
    monkeypatch.setitem(runs_smoke.COMMAND_SKIPS, "run create", "also driven")
    monkeypatch.setitem(runs_smoke.COMMAND_SKIPS, "run fly", "no such command")

    assert set(runs_smoke.command_gaps()) == {
        "command run publish has no step",
        "command run serve enable is skipped with no reason",
        "command run create is both driven and skipped",
        "command run fly is named by the driver but not served",
    }


def test_report_carries_no_address_token_or_private_path(tmp_path, monkeypatch, capsys):
    import sys

    import runs_smoke

    # One secret the drive told the report about, one bearer in a header, and
    # one bare bearer it never saw: each needs its own rule to be caught. The
    # header one is malformed, as the refusal matrix sends.
    withheld = "whk-0f3a9c71e2"
    header = "malformed-Lk7" + "y" * 9
    stray = "Mq3" + "x" * 37 + "-_9"
    email = "jane.doe@example.org"
    name = "node-7.tail1234.ts.net"
    tailnet_v4 = "100.101.102.103"
    tailnet_v6 = "fd7a:115c:a1e0::1234"
    lan = "172.26.3.4"
    home = "/home/romper/.codex/auth.json"

    def drive(host, out, report):
        report.withhold(withheld)
        report.add(
            "rest create",
            runs_smoke.Verdict.PASS,
            f"POST https://{name}:8445/v1/runs with Authorization: Bearer "
            f"{header} from {tailnet_v4}; key {withheld}, token {stray}",
        )
        report.add(
            "serve",
            runs_smoke.Verdict.PASS,
            f"listeners [{tailnet_v6}]:8445 and {lan}:22, none on 127.0.0.1:8786",
        )
        report.add(
            "isolation",
            runs_smoke.Verdict.PASS,
            f"worker refused {home}, 169.254.169.254, fd00:ec2::254, "
            "100.64.0.0/10 and fd7a:115c:a1e0::/48",
        )
        report.add("diff", runs_smoke.Verdict.PASS, f"base commit by {email}")

    monkeypatch.setattr(runs_smoke, "Host", lambda *args, **kwargs: None)
    monkeypatch.setattr(runs_smoke, "drive", drive)
    out = tmp_path / "proof" / "runs"
    monkeypatch.setattr(sys, "argv", ["runs_smoke.py", "HOST", "--out", str(out)])

    assert runs_smoke.main() == 0

    result = (out / "result.txt").read_text()
    assert result == (
        "PASS rest create: POST https://TAILNET_HOST:8445/v1/runs with "
        "Authorization: Bearer [redacted] from TAILNET_HOST; key [redacted], "
        "token [redacted]\n"
        "PASS serve: listeners [TAILNET_HOST]:8445 and HOST:22, none on "
        "127.0.0.1:8786\n"
        "PASS isolation: worker refused PRIVATE_PATH, 169.254.169.254, "
        "fd00:ec2::254, 100.64.0.0/10 and fd7a:115c:a1e0::/48\n"
        "PASS diff: base commit by you@example.com\n"
    )
    assert capsys.readouterr().out == result
    for private in (withheld, header, stray, email, name, tailnet_v4, tailnet_v6):
        assert private not in result
    assert lan not in result and "/home/" not in result
    assert out.stat().st_mode & 0o777 == 0o700
    assert (out / "result.txt").stat().st_mode & 0o777 == 0o600


def test_driver_expects_every_canonical_event_type(monkeypatch):
    import runs_smoke

    from romper.runs import store

    assert runs_smoke.event_gaps() == []

    monkeypatch.setattr(
        store,
        "CANONICAL_EVENT_TYPES",
        (store.CANONICAL_EVENT_TYPES - {"usage.updated"}) | {"run.published"},
    )

    assert set(runs_smoke.event_gaps()) == {
        "event run.published has no step",
        "event usage.updated is named by the driver but not served",
    }


@pytest.mark.parametrize(
    ("error", "reason", "details"),
    [
        (
            OSError(13, "denied /home/romper/repo at 100.101.102.103"),
            "PermissionError",
            [{"type": "PermissionError", "errno": 13}],
        ),
        (
            "proof",
            "Run settled failed on TAILNET_HOST",
            [{"type": "ProofError"}],
        ),
    ],
)
def test_failure_writes_private_details_and_exits_one(
    tmp_path, monkeypatch, capsys, error, reason, details
):
    import sys

    import runs_smoke
    from mcp_smoke import ProofError

    if error == "proof":
        error = ProofError("Run settled failed on node-7.tail1234.ts.net")

    def drive(host, out, report):
        report.add("service", runs_smoke.Verdict.PASS, "romper-runs.service active")
        raise error

    monkeypatch.setattr(runs_smoke, "Host", lambda *args, **kwargs: None)
    monkeypatch.setattr(runs_smoke, "drive", drive)
    out = tmp_path / "runs"
    monkeypatch.setattr(sys, "argv", ["runs_smoke.py", "HOST", "--out", str(out)])

    assert runs_smoke.main() == 1

    result = (out / "result.txt").read_text()
    assert result == (
        "PASS service: romper-runs.service active\n"
        f"FAIL drive: stopped: {reason}; live runs proof incomplete\n"
    )
    assert capsys.readouterr().out == result
    failure = out / "failure-details.json"
    assert json.loads(failure.read_text()) == details
    assert failure.stat().st_mode & 0o777 == 0o600
    for private in ("/home/romper", "100.101.102.103", "tail1234"):
        assert private not in result + failure.read_text()


@pytest.mark.parametrize(
    ("verdicts", "code"),
    [
        (["PASS", "PASS"], 0),
        (["PASS", "BLOCKED"], 2),
        (["INCONCLUSIVE", "PASS"], 2),
        (["BLOCKED", "FAIL", "PASS"], 1),
        ([], 1),
    ],
)
def test_the_exit_code_tells_a_partial_proof_from_a_failed_one(
    tmp_path, verdicts, code
):
    """The codes are the other host proof's, so one recipe reads both."""
    import runs_smoke

    report = runs_smoke.Report()
    for verdict in verdicts:
        report.add("check", runs_smoke.Verdict[verdict], "said")

    assert report.write(tmp_path) == code


@pytest.mark.parametrize("target", [None, "HOST"])
def test_host_keeps_only_a_failed_commands_stderr_privately(
    tmp_path, monkeypatch, target
):
    import subprocess

    import runs_smoke
    from mcp_smoke import ProofError

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"bearer on stdout", b"refused")

    monkeypatch.setattr(subprocess, "run", run)
    host = runs_smoke.Host(target, evidence=tmp_path)

    with pytest.raises(ProofError):
        host.command(["sudo", "-n", "true"])

    if target is None:
        assert calls == [["sudo", "-n", "true"]]
    else:
        assert calls[0][0] == "ssh" and calls[0][-2:] == ["HOST", "sudo -n true"]
    kept = list(tmp_path.iterdir())
    assert [path.read_bytes() for path in kept] == [b"refused"]
    assert kept[0].stat().st_mode & 0o777 == 0o600


def test_the_reinstall_needs_no_second_build(tmp_path, monkeypatch):
    """The build may need the network. Once romper is off the host, the setup
    that brings it back installs the wheel the first one was made from."""
    import runs_smoke
    from mcp_smoke import ProofError

    from romper.provision import ssh

    builds = []

    def build(repo, out_dir):
        builds.append(out_dir)
        if len(builds) > 1:
            raise ssh.RemoteError("uv build failed")
        wheel = out_dir / "romper-1.whl"
        wheel.write_text("wheel")
        return wheel

    ran = []
    monkeypatch.setattr(runs_smoke.ssh, "build_wheel", build)
    monkeypatch.setattr(runs_smoke, "CHECKOUT", tmp_path)
    (tmp_path / "remote").mkdir()
    (tmp_path / "catalog").mkdir()
    (tmp_path / "romper.toml").write_text("")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    host = runs_smoke.Host(None, evidence=evidence)

    def installs(argv):
        [wheel] = Path(argv[-1]).glob("romper-*.whl")
        ran.append(wheel.read_text())
        return "setup"

    monkeypatch.setattr(host, "_checkout_command", installs)
    assert (host.setup(), host.setup()) == ("setup", "setup")
    assert ran == ["wheel", "wheel"] and len(builds) == 1

    # A first build that fails is a refusal the drive reports.
    with pytest.raises(ProofError, match="wheel"):
        runs_smoke.Host(None, evidence=evidence).setup()


# The state a fake run is in after each write.
FAKE_STATES = {
    "create": "running",
    "steer": "running",
    "message": "running",
    "resume": "running",
    "interrupt": "interrupted",
    "stop": "stopped",
}


class FakeService:
    """One transport's view of a fake run service: a run per create, whose
    state follows the last write, and a fixed answer for every read. Two
    views share one `state`, as two transports share one service."""

    def __init__(self, name, state, *, odd=None):
        self.name = name
        self.odd = odd
        self.calls = []
        self.state = state

    def call(self, step, fields):
        import runs_smoke

        self.calls.append(step)
        run_id = fields.get("run_id") or (
            f"{self.name}-{len(self.state)}" if step == "create" else "every run"
        )
        if step in FAKE_STATES:
            self.state[run_id] = FAKE_STATES[step]
        body = {
            "run_id": run_id,
            "state": self.state.get(run_id, "completed"),
            "created_at": f"{run_id}-moment",
            "turn": {"seq": 1, "state": "running"},
        }
        if step == "create":
            body["replayed"] = False
        if step == self.odd:
            body["turn"] = {"seq": 2, "state": "running"}
        return runs_smoke.Answer(201 if step == "create" else 200, body)


@pytest.mark.parametrize("odd", [None, "steer", "diff"])
def test_rest_and_mcp_results_are_compared_not_just_called(odd):
    import runs_smoke

    state = {}
    rest, mcp = FakeService("rest", state), FakeService("mcp", state, odd=odd)
    report = runs_smoke.Report()

    runs_smoke.dual_drive(rest, mcp, report)

    paired = {step.name for step in runs_smoke.STEPS if step.tools}
    assert set(rest.calls) == set(mcp.calls) == paired
    verdicts = {check.name: check.verdict for check in report.checks}
    assert set(verdicts) == {f"parity {name}" for name in paired}
    # Every call answered; only the comparison can tell the odd answer apart.
    assert verdicts == {
        f"parity {name}": runs_smoke.Verdict.FAIL
        if name == odd
        else runs_smoke.Verdict.PASS
        for name in paired
    }
    assert report.passed() is (odd is None)


def test_two_transports_that_fail_alike_do_not_agree():
    """The same error from both says nothing about the answer."""
    import runs_smoke

    failed = runs_smoke.Answer(500, {"error": "store_unavailable"})
    for same in (True, False):
        report = runs_smoke.Report()
        runs_smoke._parity(report, "diff", failed, failed, same)
        assert [c.verdict.value for c in report.checks] == ["FAIL"]


def test_transports_send_each_step_as_its_route_and_its_tool():

    import httpx
    import runs_smoke

    from romper.runs.errors import RunError, remote_body

    # The service's own refusal, so the driver reads the key it really sends.
    refusal = remote_body(RunError("repo_not_allowed", "no"))
    seen = []

    def answer(request):
        body = request.content.decode()
        seen.append(
            (
                request.method,
                request.url.path,
                request.url.query.decode(),
                request.headers.get("idempotency-key"),
                body,
            )
        )
        if request.url.path == "/mcp":
            call = json.loads(body)["params"]
            text = json.dumps(refusal)
            refused = call["name"] == "run_get"
            result = {"content": [{"type": "text", "text": text if refused else "{}"}]}
            return httpx.Response(200, json={"result": result | {"isError": refused}})
        if request.url.path.endswith("/artifacts/a1"):
            return httpx.Response(200, content=b"mp4 bytes")
        status = 200 if request.headers.get("idempotency-key") else 201
        return httpx.Response(status, json={"run_id": "r1"})

    http = httpx.Client(base_url="https://node", transport=httpx.MockTransport(answer))
    calls = set()
    rest = runs_smoke.Rest(http, "Bearer token", calls)
    mcp = runs_smoke.Mcp(http, "Bearer token", calls)

    assert rest.call(
        "create", {"repo": "scratch", "agent": "codex", "prompt": "p"}
    ) == (runs_smoke.Answer(201, {"run_id": "r1", "replayed": False}))
    replay = rest.call(
        "create", {"repo": "s", "agent": "a", "prompt": "p", "idempotency_key": "k1"}
    )
    assert replay.body["replayed"] is True
    rest.call("steer", {"run_id": "r1", "prompt": "q"})
    rest.call("interrupt", {"run_id": "r1"})
    rest.call("events", {"run_id": "r1", "after_seq": 3, "limit": 2})
    fetched = rest.route(
        "GET /v1/runs/{run_id}/artifacts/{artifact_id}",
        {"run_id": "r1", "artifact_id": "a1"},
    )
    assert fetched.body["bytes"] == 9 and len(fetched.body["sha256"]) == 64
    refused = mcp.call("get", {"run_id": "r1"})
    assert refused == runs_smoke.Answer(403, refusal)
    assert runs_smoke._said(refused) == "403 repo_not_allowed"
    assert calls == {
        "POST /v1/runs",
        "POST /v1/runs/{run_id}/messages",
        "POST /v1/runs/{run_id}/interrupt",
        "GET /v1/runs/{run_id}/events",
        "GET /v1/runs/{run_id}/artifacts/{artifact_id}",
        "run_get",
    }

    assert seen[0][:2] == ("POST", "/v1/runs") and seen[1][3] == "k1"
    assert "idempotency_key" not in seen[1][4]
    assert seen[2][1] == "/v1/runs/r1/messages"
    assert json.loads(seen[2][4]) == {"delivery": "steer", "prompt": "q"}
    assert seen[3][1:] == ("/v1/runs/r1/interrupt", "", None, "")
    assert seen[4][1:3] == ("/v1/runs/r1/events", "after_seq=3&limit=2")
    assert json.loads(seen[6][4])["params"] == {
        "name": "run_get",
        "arguments": {"run_id": "r1"},
    }


def _events(*seqs):
    return [{"seq": seq, "type": "message.assistant", "payload": {}} for seq in seqs]


@pytest.mark.parametrize(
    ("stream", "flaw"),
    [
        ((1, 2, 4), "gap at seq 4"),
        ((1, 2, 2, 3), "repeat at seq 2"),
        ((1, 3, 2), "reorder at seq 2"),
    ],
)
def test_event_join_rejects_a_gap_a_repeat_and_a_reorder(stream, flaw):
    import runs_smoke
    from mcp_smoke import ProofError

    whole = _events(*range(1, max(stream) + 1))

    # The page and the command agree on every seq; only the stream is flawed.
    with pytest.raises(ProofError, match=f"^stream: {flaw}$"):
        runs_smoke.join_events(
            {"page": whole, "stream": _events(*stream), "cli": whole}
        )


def test_event_join_holds_every_source_to_the_same_events():
    import runs_smoke
    from mcp_smoke import ProofError

    whole = _events(1, 2, 3)
    assert runs_smoke.join_events({"page": whole, "stream": list(whole)}) == whole
    other = [*whole[:2], {**whole[2], "type": "run.finished"}]
    with pytest.raises(ProofError, match="^page and stream disagree$"):
        runs_smoke.join_events({"page": whole, "stream": other})


def test_stream_frames_skip_comments_and_keep_the_end_frame():
    import runs_smoke

    from romper.runs import sse

    event = {"seq": 7, "type": "run.started", "payload": {}}
    raw = (
        sse.event_frame(event)
        + sse.keepalive_frame()
        + sse.end_frame({"reason": "run_settled", "final_seq": 7})
    ).decode()

    assert list(runs_smoke.frames(raw.split("\n"))) == [
        runs_smoke.Frame(7, "run.started", event),
        runs_smoke.Frame(None, "end", {"reason": "run_settled", "final_seq": 7}),
    ]


class FakeLimitedService:
    """A run service that holds `limit` runs running and queues the rest."""

    def __init__(self, limit, blocked_by):
        self.limit = limit
        self.blocked_by = blocked_by
        self.runs = []
        self.stopped = []
        self.command_line = False

    def by_command(self):
        """The same service as `run show` answers for it, which alone says
        what a queued run waits for."""
        view = copy.copy(self)
        view.command_line = True
        return view

    def call(self, step, fields):
        import runs_smoke

        if step == "create":
            self.runs.append(f"r{len(self.runs)}")
            return runs_smoke.Answer(201, {"run_id": self.runs[-1], "state": "queued"})
        if step == "stop":
            self.stopped.append(fields["run_id"])
            return runs_smoke.Answer(200, {"run_id": fields["run_id"]})
        index = self.runs.index(fields["run_id"])
        run = {
            "run_id": fields["run_id"],
            "state": "running",
            "worktree": f"/w/{index}",
        }
        if index >= self.limit:
            run |= {"state": "queued", "worktree": None}
            if self.command_line:
                run["queue"] = {
                    "position": index - self.limit,
                    "blocked_by": self.blocked_by,
                }
        return runs_smoke.Answer(200, run)


class FakeHost:
    def __init__(self, limits):
        self.limits = limits
        self.commands = []

    def python(self, source, *args):

        return json.dumps(self.limits).encode()

    def command(self, argv):
        self.commands.append(argv)
        return b"active\n"


@pytest.mark.parametrize(
    ("configured", "agent", "burst", "blocked_by"),
    [(2, 8, 3, "global_limit"), (3, 8, 4, "global_limit"), (4, 2, 3, "agent_limit")],
)
def test_concurrency_phase_reads_the_limit_from_the_host_config_not_a_constant(
    configured, agent, burst, blocked_by
):
    import runs_smoke

    service = FakeLimitedService(min(configured, agent), blocked_by)
    host = FakeHost({"max_concurrent": configured, "agent_max_concurrent": agent})
    report = runs_smoke.Report()

    runs_smoke.concurrency_phase(service, service.by_command(), host, report)

    assert len(service.runs) == burst
    assert sorted(service.stopped) == sorted(service.runs)
    assert report.checks and report.passed(), report.text()


def test_a_burst_with_nothing_running_isolates_nothing(monkeypatch):
    import runs_smoke

    monkeypatch.setattr(runs_smoke, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(runs_smoke.time, "sleep", lambda seconds: None)
    service = FakeLimitedService(0, "agent_limit")
    host = FakeHost({"max_concurrent": 2, "agent_max_concurrent": 2})
    report = runs_smoke.Report()

    runs_smoke.concurrency_phase(service, service.by_command(), host, report)

    said = {check.name: check.verdict.value for check in report.checks}
    assert said == {"concurrency burst": "FAIL", "concurrency isolation": "FAIL"}


@pytest.mark.parametrize("phase", ["concurrency", "restart"])
def test_a_host_that_runs_one_at_a_time_proves_nothing_about_two(phase):
    """Both phases need two runs side by side. The default is one per agent,
    so a host left at it lacks something the proof needs."""
    import runs_smoke

    service = FakeLimitedService(1, "agent_limit")
    host = FakeHost({"max_concurrent": 2, "agent_max_concurrent": 1})
    report = runs_smoke.Report()

    if phase == "concurrency":
        runs_smoke.concurrency_phase(service, service.by_command(), host, report)
    else:
        runs_smoke.restart_phase(service, host, report)

    assert [c.verdict for c in report.checks] == [runs_smoke.Verdict.BLOCKED]
    assert "1 at once" in report.text()
    assert service.runs == [] and host.commands == []


class Answering:
    """A transport that answers every call and every route with one answer."""

    def __init__(self, status, body=None):
        self.status = status
        self.body = {} if body is None else body

    def call(self, step, fields):
        import runs_smoke

        return runs_smoke.Answer(self.status, self.body)

    def route(self, route, fields):
        return self.call(route, fields)


class AttemptingHost:
    """A host on which every command exits `code` and prints `said`."""

    def __init__(self, code, said=b""):
        self.code = code
        self.said = said

    def attempt(self, argv):
        return self.code, self.said


def _auth_case(runs_smoke):
    both = (Answering(200), Answering(200))
    probes = runs_smoke.auth_probes(both, {"revoked": both}, "r1")
    return probes, "rest revoked"


def _scope_case(runs_smoke):
    def token(*scopes):
        return runs_smoke.Token(
            frozenset(scopes), frozenset({"scratch"}), Answering(200), Answering(200)
        )

    tokens = {"reader": token("runs:read"), "publisher": token("runs:publish")}
    probes = runs_smoke.scope_probes(tokens, {"run_id": "r1", "repo": "scratch"})
    return probes, "publisher rest get"


def test_scope_matrix_names_a_repository_only_where_the_request_does():
    """Which agents the host has is no fact about a repository, so a token
    for another one may read it. The matrix refuses that token a run of this
    repository, and must not expect the same refusal of `agents_list`."""
    import runs_smoke

    remote = Answering(200)
    reader = runs_smoke.Token(
        frozenset({"runs:read"}), frozenset({"other"}), remote, remote
    )

    probes = runs_smoke.scope_probes(
        {"other": reader}, {"run_id": "r1", "repo": "scratch"}
    )

    asked = {probe.name for probe in probes}
    assert "other rest get" in asked and "other rest list" in asked
    assert not any(name.endswith(" agents") for name in asked)


def _artifact_case(runs_smoke):
    owner = Answering(200, {"sha256": "ab", "bytes": 3})
    probes = runs_smoke.artifact_probes(
        {"owner": owner, "other repo": owner, "no token": Answering(401)},
        AttemptingHost(1),
        {"run_id": "r1", "artifact_id": "a1", "sha256": "ab"},
    )
    return probes, "other repo"


@pytest.mark.parametrize("case", [_auth_case, _scope_case, _artifact_case])
def test_denial_probe_fails_when_the_target_is_reachable(case):
    import runs_smoke

    probes, reached = case(runs_smoke)
    family = probes[0].family
    report = runs_smoke.Report()

    runs_smoke.judge(report, family, probes)

    verdicts = {check.name: check.verdict for check in report.checks}
    assert verdicts[f"{family} {reached}"] is runs_smoke.Verdict.FAIL


@pytest.mark.parametrize(
    ("tried", "verdict"),
    [
        ("closed", "PASS"),
        ("open", "FAIL"),
        ("gone", "FAIL"),
        ("no ls", "FAIL"),
        # `sudo` and `runuser` never got as far as the look itself.
        ("not run", "FAIL"),
        # It ran as somebody else.
        ("as root", "FAIL"),
    ],
)
@pytest.mark.skipif(
    os.geteuid() == 0 or sys.platform != "linux",
    reason="root reads a closed folder, and another ls words a refusal its own way",
)
def test_only_the_run_account_itself_can_say_it_was_refused(
    tmp_path, monkeypatch, tried, verdict
):
    """The shell runs for real, on a folder this account may or may not read."""
    import runs_smoke

    account = pwd.getpwuid(os.geteuid()).pw_name
    monkeypatch.setattr(runs_smoke, "RUN_ACCOUNT", account)
    monkeypatch.setattr(runs_smoke, "RUNS_DIR", tmp_path)
    held = tmp_path / "r1" / "artifacts"
    if tried != "gone":
        held.mkdir(parents=True)
        held.chmod(0o755 if tried == "open" else 0)

    class Host:
        def attempt(self, argv):
            assert argv[:2] == ["sudo", "-n"]
            if "runuser" not in argv:
                return 0, b"root reads\n"
            if tried == "not run":
                return 1, b""
            if tried == "as root":
                said = f"root ls: cannot open directory '{held}': Permission denied"
                return 0, said.encode()
            shell, flag, script, *rest = argv[argv.index("--") + 1 :]
            if tried == "no ls":
                script = (
                    f"ls() {{ echo 'sh: ls: Permission denied' >&2; false; }}; {script}"
                )
            done = subprocess.run(
                [shell, flag, script, *rest], capture_output=True, check=False
            )
            return done.returncode, done.stdout

    owner = Answering(200, {"sha256": "ab", "bytes": 3})
    probes = runs_smoke.artifact_probes(
        {"owner": owner, "other repo": Answering(403), "no token": Answering(401)},
        Host(),
        {"run_id": "r1", "artifact_id": "a1", "sha256": "ab"},
    )
    report = runs_smoke.Report()

    runs_smoke.judge(report, "artifact", probes)
    if tried != "gone":
        held.chmod(0o700)

    verdicts = {check.name: check.verdict.value for check in report.checks}
    assert verdicts["artifact root reads"] == "PASS"
    assert verdicts["artifact run account reads"] == verdict


# What `run agents` answers while the drive's agent is on romper's own fixture.
FIXTURE_AGENTS = {"agents": [{"agent": "codex", "worker": "fixture"}]}


class CommandHost:
    """A host whose `romper run` commands answer what `answers` names by the
    command's own words, and whose every other command succeeds."""

    def __init__(self, answers=None, *, failing=()):
        self.answers = answers or {}
        self.failing = set(failing)
        self.calls = set()
        self.attempts = []

    def cli(self, *args):
        return self.answers[" ".join(args)]

    def command(self, argv):

        self.attempts.append(argv)
        return json.dumps(self.answers[" ".join(argv[2:])]).encode()

    def attempt(self, argv):
        self.attempts.append(argv)
        return (3 if self.failing & set(argv) else 0), b""


def test_the_command_transport_answers_in_the_shape_of_the_other_two():

    import runs_smoke

    from romper.runs.errors import RunError, error_body

    asked = []

    class Host:
        def attempt(self, argv):
            asked.append(argv)
            if "steer" in argv:
                refusal = error_body(RunError("steer_unavailable", "no"))
                return 1, json.dumps(refusal).encode()
            return 0, b'{"run_id": "r1"}'

    cli = runs_smoke.Cli(Host())

    assert cli.call("create", {"repo": "gate", "agent": "codex", "prompt": "a b"}) == (
        runs_smoke.Answer(200, {"run_id": "r1"})
    )
    assert cli.call("events", {"run_id": "r1", "after_seq": 3, "limit": 2}).ok
    assert cli.call("create", {"repo": "gate", "gui": True}).ok
    refused = cli.call("steer", {"run_id": "r1", "prompt": "p"})
    assert runs_smoke._said(refused) == "409 steer_unavailable"

    run = ["sudo", "-n", runs_smoke.ROMPER, "run"]
    assert asked == [
        [*run, "create", "--repo", "gate", "--agent", "codex"]
        + ["--prompt", "a b", "--json"],
        [*run, "events", "r1", "--after-seq", "3", "--limit", "2", "--json"],
        [*run, "create", "--repo", "gate", "--gui", "--json"],
        [*run, "steer", "r1", "--prompt", "p", "--json"],
    ]


def test_a_host_command_counts_as_the_run_command_it_makes(tmp_path, monkeypatch):
    import runs_smoke

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    monkeypatch.setattr(subprocess, "run", run)
    host = runs_smoke.Host(None, evidence=tmp_path)

    host.cli("run", "webhook", "status")
    host.attempt(["sudo", "-n", runs_smoke.ROMPER, "run", "token", "revoke", "n"])
    host.command(["sudo", "-n", "systemctl", "restart", "romper-runs.service"])
    runs_smoke.mint(host, "n", frozenset({"runs:read"}), "gate")

    assert host.calls == {"run webhook status", "run token revoke", "run token add"}


def test_the_drive_names_each_surface_it_declared_and_never_called():
    """A step in the table is a claim that the drive makes the call, so what
    was never called is said by name and leaves the proof partial."""
    import runs_smoke

    every = {
        name
        for step in runs_smoke.STEPS
        for name in (*step.tools, *step.routes, *step.commands, *step.events)
    }
    assert runs_smoke.uncalled(every) == []
    assert runs_smoke.uncalled(every - {"run steer", "artifact.created"}) == [
        "artifact.created",
        "run steer",
    ]
    for calls, verdict in ((every, "PASS"), (every - {"run steer"}, "INCONCLUSIVE")):
        report = runs_smoke.Report()
        runs_smoke.coverage(calls, report)
        assert [c.verdict for c in report.checks] == [runs_smoke.Verdict[verdict]]
    assert "run steer" in report.text()


@pytest.mark.parametrize("odd", [None, "steer", "diff", "list"])
def test_the_cli_phase_makes_every_write_and_compares_every_read(odd):
    import runs_smoke

    class Service(FakeService):
        def call(self, step, fields):
            answer = super().call(step, fields)
            if step == "list":
                cut = step == self.odd and self.name == "cli"
                runs = [{"run_id": answer.body["run_id"]}]
                said = {"runs": runs, "has_more": cut}
                return runs_smoke.Answer(200, said)
            if step == self.odd == "steer":
                return runs_smoke.Answer(409, {"error": "steer_rejected"})
            return answer

    state = {}
    cli, rest = Service("cli", state, odd=odd), Service("rest", state)
    report = runs_smoke.Report()

    runs_smoke.cli_phase(cli, rest, report)

    writes = {move.step for move in runs_smoke.LIFECYCLE}
    assert set(cli.calls) == writes | set(runs_smoke.READS)
    verdicts = {check.name: check.verdict.value for check in report.checks}
    assert verdicts == {
        f"cli {name}": "FAIL" if name == odd else "PASS"
        for name in writes | set(runs_smoke.READS)
    }


@pytest.mark.parametrize(
    ("served", "failing", "verdicts"),
    [
        ({"published": True, "endpoint": "https://node:8445"}, (), ["PASS", "PASS"]),
        ({"published": True, "endpoint": "https://other:8445"}, (), ["PASS", "FAIL"]),
        ({"published": False}, (), ["PASS", "FAIL"]),
        (
            {"published": True, "endpoint": "https://node:8445"},
            ("romper-runs.service",),
            ["FAIL", "PASS"],
        ),
    ],
)
def test_the_service_phase_holds_the_published_address_to_the_one_it_calls(
    served, failing, verdicts
):
    import runs_smoke

    host = CommandHost({"run serve status": served}, failing=failing)
    report = runs_smoke.Report()

    runs_smoke.service_phase(host, "https://node:8445", report)

    assert [check.verdict.value for check in report.checks] == verdicts


@pytest.mark.parametrize(
    ("listed", "verdict"), [("account", "PASS"), ("absent", "FAIL")]
)
def test_the_credential_status_agrees_with_the_agent_list(listed, verdict):
    import runs_smoke

    said = {"agent": "codex", "credential": "account"}
    host = CommandHost({"run credential status codex": said})
    rest = Answering(200, {"agents": [{"agent": "codex", "credential": listed}]})
    report = runs_smoke.Report()

    runs_smoke.credential_phase(host, rest, report)

    assert [check.verdict.value for check in report.checks] == [verdict]


@pytest.mark.parametrize(
    ("loaded", "verdict"), [("a" * 64, "PASS"), ("b" * 64, "FAIL")]
)
def test_the_isolation_phase_compares_the_plan_with_the_loaded_firewall(
    loaded, verdict
):
    import runs_smoke

    from romper.runs import egress

    table = {"comment": f"{egress.DIGEST_MARKER}{loaded}"}
    host = CommandHost(
        {
            f"{runs_smoke.ROMPER} run egress-plan": {"digest": "a" * 64},
            "nft -j list table inet romper": {
                "nftables": [{"metainfo": {}}, {"table": table}]
            },
        }
    )
    report = runs_smoke.Report()

    runs_smoke.isolation_phase(host, report)

    assert [check.verdict.value for check in report.checks] == [verdict]


@pytest.mark.parametrize(
    ("status", "sent", "verdict"),
    [
        ({}, {"delivered": 3}, "PASS"),
        # The last event of a run is swept later than its first ones.
        ({}, {"delivered": 2}, "FAIL"),
        ({}, {"delivered": 2, "failed": 1}, "FAIL"),
        ({}, {"delivered": 2, "pending": 1}, "FAIL"),
        ({}, {}, "FAIL"),
        ({"configured": False}, {}, "BLOCKED"),
        ({"signed": False}, {}, "BLOCKED"),
    ],
)
def test_the_webhook_phase_needs_a_receiver_and_then_a_delivery(
    monkeypatch, status, sent, verdict
):
    """With no receiver or no key nothing can be delivered, which is a thing
    the host lacks and no failure. With both, the drive's own runs must have
    been delivered, and none of them may have failed or still wait."""
    import runs_smoke

    monkeypatch.setattr(runs_smoke, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(runs_smoke.time, "sleep", lambda seconds: None)
    host = CommandHost(
        {
            "run webhook status": {"configured": True, "signed": True}
            | {"events": ["run.finished"]}
            | status
        }
    )
    said = {"last": 9, "live": 0, "sent": sent, "due": 3}
    host.python = lambda source, *args: json.dumps(said).encode()
    report = runs_smoke.Report()

    runs_smoke.webhook_phase(host, 7, report)

    assert [check.verdict.value for check in report.checks] == [verdict]


def test_the_webhook_phase_waits_for_the_events_a_live_run_still_owes(monkeypatch):
    """A stop is answered before the run settles, so what is due grows."""
    import runs_smoke

    monkeypatch.setattr(runs_smoke.time, "sleep", lambda seconds: None)
    host = CommandHost(
        {"run webhook status": {"configured": True, "signed": True, "events": []}}
    )
    stands = [
        {"last": 9, "live": 1, "sent": {"delivered": 2}, "due": 2},
        {"last": 9, "live": 0, "sent": {"delivered": 2}, "due": 3},
        {"last": 9, "live": 0, "sent": {"delivered": 2, "failed": 1}, "due": 3},
    ]
    host.python = lambda source, *args: json.dumps(stands.pop(0)).encode()
    report = runs_smoke.Report()

    runs_smoke.webhook_phase(host, 7, report)

    assert [check.verdict.value for check in report.checks] == ["FAIL"]
    assert stands == []


def test_only_deliveries_of_the_drives_own_runs_are_counted(tmp_path):
    """An older run's delivery may arrive while the drive runs."""
    import sqlite3

    import runs_smoke
    from test_runs_transitions import AT, _create, _store

    layout, runs = _store(tmp_path)

    def deliver(run_id, state):
        with sqlite3.connect(layout.database) as conn:
            conn.execute(
                "INSERT INTO webhook_outbox (delivery, run_id, seq, type, state,"
                " created_at) VALUES (?, ?, 1, 'run.finished', ?, ?)",
                (run_id, run_id, state, AT),
            )

    def read(last):
        done = _said_by(runs_smoke.DELIVERIES, layout.database, last, "run.queued")
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    assert read(0) == {"last": 0, "live": 0, "sent": {}, "due": 0}
    _create(runs, layout, "older")
    start = read(0)["last"]
    deliver("older", "delivered")
    assert read(start) == {"last": start, "live": 0, "sent": {}, "due": 0}
    _create(runs, layout, "ours")
    deliver("ours", "delivered")
    ours = {"last": start + 1, "live": 1, "sent": {"delivered": 1}, "due": 1}
    assert read(start) == ours
    with sqlite3.connect(layout.database) as conn:
        conn.execute("UPDATE runs SET state = 'stopped'")
    assert read(start) == ours | {"live": 0}


@pytest.mark.parametrize(
    ("replay", "verdict"),
    [
        ({"run_id": "r1", "state": "running", "replayed": True}, "PASS"),
        ({"run_id": "r1", "state": "queued", "replayed": False}, "FAIL"),
        ({"run_id": "r2", "state": "queued", "replayed": True}, "FAIL"),
    ],
)
def test_a_replay_names_the_first_run_wherever_that_run_has_got_to(
    monkeypatch, replay, verdict
):
    """The run goes on between the two requests, so its state may differ."""
    import runs_smoke

    monkeypatch.setattr(runs_smoke, "one_worker", lambda *args: None)
    monkeypatch.setattr(runs_smoke, "journal_end", lambda host: "s=1", raising=False)
    first = {"run_id": "r1", "state": "queued", "replayed": False}
    answers = [
        runs_smoke.Answer(201, first),
        runs_smoke.Answer(200, replay),
        runs_smoke.Answer(409, {"error": "idempotency_conflict"}),
        runs_smoke.Answer(200, first),
    ]

    asked = []

    class Service:
        def call(self, step, fields):
            asked.append(fields.get("prompt"))
            return answers.pop(0)

    report = runs_smoke.Report()
    runs_smoke.idempotency_phase(Service(), CommandHost(), report)

    assert [check.verdict.value for check in report.checks] == [verdict, "PASS"]
    # The prompt is this key's alone, so a run it made can be told by it.
    assert asked[0] == asked[1] != asked[2] and asked[0] != runs_smoke.PROMPT


@pytest.mark.parametrize(
    ("started", "verdict"),
    [
        (("r1-1",), "PASS"),
        # The key made a second run, which asks the same.
        (("r1-1", "r2-1"), "FAIL"),
        # Other runs, of this repository and of one this token may not read. A
        # create whose answer was lost may start its run at any time.
        (("other-1", "r1-1", "hidden-1"), "PASS"),
        # A run the service cannot read may be the second one.
        (("r1-1", "unread-1"), None),
        # A second worker of the same run, and a second launch of the same turn.
        (("r1-1", "r1-2"), "FAIL"),
        (("r1-1", "r1-1"), "FAIL"),
        ((), "FAIL"),
    ],
)
def test_a_replayed_key_starts_one_worker(started, verdict):
    """Two answers that name one run say nothing of what was started. The
    host's journal does, also of a worker that is done."""
    import runs_smoke

    class Host:
        def attempt(self, argv):
            assert argv[:3] == ["sudo", "-n", "journalctl"]
            if "--sync" in argv:
                return 0, b""
            if "--show-cursor" in argv:
                return 0, b"-- cursor: s=1;i=2\n"
            assert "--after-cursor=s=1;i=2" in argv
            unit_started = "39f53479d3a045ac8e11786248231fbf"
            lines = [{"UNIT": "romper-run-r1-1.scope", "MESSAGE_ID": "resources"}]
            lines += [
                {"UNIT": f"romper-run-{one}.scope", "MESSAGE_ID": unit_started}
                for one in started
            ]
            return 0, "".join(json.dumps(line) + "\n" for line in lines).encode()

    class Service:
        def call(self, step, fields):
            assert step == "get"
            if fields["run_id"] == "hidden":
                return runs_smoke.Answer(403, {"error": "repo_not_allowed"})
            if fields["run_id"] == "unread":
                return runs_smoke.Answer(503, {"error": "store_unavailable"})
            asked = "other" if fields["run_id"] == "other" else "this key's prompt"
            turns = [{"prompt": {"sha256": asked}}]
            return runs_smoke.Answer(200, {"state": "running", "turns": turns})

    host = Host()
    report = runs_smoke.Report()

    since = runs_smoke.journal_end(host)
    if verdict is None:
        with pytest.raises(runs_smoke.ProofError):
            runs_smoke.one_worker(Service(), host, "r1", since, report)
        return
    runs_smoke.one_worker(Service(), host, "r1", since, report)

    assert [check.verdict.value for check in report.checks] == [verdict]


def test_a_replay_that_gets_no_answer_leaves_no_run_behind(monkeypatch):
    import httpx
    import runs_smoke

    asked = []

    class Service:
        def call(self, step, fields):
            asked.append(step)
            if asked.count("create") == 2 and step == "create":
                raise httpx.ReadTimeout("no answer")
            first = {"run_id": "r1", "state": "queued", "replayed": False}
            return runs_smoke.Answer(201, first)

    monkeypatch.setattr(runs_smoke, "journal_end", lambda host: "s=1", raising=False)
    with pytest.raises(httpx.ReadTimeout):
        runs_smoke.idempotency_phase(Service(), CommandHost(), runs_smoke.Report())

    assert asked == ["create", "create", "stop"]


@pytest.mark.parametrize("target", [None, "HOST"])
def test_the_way_back_is_a_command_that_works_on_that_host(
    tmp_path, monkeypatch, target
):
    """A host that verifies itself has no SSH to itself, so `./setup` cannot
    bring romper back there. The drive's own setup can, and does only that."""
    import runs_smoke

    way = runs_smoke.Host(target, evidence=tmp_path).way_back
    if target:
        assert "./setup HOST" in way
        return
    [command] = re.findall(r"`uv run --locked python (.*?) --out", way)
    ran = []
    monkeypatch.setattr(runs_smoke.Host, "setup", lambda self: ran.append(1) or "ok")
    monkeypatch.setattr(runs_smoke, "drive", lambda *args: pytest.fail("drove"))
    out = str(tmp_path / "back")
    monkeypatch.setattr(sys, "argv", [*command.split(), "--out", out])

    assert runs_smoke.main() == 0
    assert ran == [1]


def test_each_drive_writes_into_a_directory_of_its_own(tmp_path, monkeypatch, capsys):
    """An old directory holds an old verdict, and may hold a link."""
    import runs_smoke

    monkeypatch.setattr(runs_smoke, "Host", lambda *args, **kwargs: None)
    monkeypatch.setattr(runs_smoke, "drive", lambda *args: pytest.fail("ran"))
    argv = ["runs_smoke.py", "--local", "--out", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as stopped:
        runs_smoke.main()

    assert stopped.value.code == 2 and "--out" in capsys.readouterr().err


class FakeGuiService:
    """A run service with or without `[runs.gui]`, whose released run leaves
    one recording."""

    def __init__(self, *, enabled=True, state="complete"):
        self.enabled = enabled
        self.state = state
        self.gui = None
        self.calls = []

    def call(self, step, fields):
        import runs_smoke

        self.calls.append(step)
        if step == "create":
            self.gui = fields.get("gui")
            if not self.enabled:
                return runs_smoke.Answer(409, {"error": "gui_unavailable"})
            return runs_smoke.Answer(201, {"run_id": "r1"})
        if step == "events":
            events = [{"seq": 1, "type": "artifact.created"}]
            return runs_smoke.Answer(200, {"events": events, "has_more": False})
        if step == "artifacts":
            entry = {"run_id": "r1", "artifact_id": "a1", "sha256": "ab"}
            return runs_smoke.Answer(
                200, {"artifacts": [entry | {"state": self.state}]}
            )
        state = "completed" if self.calls.count("get") > 1 else "running"
        return runs_smoke.Answer(200, {"run_id": "r1", "state": state})

    def route(self, route, fields):
        import runs_smoke

        return runs_smoke.Answer(200, {"sha256": "ab", "bytes": 3})


@pytest.mark.parametrize(
    ("service", "verdict"),
    [({}, "PASS"), ({"state": "failed"}, "FAIL"), ({"enabled": False}, "BLOCKED")],
)
def test_the_recording_phase_fetches_the_file_a_gui_run_left(
    monkeypatch, service, verdict
):
    import runs_smoke

    monkeypatch.setattr(runs_smoke.time, "sleep", lambda seconds: None)
    cli = FakeGuiService(**service)
    rest = FakeGuiService(**service)
    fetchers = {"owner": rest, "other repo": Answering(403), "no token": Answering(401)}

    class Host(CommandHost):
        def attempt(self, argv):
            super().attempt(argv)
            if "runuser" not in argv:
                return 0, b"root reads"
            said = f"ls: cannot open directory '{argv[-1]}': Permission denied"
            return 0, f"romper-run {said}".encode()

    host = Host()
    host.command = lambda argv: host.attempts.append(argv) or b""
    report = runs_smoke.Report()

    runs_smoke.recording_phase(cli, fetchers, host, report)

    # Only `run create` takes a screen: the routes and the tools have no field
    # for it.
    assert cli.gui is True and "create" not in rest.calls
    verdicts = {check.name: check.verdict.value for check in report.checks}
    assert verdicts["recording"] == verdict
    assert ("artifact owner" in verdicts) is (verdict == "PASS")
    assert ("artifact.created" in host.calls) is (verdict != "BLOCKED")
    # The run held at the gate until the drive let it go, as the run account.
    released = [argv for argv in host.attempts if "touch" in argv]
    assert len(released) == (0 if verdict == "BLOCKED" else 1)
    for argv in released:
        assert argv[:6] == ["sudo", "-n", "runuser", "-u", "romper-run", "--"]
        assert argv[-1].endswith("/r1/worktree/fixture-release.txt")
    if verdict == "PASS":
        assert report.passed(), report.text()


# The turns of a run whose worker a stop of the service ended.
STOPPED_TURNS = [{"seq": 1, "state": "interrupted", "reason": "daemon_restart"}]


class FakeRestartHost:
    """A host whose service restart kills the unrelated scope unless it
    survives, and whose run scopes are gone after the restart."""

    def __init__(self, *, started, survives):
        self.calls = set()
        self.started = started
        self.survives = survives
        self.unrelated = False
        self.restarted = False
        self.attempts = []
        self.released = []

    def cli(self, *args):
        assert args[:3] == ("run", "list", "--state")
        held = range(2) if args[3] == "running" else ()
        return {"runs": [{"run_id": f"r{n}", "state": "running"} for n in held]}

    def command(self, argv):
        self.released.append(argv[-1].split("/")[-3])
        return b""

    def python(self, source, *args):
        return b'{"max_concurrent": 2, "agent_max_concurrent": 2}'

    def attempt(self, argv):
        self.attempts.append(argv)
        if "systemd-run" in argv[-1]:
            # The scope outlives the command that starts it, so one holding
            # this command's output open would never let it return.
            assert argv[-1].endswith(" </dev/null >/dev/null 2>&1")
            self.unrelated = self.started
        elif "restart" in argv:
            self.restarted = True
            self.unrelated = self.unrelated and self.survives
        elif argv[-2:-1] == ["is-active"] and "unrelated" in argv[-1]:
            return (0 if self.unrelated else 3), b""
        elif argv[-2:-1] == ["is-active"] and argv[-1].startswith("romper-run-"):
            return (3 if self.restarted else 0), b""
        elif "stop" in argv:
            self.unrelated = False
        return 0, b""


class FakeRestartService:
    def __init__(self, host):
        self.host = host
        self.runs = []
        self.resumed = []
        self.calls = []

    def call(self, step, fields):
        import runs_smoke

        self.calls.append(step)
        if step == "create":
            self.runs.append(f"r{len(self.runs)}")
            return runs_smoke.Answer(201, {"run_id": self.runs[-1], "state": "queued"})
        run = {"run_id": fields["run_id"], "state": "running"}
        if step == "resume":
            self.resumed.append(fields["run_id"])
        if fields["run_id"] in self.host.released:
            run |= {"state": "completed", "snapshot_status": "verified"}
        elif fields["run_id"] in self.resumed:
            pass
        elif step == "get" and self.host.restarted:
            run |= {
                "state": "interrupted",
                "resumable": True,
                "snapshot_status": "verified",
                "turns": STOPPED_TURNS,
            }
        return runs_smoke.Answer(200, run)


@pytest.mark.parametrize(
    ("started", "survives", "verdict"),
    [(True, True, "PASS"), (True, False, "FAIL"), (False, False, "INCONCLUSIVE")],
)
def test_restart_phase_requires_an_unrelated_scope_to_survive(
    started, survives, verdict
):
    import runs_smoke

    host = FakeRestartHost(started=started, survives=survives)
    service = FakeRestartService(host)
    report = runs_smoke.Report()

    runs_smoke.restart_phase(service, host, report)

    verdicts = {check.name: check.verdict for check in report.checks}
    assert verdicts["restart unrelated scope"] is runs_smoke.Verdict[verdict]
    assert report.passed() is (verdict == "PASS"), report.text()
    assert service.calls.count("resume") == 2 and not host.unrelated
    assert host.released == ["r0", "r1"]


@pytest.mark.parametrize(
    ("code", "said"), [(0, True), (3, False), (4, False), (1, None), (255, None)]
)
def test_a_unit_is_inactive_only_when_systemd_says_so(code, said):
    """A query that failed is no drained scope."""
    import runs_smoke
    from mcp_smoke import ProofError

    class Host:
        def attempt(self, argv):
            return code, b""

    if said is None:
        with pytest.raises(ProofError, match="romper-run-r1-1.scope"):
            runs_smoke.unit_active(Host(), "romper-run-r1-1.scope")
    else:
        assert runs_smoke.unit_active(Host(), "romper-run-r1-1.scope") is said


def test_a_desktop_token_of_every_scope_reaches_the_drive(tmp_path):
    """The refusal matrix needs one token of each scope a desktop has. The
    helper hands a bearer over only once the host's records accept it, so it
    must ask them about the scope it minted."""
    from mcp_smoke import create_token

    from romper.mcp.tokens import SCOPES, Tokens

    stub = tmp_path / "romper"
    here = f"import sys; from pathlib import Path; secrets = Path({str(tmp_path)!r})\n"
    stub.write_text(
        f"#!{sys.executable}\n{here}from romper.mcp.tokens import Tokens\n"
        "name, scope = sys.argv[3], sys.argv[5]\n"
        "print(Tokens(secrets / 'mcp-tokens').add(name, scope=scope))\n"
    )
    stub.chmod(0o700)

    class Host:
        def python(self, source, *args):
            source = textwrap.dedent(source).replace(
                "/opt/romper/bin/romper", str(stub)
            )
            patch = "import romper.provision.host as host; host.SECRETS = secrets\n"
            return subprocess.run(
                [sys.executable, "-c", here + patch + source, *args],
                capture_output=True,
                check=True,
            ).stdout

    for number, scope in enumerate(SCOPES):
        bearer = create_token(Host(), f"proof-{number}", scope)
        accepted = Tokens(tmp_path / "mcp-tokens").authenticate(
            bearer, scope.split(",")[0]
        )
        assert accepted == f"proof-{number}", scope


class Minting:
    """A host that mints two tokens and refuses the third, and whose revoke of
    a name in `stuck` hangs. It answers with the tokens still live."""

    def __init__(self, stuck=()):
        self.stuck = stuck
        self.live = []
        self.calls = set()

    def cli(self, *args):
        return FIXTURE_AGENTS

    def python(self, source, *args):
        import runs_smoke
        from mcp_smoke import ProofError

        if source is runs_smoke.LIVE_TOKENS:
            live = [name for name in self.live if name.startswith(args[0])]
            return json.dumps(live).encode()
        if len(self.live) == 2:
            raise ProofError("Private token terminal returned no credential")
        self.live.append(args[0])
        return b"x" * 43

    def attempt(self, argv):
        if argv[-1].endswith(self.stuck):
            raise subprocess.TimeoutExpired(argv, 180)
        if argv[-1] not in self.live:
            return 1, b""
        self.live.remove(argv[-1])
        return 0, b""


@pytest.mark.parametrize(
    ("stuck", "left", "verdict"), [((), [], "PASS"), ("-owner", ["owner"], "FAIL")]
)
def test_drive_revokes_every_token_it_minted_when_it_stops(
    tmp_path, stuck, left, verdict
):
    """The revoke of one token may hang. The ones after it are still revoked,
    and what the host's own records still accept is said by name."""
    import runs_smoke
    from mcp_smoke import ProofError

    host = Minting(stuck)
    report = runs_smoke.Report()

    with pytest.raises(ProofError):
        runs_smoke.drive(host, tmp_path, report)

    assert [name.rsplit("-", 1)[1] for name in host.live] == left
    assert report.checks[-1].name == "cleanup tokens"
    assert report.checks[-1].verdict is runs_smoke.Verdict[verdict]
    assert all(name in report.checks[-1].detail for name in host.live)


def test_a_host_that_cannot_list_its_tokens_leaves_them_unproven():
    import runs_smoke
    from mcp_smoke import ProofError

    class Host(CommandHost):
        def python(self, source, *args):
            raise ProofError("Host command failed")

    report = runs_smoke.Report()
    runs_smoke.revoke_all(Host(), [["revoke", "proof-1-owner"]], "proof-1", report)

    assert report.checks[-1].verdict is runs_smoke.Verdict.FAIL
    assert "proof-1" in report.checks[-1].detail


@pytest.mark.parametrize(
    ("active", "mine", "refused"),
    [("r9", ["r1"], True), ("r1", ["r1"], False), (None, [], False)],
)
def test_the_service_is_never_stopped_under_a_run_of_another_client(
    active, mine, refused
):
    """Stopping the daemon interrupts every run it has, whoever started it."""
    import runs_smoke
    from mcp_smoke import ProofError

    # A list ends at its 500 newest runs, so each state is asked for by name.
    host = CommandHost(
        {
            f"run list --state {state}": {
                "runs": [{"run_id": active, "state": state}]
                if active and state == "queued"
                else []
            }
            for state in ("queued", "starting", "running", "stopping")
        }
    )

    if refused:
        with pytest.raises(ProofError, match="another client"):
            runs_smoke.only_ours(host, mine)
    else:
        runs_smoke.only_ours(host, mine)


class FakeUninstallHost:
    """The host section 4 describes, and the two commands that move it.

    Every `GONE` thing is there while romper is installed and answers what
    the data wants once it is gone; every `KEPT` and `RESTORED` entry
    answers a reading of its own. `breaks` names an entry the uninstall
    adds to, `shrinks` one it takes from, `doubles` one the reinstall changes, which is what a store
    counted twice looks like, `again` one that only the second run of
    `moment`'s command changes, and `wrong` one that never reads the way the
    data says.

    A readback two entries share is answered from the state the host is in,
    as the host itself would answer it.
    `fails` names the commands that fail: `uninstall`, `second uninstall`,
    `setup` or `second setup`.
    """

    def __init__(
        self,
        *,
        breaks=(),
        shrinks=(),
        doubles=(),
        again=(),
        wrong=(),
        fails=(),
        moment="uninstall",
    ):
        import runs_smoke

        self.calls = set()
        self.shrinks = set(shrinks)
        self.wrong = set(wrong)
        self.breaks = set(breaks)
        self.doubles = set(doubles)
        self.again = set(again)
        self.moment = moment
        self.installed = True
        self.uninstalls = 0
        self.setups = 0
        self.fails = set(fails)
        self.usage = None
        self.way_back = "run ./setup HOST"
        self.entries = {}
        for group in ("GONE", "KEPT", "RESTORED"):
            for entry in getattr(runs_smoke, group):
                self.entries.setdefault(entry.argv, {})[group] = entry

    def _reading(self, groups):
        import runs_smoke

        if not self.installed and "GONE" in groups:
            return groups["GONE"].want
        entry = groups.get("KEPT") or groups.get("RESTORED")
        if entry is None:
            return "present"
        if "KEPT" not in groups and not self.installed:
            return runs_smoke.ABSENT
        if entry.want not in (runs_smoke.SAME, runs_smoke.STILL):
            return "another reading" if entry.name in self.wrong else entry.want
        if entry.name == "run usage" and self.usage:
            return self.usage
        rows = 3
        if entry.name in self.breaks and self.uninstalls:
            rows += 1
        if entry.name in self.shrinks and self.uninstalls:
            rows -= 1
        if entry.name in self.doubles and self.setups:
            rows *= 2
        twice = self.uninstalls if self.moment == "uninstall" else self.setups
        if entry.name in self.again and twice > 1:
            rows += 10
        return f"{entry.name} {rows}"

    def attempt(self, argv):
        import runs_smoke

        reading = self._reading(self.entries[tuple(argv)])
        if reading == runs_smoke.ABSENT:
            return 0, b""
        return 0, f"{reading}\n".encode()

    def _fail(self, command, times):
        from mcp_smoke import ProofError

        if (command if times == 1 else f"second {command}") in self.fails:
            raise ProofError(f"{command} exited 1")

    def uninstall(self):
        self.uninstalls += 1
        self.installed = False
        self._fail("uninstall", self.uninstalls)
        return "romper uninstall"

    def setup(self):
        self.setups += 1
        self._fail("setup", self.setups)
        self.installed = True
        return "setup"


def _same_entry(runs_smoke, want):
    return next(entry.name for entry in runs_smoke.KEPT if entry.want == want)


@pytest.mark.parametrize("missing", ["every reading", "one digest", "one answer"])
def test_phase_refuses_to_run_without_a_pre_uninstall_digest_set(monkeypatch, missing):
    """With nothing read before the uninstall, every comparison after it
    would pass on nothing, so the phase refuses before it changes the host."""
    import runs_smoke
    from mcp_smoke import ProofError

    monkeypatch.setenv("reuse_expected", "1")
    host = FakeUninstallHost()
    before = {} if missing == "every reading" else runs_smoke.pre_uninstall(host)
    if missing == "one digest":
        before[_same_entry(runs_smoke, runs_smoke.SAME)] = runs_smoke.ABSENT
    if missing == "one answer":
        before[runs_smoke.GONE[0].name] = runs_smoke.UNREAD
    report = runs_smoke.Report()

    with pytest.raises(ProofError):
        runs_smoke.uninstall_phase(host, before, report)

    assert (host.uninstalls, host.setups) == (0, 0)
    assert report.checks == []


@pytest.mark.parametrize("want", ["SAME", "STILL"])
def test_kept_entry_failing_its_digest_fails_the_phase(monkeypatch, want):
    """A thing that must survive and reads differently afterwards fails the
    phase, whether the uninstall changed it or the reinstall did."""
    import runs_smoke

    monkeypatch.setenv("reuse_expected", "1")
    kind = getattr(runs_smoke, want)
    broken = _same_entry(runs_smoke, kind)
    moved = {"breaks" if kind == runs_smoke.SAME else "doubles": {broken}}
    host = FakeUninstallHost()
    report = runs_smoke.Report()

    runs_smoke.uninstall_phase(host, runs_smoke.pre_uninstall(host), report)
    assert report.passed(), report.text()

    broken_host = FakeUninstallHost(**moved)
    broken_report = runs_smoke.Report()
    runs_smoke.uninstall_phase(
        broken_host, runs_smoke.pre_uninstall(broken_host), broken_report
    )

    assert not broken_report.passed()
    failed = {
        check.name
        for check in broken_report.checks
        if check.verdict is runs_smoke.Verdict.FAIL
    }
    assert failed and all(name.endswith(broken) for name in failed), failed


def _entries(runs_smoke):
    return runs_smoke.GONE + runs_smoke.KEPT + runs_smoke.RESTORED


def test_every_host_readback_compiles():
    """Each readback runs on the host, where no test reaches it, so the
    Python it sends is compiled here."""
    import runs_smoke

    sources = [
        entry.argv[entry.argv.index("python3") + 3]
        for entry in _entries(runs_smoke)
        if "python3" in entry.argv
    ]

    assert len(sources) > 10
    for source in sources:
        compile(source, "<readback>", "exec")


def test_two_entries_share_a_readback_only_to_go_and_come_back():
    """One name is one question, so two entries that share a name share
    their readback. The fake host answers such a readback from the state it
    is in, so one of the two is what the uninstall leaves, and the other what
    the reinstall brings back."""
    import runs_smoke

    names: dict[str, set] = {}
    commands: dict[tuple, list] = {}
    for entry in _entries(runs_smoke):
        names.setdefault(entry.name, set()).add(entry.argv)
        commands.setdefault(entry.argv, []).append(entry)

    assert all(len(argvs) == 1 for argvs in names.values()), names
    for entries in commands.values():
        if len(entries) > 1:
            gone, back = entries
            assert gone in runs_smoke.GONE and back in runs_smoke.RESTORED, entries
            assert gone.want != back.want, entries


def test_the_ledger_shrinks_with_the_uninstall_and_is_whole_after_the_reinstall():
    """A plain uninstall forgets what it removed and keeps the lines of what
    it left. Setup records its units again, so the short list after the
    uninstall is right and the same list after the reinstall is not."""
    import runs_smoke

    def wanted(entries):
        return [entry.want for entry in entries if entry.name == "ownership ledger"]

    [short] = wanted(runs_smoke.GONE)
    assert short.startswith(f"runs lines {len(runs_smoke.LEDGER_LINES)} ")
    assert wanted(runs_smoke.RESTORED) == [runs_smoke.SAME]
    assert wanted(runs_smoke.KEPT) == []


def test_the_uninstall_phase_runs_only_when_it_is_asked_for(tmp_path, monkeypatch):
    """It takes the host down for minutes, so the default drive never runs
    it and the flag names it."""
    import sys

    import runs_smoke

    ran = []
    monkeypatch.setattr(runs_smoke, "Host", lambda *args, **kwargs: None)
    monkeypatch.setattr(runs_smoke, "drive", lambda *a: ran.append("drive"))
    monkeypatch.setattr(runs_smoke, "uninstall_drive", lambda *a: ran.append("phase"))
    argv = ["runs_smoke.py", "--local", "--out"]

    monkeypatch.setattr(sys, "argv", [*argv, str(tmp_path / "drive")])
    runs_smoke.main()
    assert ran == ["drive"]

    argv += [str(tmp_path / "phase"), "--uninstall-reinstall"]
    monkeypatch.setattr(sys, "argv", argv)
    runs_smoke.main()
    assert ran == ["drive", "phase"]


@pytest.mark.parametrize(
    ("run", "token", "resume"),
    [
        (
            {
                "state": "interrupted",
                "resumable": True,
                "snapshot_status": "verified",
            },
            "PASS",
            "PASS",
        ),
        # Its own time limit ended it, before the uninstall stopped anything.
        (
            {
                "state": "interrupted",
                "resumable": True,
                "snapshot_status": "verified",
                "turns": [{"seq": 1, "reason": "turn_timeout"}],
            },
            "PASS",
            "FAIL",
        ),
        # Another run on this host may well be resumable. This one is the run
        # the uninstall found active, so this one is the check.
        ({"state": "failed", "resumable": False}, "PASS", "FAIL"),
        # The service took the resume and the turn it queued then failed, as
        # it does when the worktree no longer passes its check.
        (
            {
                "state": "interrupted",
                "resumable": True,
                "snapshot_status": "verified",
                "then": "failed",
            },
            "PASS",
            "FAIL",
        ),
        (None, "FAIL", "stopped"),
    ],
)
def test_the_token_and_the_run_from_before_the_uninstall_are_read_back(
    run, token, resume
):
    """The bearer minted before the uninstall reads the reinstalled
    service's runs, and the run it left interrupted resumes and completes a
    turn. A refused read stops the phase, which the drive reports as a
    failure."""
    import runs_smoke
    from mcp_smoke import ProofError

    asked = []
    host = CommandHost()
    host.command = lambda argv: host.attempts.append(argv) or b""

    class Service:
        def call(self, step, fields):
            asked.append(step)
            if run is None:
                return runs_smoke.Answer(401, None)
            now = {"turns": STOPPED_TURNS}
            now |= {key: value for key, value in run.items() if key != "then"}
            if "resume" in asked:
                now["state"] = run.get("then", "completed")
                if now["state"] == "completed" and not host.attempts:
                    now["state"] = "running"
            return runs_smoke.Answer(200, {"run_id": "r1", **now})

    remote = Service()
    report = runs_smoke.Report()

    runs_smoke.surviving_token(remote, report)
    if resume == "stopped":
        with pytest.raises(ProofError):
            runs_smoke.resumes_after_reinstall(remote, host, "r1", report)
    else:
        runs_smoke.resumes_after_reinstall(remote, host, "r1", report)

    verdicts = {check.name: check.verdict.value for check in report.checks}
    assert verdicts["surviving token"] == token
    assert verdicts.get("surviving resume") == (None if resume == "stopped" else resume)
    # The turn was held at the gate and let go, so its completion is its own.
    assert len(host.attempts) == (resume == "PASS")


def test_the_history_of_a_run_reads_the_same_through_the_service():
    """The files surviving is not the service answering from them."""
    import runs_smoke
    from mcp_smoke import ProofError

    class Service(FakeService):
        lost = None

        def call(self, step, fields):
            answer = super().call(step, fields)
            if step == "list":
                runs = [{"run_id": "r1", "state": "stopped"}]
                runs.append({"run_id": "r2", "state": "completed"})
                if self.lost == "list":
                    runs.pop(0)
                return runs_smoke.Answer(200, {"runs": runs})
            if step == "events" and self.lost in ("events", "no events", "a page"):
                held = {"events": [2] if self.lost == "events" else []}
                held["has_more"] = self.lost == "a page"
                return runs_smoke.Answer(200, held)
            if step == "artifacts":
                held = {"run_id": fields["run_id"], "artifact_id": "a1"}
                held |= {"sha256": "ab", "state": self.state["recording"]}
                return runs_smoke.Answer(200, {"artifacts": [held]})
            body = {**answer.body, "revision_sha": "a", "tree_sha": "b"}
            if step == self.lost:
                body = {"run_id": "r2", "events": [], "state": "completed"}
                body |= {"revision_sha": "a", "tree_sha": "c"}
            return runs_smoke.Answer(200, {"events": [1], "has_more": False, **body})

        def route(self, route, fields):
            said = "cd" if self.lost == "recording" else "ab"
            return runs_smoke.Answer(200, {"sha256": said, "bytes": 3})

    service = Service("rest", {"recording": "complete"})
    recording = runs_smoke.finished_recording(service)
    assert recording["run_id"] == "r2"
    told = runs_smoke.history(service, recording)

    for lost in (None, "get", "events", "list"):
        verdict = "FAIL" if lost else "PASS"
        service.lost = lost
        report = runs_smoke.Report()
        runs_smoke.surviving_history(service, recording, told, report)
        assert [c.verdict.value for c in report.checks] == [verdict], lost

    for lost in ("recording", "no events", "a page"):
        service.lost = lost
        with pytest.raises(ProofError):
            runs_smoke.history(service, recording)
    service.state["recording"] = "failed"
    with pytest.raises(ProofError, match="without --uninstall-reinstall first"):
        runs_smoke.finished_recording(service)


class FakeUninstallDrive(FakeUninstallHost):
    """The host and the service of one `--uninstall-reinstall` drive, which
    write down what they were asked, in order."""

    def __init__(
        self,
        *,
        starts=True,
        foreign_at=(),
        agent_after_setup=False,
        slow=False,
        file="a" * 64,
        **moved,
    ):
        super().__init__(**moved)
        self.slow = slow
        self.file = file
        self.agent_after_setup = agent_after_setup
        self.order = []
        self.starts = starts
        self.foreign_at = foreign_at
        self.lists = 0
        self.state = {"old": "completed"}
        self.live = []

    def runs(self):
        return [{"run_id": r, "state": s} for r, s in self.state.items()]

    def cli(self, *args):
        if args[:2] == ("run", "list"):
            runs = self.runs()
            if args[3] == "running":
                self.lists += 1
                if self.lists in self.foreign_at:
                    runs.append({"run_id": "theirs", "state": "running"})
            return {"runs": [run for run in runs if run["state"] == args[3]]}
        if self.agent_after_setup and self.setups:
            return {"agents": [{"agent": "codex", "worker": "codex"}]}
        return FIXTURE_AGENTS

    def python(self, source, *args):
        import runs_smoke

        if source is runs_smoke.URL:
            return json.dumps({"url": "https://node"}).encode()
        if source is runs_smoke.LIVE_TOKENS:
            if not self.installed:
                raise runs_smoke.ProofError("Host command failed")
            return json.dumps(self.live).encode()
        self.live.append(args[0])
        return b"x" * 43

    def command(self, argv):
        self.order.append("release")
        self.state["r1"] = "completed"
        return b""

    def attempt(self, argv):
        if "revoke" in argv:
            if self.installed:
                self.live.remove(argv[-1])
            return (0 if self.installed else 127), b""
        if "sha256sum" in " ".join(argv):
            self.order.append(argv[-1])
            return (0, f"{self.file}  -\n".encode()) if self.file else (22, b"")
        self.order.append("read")
        if self.slow:
            self.state["r1"] = "completed"
        return super().attempt(argv)

    def uninstall(self):
        self.order.append("uninstall")
        self.state["r1"] = "interrupted"
        return super().uninstall()

    def setup(self):
        self.order.append("setup")
        return super().setup()

    def service(self, http, authorization, calls):
        import runs_smoke

        host = self

        class Service:
            def call(self, step, fields):
                host.order.append(step)
                if step == "list":
                    return runs_smoke.Answer(200, {"runs": host.runs()})
                run_id = fields.get("run_id", "r1")
                if step == "artifacts":
                    held = {"run_id": run_id, "artifact_id": "a", "sha256": "ab"}
                    return runs_smoke.Answer(
                        200, {"artifacts": [held | {"state": "complete"}]}
                    )
                if step == "create":
                    host.state["r1"] = "running" if host.starts else "failed"
                if step == "resume":
                    host.state["r1"] = "running"
                run = {"run_id": run_id, "state": host.state[run_id]}
                run |= {"events": [{"type": "run.finished"}], "has_more": False}
                run |= {"turns": STOPPED_TURNS}
                run |= {"revision_sha": "a", "tree_sha": "b"}
                if host.state[run_id] in ("interrupted", "completed"):
                    run |= {"resumable": True, "snapshot_status": "verified"}
                return runs_smoke.Answer(200, run)

            def route(self, route, fields):
                return runs_smoke.Answer(200, {"sha256": "ab", "bytes": 3})

        return Service()


@pytest.fixture
def uninstall_drive(tmp_path, monkeypatch):
    """Run the drive against one fake host and answer its report, and what
    stopped it, if something did."""
    import runs_smoke

    monkeypatch.setenv("reuse_expected", "1")
    monkeypatch.setattr(runs_smoke, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(runs_smoke.time, "sleep", lambda seconds: None)
    pins = {"https://example.com/uv": "a" * 64}
    monkeypatch.setattr(runs_smoke, "pinned_files", lambda: pins)

    def drive(host):
        monkeypatch.setattr(runs_smoke, "Rest", host.service)
        report = runs_smoke.Report()
        try:
            runs_smoke.uninstall_drive(host, tmp_path, report)
        except runs_smoke.ProofError as error:
            return report, str(error)
        return report, None

    return drive


def test_the_uninstall_drive_leaves_one_run_active_and_only_then_uninstalls(
    uninstall_drive,
):
    """Stopping the daemon under a live run is what this phase is for. The
    setup runs before anything is taken away, because it is the way back."""
    host = FakeUninstallDrive()

    report, stopped = uninstall_drive(host)

    assert stopped is None and report.passed(), report.text()
    order = host.order
    assert order.index("https://example.com/uv") < order.index("setup")
    assert order.index("setup") < order.index("create") < order.index("read")
    assert order.index("read") < order.index("uninstall")
    assert (host.uninstalls, host.setups) == (2, 3)
    assert order[-1] == "stop" and host.live == []


@pytest.mark.parametrize(
    ("host", "reason"),
    [
        ({"starts": False}, "did not reach"),
        ({"foreign_at": (1,)}, "another client"),
        ({"foreign_at": (2,)}, "another client"),
        # The setup brings the checkout's settings, and they may name an agent
        # whose turns cost money.
        ({"agent_after_setup": True}, "its own worker"),
        ({"fails": ("setup",)}, "setup exited 1"),
        # The installed uv is all the first setup asks for. The one after the
        # uninstall downloads it again, and it is gone or is another file.
        ({"file": None}, "https://example.com/uv"),
        ({"file": "b" * 64}, "https://example.com/uv"),
        # The turn holds for three minutes, and the readings took longer.
        ({"slow": True}, "is not running any more"),
    ],
)
def test_the_uninstall_drive_takes_nothing_away_when_it_cannot_put_it_back(
    uninstall_drive, capsys, host, reason
):
    """With no run of its own to interrupt, with a run of another client, and
    with a setup that fails on this host today, the host stays as it is."""
    host = FakeUninstallDrive(**host)

    _, stopped = uninstall_drive(host)

    assert reason in stopped
    assert host.uninstalls == 0 and host.live == []
    # The setup stops the run service before it replaces it, so one that fails
    # needs the way back too.
    if host.setups:
        assert "./setup" in capsys.readouterr().err


BACKUP = """
[backup]
repository = "/mnt/backup"
includes = ["projects"]
"""


def test_every_file_a_setup_from_nothing_downloads_is_asked_for(tmp_path, monkeypatch):
    """The installer's own lines and the settings say which, so a download
    added later is asked for too, and one this host never makes is not."""
    import runs_smoke

    checkout = runs_smoke.CHECKOUT
    for name in ("remote", "catalog"):
        (tmp_path / name).symlink_to(checkout / name)
    settings = (checkout / "config/romper.example.toml").read_text()
    settings = re.sub(r"(?m)^install = .*$", 'install = ["claude-code"]', settings)
    (tmp_path / "romper.toml").write_text(settings)
    monkeypatch.setattr(runs_smoke, "CHECKOUT", tmp_path)

    files = runs_smoke.pinned_files()

    assert all(re.fullmatch("[0-9a-f]{64}", digest) for digest in files.values())
    assert not any("$" in url or url.endswith(".deb") for url in files)
    said = " ".join(files)
    assert "/uv-x86_64" in said and "claude-code-releases" in said
    assert "hermes-agent" in said and "openai/codex" not in said
    scripts = "".join(p.read_text() for p in (checkout / "remote").rglob("*.sh"))
    # Selkies is a package, which an uninstall leaves.
    fetched = scripts.count('fetch "https://') - 1
    assert fetched >= 4 and said.count("https://github.com/") == fetched - 1
    # The example leaves backups off, and setup then installs no restic.
    assert "restic" not in said
    (tmp_path / "romper.toml").write_text(settings + BACKUP)
    assert "restic" in " ".join(runs_smoke.pinned_files())


def test_a_file_is_the_pinned_one_only_by_its_digest(tmp_path):
    import hashlib

    import runs_smoke

    held = tmp_path / "uv"
    held.write_bytes(b"uv")

    def said(path):
        return subprocess.run(
            [*runs_smoke.fetches(path.as_uri())], capture_output=True, check=False
        )

    assert said(held).stdout.split()[0].decode() == hashlib.sha256(b"uv").hexdigest()
    assert said(tmp_path / "gone").returncode != 0


def test_the_uninstall_drive_needs_the_saved_expected_file(
    uninstall_drive, monkeypatch
):
    """`romper apps expected` needs the installed CLI, which the uninstall
    takes away, so the session must already hold the saved file."""
    monkeypatch.delenv("reuse_expected")
    host = FakeUninstallDrive()

    _, stopped = uninstall_drive(host)

    assert "reuse_expected=1" in stopped and host.order == []


@pytest.mark.parametrize("fails", ["uninstall", "second uninstall", "a fault"])
def test_a_failed_uninstall_is_still_followed_by_the_setup(
    uninstall_drive, monkeypatch, fails
):
    """The host is somebody's desktop. Whatever stops the phase after the
    first uninstall began, a fault of this driver included, the setup runs and
    its readings are taken."""
    import runs_smoke

    if fails == "a fault":
        monkeypatch.setattr(runs_smoke, "_judge_gone", lambda *args: {}["no such key"])
    host = FakeUninstallDrive(fails={fails})

    report, stopped = uninstall_drive(host)

    assert stopped is None and host.installed
    failed = [c.name for c in report.checks if c.verdict is runs_smoke.Verdict.FAIL]
    assert failed == ["uninstall"], report.text()
    assert any(check.name.startswith("reinstall ") for check in report.checks)
    assert host.live == []


def test_a_failed_reinstall_says_what_to_run(uninstall_drive, capsys):
    """With romper off the host nothing there can help the operator, so the
    drive says how to bring it back, before it starts and when it fails."""
    host = FakeUninstallDrive(fails={"second setup"})

    report, stopped = uninstall_drive(host)

    assert "./setup" in stopped and "./setup" in capsys.readouterr().err
    said = report.checks[-1]
    assert (said.name, said.verdict.value) == ("cleanup tokens", "FAIL")
    assert host.live[0] in said.detail


def test_the_phase_refuses_while_a_reading_it_must_restore_does_not_hold(monkeypatch):
    """romper is installed when the phase starts, so what the reinstall must
    bring back reads right already. A reading that does not is a readback that
    cannot tell, and finding that out must not cost an uninstall."""
    import runs_smoke
    from mcp_smoke import ProofError

    monkeypatch.setenv("reuse_expected", "1")
    wrong = next(e.name for e in runs_smoke.RESTORED if e.want != runs_smoke.SAME)
    host = FakeUninstallHost(wrong={wrong})
    report = runs_smoke.Report()

    with pytest.raises(ProofError, match=wrong):
        runs_smoke.uninstall_phase(host, runs_smoke.pre_uninstall(host), report)

    assert (host.uninstalls, host.setups) == (0, 0)


def test_a_unit_readback_names_a_unit_systemctl_can_show():
    """`systemctl show` refuses a template with no instance, which read as
    absent whether the unit was there or not."""
    import runs_smoke

    shown = [entry.argv[-1] for entry in _entries(runs_smoke) if "show" in entry.argv]
    assert len(shown) == 3
    assert not any("@." in unit for unit in shown), shown


def test_the_policy_readback_matches_the_profile_setup_writes():
    """The kernel lists a profile by its name and its mode. romper's own is
    unconfined, so a readback that asks for `enforce` can never hold."""

    import runs_smoke

    name = runs_smoke.APPARMOR_NAME
    profile = Path(runs_smoke.CHECKOUT, "remote/apparmor", name).read_text()
    assert f"profile {name} " in profile and "flags=(unconfined)" in profile
    listed = f"{name} (unconfined)"
    asked = [
        entry.argv[-2]
        for entry in runs_smoke.GONE + runs_smoke.RESTORED
        if runs_smoke.APPARMOR_POLICIES in entry.argv
    ]
    assert len(asked) == 2 and all(text in listed for text in asked), asked


def test_the_uninstall_may_move_a_reading_the_reinstall_may_not(monkeypatch):
    """Stopping the daemon settles the run left active, which writes rows and
    log lines of its own. The phase holds the reading it finds afterwards and
    the reinstall must leave that one alone."""
    import runs_smoke

    monkeypatch.setenv("reuse_expected", "1")
    moved = _same_entry(runs_smoke, runs_smoke.STILL)
    host = FakeUninstallHost(breaks={moved})
    report = runs_smoke.Report()

    runs_smoke.uninstall_phase(host, runs_smoke.pre_uninstall(host), report)

    assert report.passed(), report.text()
    assert any(check.name.endswith(moved) for check in report.checks)


@pytest.mark.parametrize("moment", ["uninstall", "setup"])
def test_a_second_uninstall_or_setup_must_change_nothing(monkeypatch, moment):
    """Running either command twice is part of section 4: the second one
    exits 0 and moves no reading (Decision 15)."""
    import runs_smoke

    monkeypatch.setenv("reuse_expected", "1")
    moved = _same_entry(runs_smoke, runs_smoke.SAME)
    host = FakeUninstallHost(again={moved}, moment=moment)
    report = runs_smoke.Report()

    runs_smoke.uninstall_phase(host, runs_smoke.pre_uninstall(host), report)

    verdicts = {check.name: check.verdict for check in report.checks}
    assert verdicts[f"second {moment}"] is runs_smoke.Verdict.FAIL
    assert (host.uninstalls, host.setups) == (2, 2)

    report = runs_smoke.Report()
    unread = {moved: runs_smoke.UNREAD}
    [entry] = [one for one in runs_smoke.KEPT if one.name == moved]
    runs_smoke._unchanged(report, "second", [entry], unread, unread)
    assert not report.passed()


def test_a_reading_the_host_never_had_is_no_verdict_on_the_uninstall(monkeypatch):
    """One entry's own text and this host disagreeing before anything
    happened says the readback or the host is wrong, not that the uninstall
    or the reinstall broke something, so it is INCONCLUSIVE."""
    import runs_smoke

    monkeypatch.setenv("reuse_expected", "1")
    wrong = next(
        entry.name
        for entry in runs_smoke.KEPT
        if entry.want not in (runs_smoke.SAME, runs_smoke.STILL)
    )
    host = FakeUninstallHost(wrong={wrong})
    report = runs_smoke.Report()

    runs_smoke.uninstall_phase(host, runs_smoke.pre_uninstall(host), report)

    verdicts = {check.name: check.verdict for check in report.checks}
    assert verdicts[f"uninstall {wrong}"] is runs_smoke.Verdict.INCONCLUSIVE
    assert verdicts[f"reinstall {wrong}"] is runs_smoke.Verdict.INCONCLUSIVE
    assert runs_smoke.Verdict.FAIL not in verdicts.values(), report.text()


def test_a_readback_with_nothing_to_read_answers_nothing():
    """An empty group is nothing to compare, so the readback prints nothing
    and the phase refuses instead of comparing no lines with no lines."""
    import runs_smoke

    source = (
        runs_smoke._LINES
        + """
import sys
lines = [] if sys.argv[1] == "none" else ["one"]
digested("label", lines)
shown("label", lines)
"""
    )

    for argument, code, printed in (("none", 1, 0), ("one", 0, 2)):
        done = subprocess.run(
            [sys.executable, "-I", "-c", source, argument],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == code, done.stderr
        lines = done.stdout.splitlines()
        assert len(lines) == printed
        assert all(line.startswith("label 1 ") for line in lines)


def _readback_fixture(tmp_path):
    """A store, a run directory, an artifact, a usage ledger, an /etc tree
    and the two ledgers, laid out as the readbacks expect to find them."""
    import hashlib
    import sqlite3

    import runs_smoke
    from test_runs_transitions import AT, _create, _store

    from romper.usage.store import SCHEMA

    layout, runs = _store(tmp_path)
    run_id = "readbackcompleted"
    _create(runs, layout, run_id)
    digest = hashlib.sha256(b"mp4").hexdigest()
    with sqlite3.connect(layout.database) as conn:
        conn.execute(
            "UPDATE runs SET state = 'completed', revision_sha = ?, tree_sha = ?,"
            " snapshot_status = 'verified'",
            ("a" * 40, "b" * 40),
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, type, created_at, payload_json)"
            " VALUES (?, 9, 'run.finished', ?, '{}')",
            (run_id, AT),
        )
        conn.execute(
            "INSERT INTO artifacts (artifact_id, run_id, kind, name, media_type,"
            " state, bytes, sha256, created_at) VALUES ('a1', ?, 'recording',"
            " 'proof.mp4', 'video/mp4', 'complete', 3, ?, ?)",
            (run_id, digest, AT),
        )
    layout.run_dir(run_id).mkdir(parents=True, exist_ok=True)
    git = ["git", "--git-dir", str(layout.run_dir(run_id) / "snapshots.git")]
    subprocess.run([*git, "init", "--quiet", "--bare"], check=True)
    empty = subprocess.run(
        [*git, "mktree"], input=b"", capture_output=True, check=True
    ).stdout.strip()
    for ref in ("refs/romper/base", "refs/romper/latest"):
        revision = subprocess.run(
            [*git, "-c", "user.name=proof", "-c", "user.email=you@example.com"]
            + ["commit-tree", empty.decode(), "-m", ref],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run([*git, "update-ref", ref, revision], check=True)
    with sqlite3.connect(layout.database) as conn:
        conn.execute("UPDATE runs SET revision_sha = ?", (revision,))
    artifacts = layout.run_dir(run_id) / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "proof.mp4").write_bytes(b"mp4")

    usage = tmp_path / "usage.sqlite3"
    with sqlite3.connect(usage) as conn:
        conn.executescript(SCHEMA)

    etc = tmp_path / "etc"
    (etc / "secrets").mkdir(parents=True)
    (etc / "secrets" / "runs-webhook.key").write_text("key\n")
    ledger = tmp_path / "owned"
    ledger.write_text(
        "".join(f"{line}\n" for line in ("/run/romper-mcp", *runs_smoke.LEDGER_LINES))
    )
    packages = tmp_path / "packages"
    packages.write_text("bash\n")
    return {
        "database": str(layout.database),
        "runs": str(layout.run_dir(run_id).parent),
        "usage": str(usage),
        "etc": str(etc),
        "ledger": str(ledger),
        "packages": str(packages),
    }


@pytest.mark.skipif(
    shutil.which("dpkg-query") is None, reason="dpkg-query is part of Debian"
)
def test_each_store_readback_answers_one_line_against_a_real_store(tmp_path):
    """The readbacks run once, on a host in the middle of an uninstall, so
    the SQL and the walks are driven here against a store, a run directory
    and ledgers of the shapes they will meet.
    """
    import runs_smoke

    from romper.runs.store import SCHEMA_VERSION

    paths = _readback_fixture(tmp_path)
    cases = {
        "store": (runs_smoke.STORE_RUNS, [paths["database"]]),
        "store rows": (runs_smoke.STORE_ROWS, [paths["database"]]),
        "settled runs": (runs_smoke.STORE_SETTLED, [paths["database"]]),
        "completed runs": (
            runs_smoke.COMPLETED_RUNS,
            [paths["database"], paths["runs"]],
        ),
        "run directories": (runs_smoke.RUN_DIRECTORIES, [paths["runs"]]),
        "artifacts": (runs_smoke.ARTIFACT_FILES, [paths["database"], paths["runs"]]),
        "usage ledger": (runs_smoke.USAGE_TOTALS, [paths["usage"]]),
        "ownership ledger": (runs_smoke.LEDGER, [paths["ledger"]]),
        "packages": (runs_smoke.PACKAGES, [paths["packages"]]),
        "etc": (runs_smoke.ETC_MODES, [paths["etc"], f"{paths['etc']}/secrets"]),
        "accounts": (runs_smoke.ACCOUNT_GROUPS, ["root"]),
    }

    answers = {}
    for name, (source, args) in cases.items():
        done = subprocess.run(
            [sys.executable, "-I", "-c", source, *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, (name, done.stderr)
        lines = done.stdout.splitlines()
        assert len(lines) == 1, (name, lines)
        answers[name] = lines[0]

    assert answers["settled runs"] == "live 0 unverified 0"
    assert answers["store rows"] == "turns 1 events 2 artifacts 1"
    assert answers["store"].startswith(f"version {SCHEMA_VERSION} runs 1 ")
    assert answers["completed runs"].startswith("completed runs: 1 at its commit of 1 ")
    assert answers["artifacts"].startswith("artifacts: 1 with a matching file of 1 ")
    assert answers["usage ledger"] == "events 0 tokens 0 0 0 0"
    assert answers["packages"] == "recorded 1 installed 1"
    # The ledger's expected text is the entry's own, so the two cannot drift.
    gone = {entry.name: entry.want for entry in runs_smoke.GONE}
    assert answers["ownership ledger"] == gone["ownership ledger"]


def test_the_secrets_are_counted_and_the_files_the_uninstall_takes_are_not(tmp_path):
    """A plain uninstall removes romper.env, the ruleset and the Serve
    records from /etc/romper and keeps every secret. So a file fewer there is
    no change, and a file fewer in a secret store is one."""
    import runs_smoke

    etc = tmp_path / "etc"
    secrets = etc / "secrets"
    secrets.mkdir(parents=True)
    settings = etc / "romper.toml"
    taken, token = etc / "romper.env", secrets / "token"
    for path in (settings, taken, token):
        path.write_text("x\n")

    def reading():
        return subprocess.run(
            [sys.executable, "-I", "-c", runs_smoke.ETC_MODES]
            + [str(path) for path in (etc, settings, secrets)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    before = reading()
    taken.unlink()
    assert reading() == before
    token.unlink()
    assert reading() != before

    [entry] = [e for e in runs_smoke.KEPT if e.name == "etc"]
    assert entry.argv[-6:] == (
        runs_smoke.ETC,
        runs_smoke.SETTINGS,
        runs_smoke.SECRETS,
        runs_smoke.RUN_TOKENS_DIR,
        runs_smoke.RUNS_CREDENTIALS,
        runs_smoke.WEBHOOK_KEY,
    )


@pytest.mark.parametrize(
    ("state", "started_at", "snapshot", "said"),
    [
        ("stopped", None, "pending", "live 0 unverified 0"),
        ("stopped", "2026-12-25T02:00:00+00:00", "verified", "live 0 unverified 0"),
        ("stopped", "2026-12-25T02:00:00+00:00", "pending", "live 0 unverified 1"),
        ("stopped", "2026-12-25T02:00:00+00:00", "failed", "live 0 unverified 1"),
        ("starting", None, "pending", "live 1 unverified 0"),
        ("stopping", "2026-12-25T02:00:00+00:00", "pending", "live 1 unverified 0"),
    ],
)
def test_a_run_stopped_before_it_started_has_no_snapshot_to_verify(
    tmp_path, state, started_at, snapshot, said
):
    """The drive's own burst stops a run that is still queued. No worker ever
    touched it, so it settles with nothing to snapshot, and it must not read
    as a run the uninstall failed to settle."""
    import sqlite3

    import runs_smoke
    from test_runs_transitions import _create, _store

    layout, runs = _store(tmp_path)
    _create(runs, layout, "readbackstopped")
    with sqlite3.connect(layout.database) as conn:
        conn.execute(
            "UPDATE runs SET state = ?, started_at = ?, snapshot_status = ?",
            (state, started_at, snapshot),
        )

    done = subprocess.run(
        [sys.executable, "-I", "-c", runs_smoke.STORE_SETTLED, str(layout.database)],
        capture_output=True,
        text=True,
        check=True,
    )

    assert done.stdout.strip() == said


@pytest.mark.parametrize("drive", ["drive", "uninstall_drive"])
def test_neither_drive_spends_a_turn_of_a_real_agent(tmp_path, drive):
    """Every run of this proof is the fixture's. A host whose agent has its
    own worker would answer the same calls with paid turns."""
    import runs_smoke
    from mcp_smoke import ProofError

    host = CommandHost(
        {"run agents": {"agents": [{"agent": "codex", "worker": "codex"}]}}
    )
    report = runs_smoke.Report()

    with pytest.raises(ProofError, match="codex runs its own worker"):
        getattr(runs_smoke, drive)(host, tmp_path, report)

    assert host.attempts == [] and report.checks == []


def test_a_readback_that_cannot_ask_answers_nothing(tmp_path):
    """Tailscale, nftables or the installed CLI not answering is not an
    answer that romper's entry, table or service is gone."""
    import runs_smoke

    missing = tmp_path / "no-such-command"
    settings = tmp_path / "romper.toml"
    settings.write_text("")
    for source, args in (
        (runs_smoke.SERVE_PORTS, ["romper", str(settings)]),
        (runs_smoke.FIREWALL_TABLE, ["8786"]),
        (runs_smoke.STORE_AND_LIST, [str(tmp_path / "none.sqlite3"), str(missing)]),
    ):
        done = subprocess.run(
            [sys.executable, "-I", "-c", source, *args],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": str(tmp_path)},
        )
        assert done.returncode != 0, source
        assert done.stdout == ""


def _said_by(source, *args, path=None):
    """What one readback's own program says, run here."""
    return subprocess.run(
        [sys.executable, "-I", "-c", source, *(str(arg) for arg in args)],
        capture_output=True,
        text=True,
        check=False,
        env=None if path is None else {"PATH": f"{path}:/usr/bin:/bin"},
    )


@pytest.mark.parametrize("how", ["refused", "timed out"])
def test_a_reading_the_host_did_not_answer_is_not_an_absence(how):
    """A lost connection, a refused sudo and a hung command say nothing about
    what is on the host. Read as gone, each would pass the uninstall."""
    import runs_smoke

    class Host:
        def attempt(self, argv):
            if how == "timed out":
                raise subprocess.TimeoutExpired(argv, 180)
            return 255, b""

    for entry in _entries(runs_smoke):
        assert runs_smoke.read_back(Host(), entry) == runs_smoke.UNREAD
        assert entry.want != runs_smoke.UNREAD


def test_a_path_is_gone_only_when_the_host_says_so(tmp_path):
    import runs_smoke

    held = tmp_path / "held"
    held.write_text("x")
    held.chmod(0o640)
    link = tmp_path / "link"
    link.symlink_to(held)

    there = _said_by(runs_smoke.PATH_MODE, held)
    assert there.returncode == 0 and there.stdout.startswith("640 ")
    assert _said_by(runs_smoke.LINK_TARGET, link).stdout.strip() == str(held)
    for source in (runs_smoke.PATH_MODE, runs_smoke.LINK_TARGET):
        gone = _said_by(source, tmp_path / "gone")
        assert (gone.returncode, gone.stdout) == (0, "")
        # A path that cannot be asked about is neither there nor gone.
        assert _said_by(source, held / "below-a-file").returncode != 0


def test_a_count_of_lines_or_processes_needs_the_thing_it_counts(tmp_path):
    import runs_smoke

    log = tmp_path / "log"
    log.write_text("one\ntwo one\n")
    assert _said_by(runs_smoke.LINES_WITH, "one", log).stdout.strip() == "2"
    assert _said_by(runs_smoke.LINES_WITH, "three", log).stdout.strip() == "0"
    assert _said_by(runs_smoke.LINES_WITH, "one", tmp_path / "gone").returncode != 0

    me = pwd.getpwuid(os.getuid()).pw_name
    assert int(_said_by(runs_smoke.ACCOUNT_PROCESSES, me).stdout) >= 1
    assert _said_by(runs_smoke.ACCOUNT_PROCESSES, "no-such-account").returncode != 0


def _program(tmp_path, name, answers):
    """A stand-in for one host command: it prints what `answers` names by the
    command's own words, and fails for every other word."""
    path = tmp_path / name
    path.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"answers = json.loads({json.dumps(answers)!r})\n"
        "said = answers.get(' '.join(sys.argv[1:]))\n"
        "sys.exit(1) if said is None else print(said)\n"
    )
    path.chmod(0o700)


def test_the_drive_calls_the_port_the_host_publishes_runs_at(tmp_path):
    import runs_smoke

    settings = tmp_path / "romper.toml"
    example = Path(runs_smoke.CHECKOUT, "config/romper.example.toml").read_text()
    settings.write_text(example.replace("runs_https = 8445", "runs_https = 9000"))
    answer = json.dumps({"Self": {"DNSName": "node."}, "BackendState": "Running"})
    _program(tmp_path, "tailscale", {"status --json": answer})
    here = "import pathlib, romper.provision.host as h; "
    here += f"h.SETTINGS = pathlib.Path({str(settings)!r})\n"

    done = subprocess.run(
        [sys.executable, "-c", here + textwrap.dedent(runs_smoke.URL)],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
    )

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"url": "https://node:9000"}


def test_another_serve_entry_may_not_change_behind_the_same_port(tmp_path):
    """The operator's own entry has to survive whole. A port that is still
    published and now leads somewhere else did not survive."""
    import runs_smoke

    def config(target, *, romper=True):
        ports = {"443": target} | ({"8445": "unix:/run/romper"} if romper else {})
        return {
            "TCP": {port: {"HTTPS": True} for port in ports},
            "Web": {
                f"node:{port}": {"Handlers": {"/": {"Proxy": to}}}
                for port, to in ports.items()
            },
        }

    def reading(which, served):
        _program(tmp_path, "tailscale", {"serve status --json": json.dumps(served)})
        done = _said_by(runs_smoke.SERVE_PORTS, which, settings, path=tmp_path)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    settings = tmp_path / "romper.toml"
    settings.write_text("")
    mine = config("http://127.0.0.1:3000")
    before = reading("other", mine)
    assert reading("other", config("http://127.0.0.1:3000", romper=False)) == before
    assert reading("other", config("http://127.0.0.1:4000")) != before
    assert "3000" not in before
    assert reading("romper", mine) == "1 8445"
    settings.write_text("[ports]\nmcp_https = 443\nruns_https = 9000\n")
    assert reading("romper", mine) == "1 443"
    settings.write_text("")
    assert reading("romper", {}) == "0"
    assert reading("other", {}) == reading("other", {"TCP": {}, "Web": {}})


def test_the_firewall_is_held_to_its_rules_and_not_to_its_words(tmp_path):
    """A table that lost a rule and still names its address elsewhere is not
    the table the setup loaded. Counters, handles and the ports of open
    displays move by themselves."""
    import runs_smoke

    def table(*rules, handle=1, displays=()):
        return {
            "nftables": [
                {"metainfo": {}},
                {"table": {"name": "romper", "handle": handle, "comment": "plan"}},
                {"set": {"name": "display_ports", "elem": list(displays)}},
                *(
                    {"rule": {"handle": handle + n, "expr": rule}}
                    for n, rule in enumerate(rules)
                ),
            ]
        }

    def reading(loaded):
        listed = "table inet other\n" + ("table inet romper" if loaded else "")
        answers = {"list tables": listed}
        if loaded:
            answers["-j -s list table inet romper"] = json.dumps(loaded)
        _program(tmp_path, "nft", answers)
        done = _said_by(runs_smoke.FIREWALL_RULES, path=tmp_path)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    accept, reject = [{"accept": None}], [{"match": "100.64.0.0/10"}, {"reject": None}]
    before = reading(table(accept, reject))
    assert before.startswith("rules 2 ")
    assert reading(table(accept, reject, handle=9, displays=[8790])) == before
    assert reading(table(accept)) != before
    assert reading(table(reject, accept)) != before
    assert reading(None) == ""


@pytest.mark.parametrize("gone", ["snapshot", "recording"])
def test_nothing_left_to_lose_is_no_proof_that_it_survived(tmp_path, gone):
    """A host whose completed runs have no snapshot, or whose recordings have
    no file, reads the same before and after whatever the uninstall does."""
    import runs_smoke

    paths = _readback_fixture(tmp_path)
    source = {
        "snapshot": runs_smoke.COMPLETED_RUNS,
        "recording": runs_smoke.ARTIFACT_FILES,
    }[gone]
    assert _said_by(source, paths["database"], paths["runs"]).returncode == 0

    [run] = [one for one in Path(paths["runs"]).iterdir() if one.is_dir()]
    if gone == "snapshot":
        shutil.rmtree(run / "snapshots.git" / "refs" / "romper")
    else:
        (run / "artifacts" / "proof.mp4").write_bytes(b"other")

    assert _said_by(source, paths["database"], paths["runs"]).returncode != 0


@pytest.mark.parametrize("lost", ["the folder", "its refs"])
def test_a_snapshot_store_that_does_not_answer_is_no_reading(tmp_path, lost):
    """A run whose folder was cleaned away has nothing left to lose. A store
    that is there and does not answer would read the same on both sides."""
    import sqlite3

    import runs_smoke

    paths = _readback_fixture(tmp_path)
    [run] = [one for one in Path(paths["runs"]).iterdir() if one.is_dir()]
    with sqlite3.connect(paths["database"]) as conn:
        held = conn.execute("SELECT * FROM runs").fetchone()
        named = [column[1] for column in conn.execute("PRAGMA table_info(runs)")]
        copy = [
            "other" if n == "run_id" else v for n, v in zip(named, held, strict=True)
        ]
        marks = ", ".join("?" * len(copy))
        conn.execute(f"INSERT INTO runs VALUES ({marks})", copy)
    if lost == "its refs":
        (run.parent / "other" / "snapshots.git").mkdir(parents=True)

    done = _said_by(runs_smoke.COMPLETED_RUNS, paths["database"], paths["runs"])

    assert (done.returncode == 0) is (lost == "the folder"), done.stderr
    if lost == "the folder":
        assert done.stdout.startswith("completed runs: 1 at its commit of 2 ")


def test_the_command_must_list_the_runs_the_store_holds(tmp_path):
    """As many runs is not the same runs."""
    import runs_smoke

    paths = _readback_fixture(tmp_path)

    def reading(answer):
        _program(tmp_path, "romper", {"run list --json": answer} if answer else {})
        return _said_by(
            runs_smoke.STORE_AND_LIST, paths["database"], tmp_path / "romper"
        )

    same = reading(json.dumps({"runs": [{"run_id": "readbackcompleted"}]}))
    assert same.stdout.strip() == "store 1 listed 1"
    # The same wrong list on both sides must not read as a survival.
    other = reading(json.dumps({"runs": [{"run_id": "another"}]}))
    assert other.returncode != 0 and other.stdout == ""
    assert reading(None).returncode != 0


@pytest.mark.parametrize("lost", ["store rows", "usage ledger", "run usage"])
def test_a_reading_that_may_grow_with_the_uninstall_may_not_shrink(monkeypatch, lost):
    """The uninstall settles a run, which adds rows. Rows it lost are lost,
    and their smaller number is no baseline for the reinstall."""
    import runs_smoke

    monkeypatch.setenv("reuse_expected", "1")
    host = FakeUninstallHost(shrinks={lost})
    report = runs_smoke.Report()

    runs_smoke.uninstall_phase(host, runs_smoke.pre_uninstall(host), report)

    failed = [c.name for c in report.checks if c.verdict is runs_smoke.Verdict.FAIL]
    assert failed == [f"uninstall {lost}"]


def test_a_host_with_no_usage_of_a_run_cannot_show_that_it_survived(monkeypatch):
    import runs_smoke

    host = FakeUninstallHost()
    host.usage = "run turns 0 tokens 0 0 0 0"
    report = runs_smoke.Report()

    runs_smoke.uninstall_phase(host, runs_smoke.pre_uninstall(host), report)

    [said] = [c for c in report.checks if c.name == "reinstall run usage"]
    assert said.verdict is runs_smoke.Verdict.INCONCLUSIVE


def test_the_usage_of_runs_is_told_from_the_usage_of_the_desktop(tmp_path):
    """The ledger holds both. Only the turns the run service delivered say
    that the reinstall kept what it holds of runs."""
    import sqlite3

    import runs_smoke
    from test_runs_transitions import AT, _store

    from romper.usage.store import SCHEMA

    layout, _ = _store(tmp_path)
    turn = {"run_id": "r1", "agent": "claude", "model": "m", "timestamp": AT}
    turn |= {"observed_at": AT, "input": 1, "output": 2}
    turn |= {"cache_read": 0, "cache_write": 0}
    with sqlite3.connect(layout.database) as conn:
        for number, state in enumerate(("delivered", "pending"), 1):
            row = turn | {"event_id": state, "turn_id": number, "state": state}
            names, marks = ", ".join(row), ", ".join("?" * len(row))
            conn.execute(
                f"INSERT INTO usage_outbox ({names}) VALUES ({marks})",
                list(row.values()),
            )
    usage = tmp_path / "usage.sqlite3"
    with sqlite3.connect(usage) as conn:
        conn.executescript(SCHEMA)
        for event in ("desktop", "delivered"):
            conn.execute(
                "INSERT INTO events VALUES ('m', 'claude', ?, 'm', ?, 1, 2, 0, 0, ?,"
                " NULL)",
                (event, AT, AT),
            )

    def reading():
        done = _said_by(runs_smoke.RUN_USAGE, layout.database, usage)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    assert reading() == "run turns 1 tokens 1 2 0 0"
    with sqlite3.connect(usage) as conn:
        conn.execute("DELETE FROM events WHERE event_id = 'delivered'")
    assert reading() == "run turns 0 tokens 0 0 0 0"


@pytest.mark.parametrize(
    ("install", "lost", "same"),
    [
        ([], "romper-codex-bwrap", True),
        (["codex"], "romper-codex-bwrap", False),
        ([], "romper-run-bwrap", False),
        # Both of these name every app.
        ("all", "romper-codex-bwrap", False),
        (None, "romper-codex-bwrap", False),
    ],
)
def test_an_app_added_by_hand_is_no_line_the_setup_must_bring_back(
    tmp_path, install, lost, same
):
    """An uninstall takes every app's sandbox profile, and a setup brings back
    those of the apps the settings name. A Codex added with `romper apps
    install` failed a reinstall that had lost nothing."""
    import runs_smoke

    settings = tmp_path / "romper.toml"
    named = "" if install is None else f"[apps]\ninstall = {json.dumps(install)}\n"
    settings.write_text(named)
    lines = [f"/etc/apparmor.d/romper-{one}-bwrap" for one in ("run", "codex")]
    owned = tmp_path / "owned"

    def read(held):
        owned.write_text("".join(f"{line}\n" for line in ["/opt/romper", *held]))
        return subprocess.run(
            [sys.executable, "-c", runs_smoke.LEDGERS, str(settings), str(owned)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    kept = [line for line in lines if not line.endswith(lost)]
    assert (read(lines) == read(kept)) is same


def test_the_reinstall_is_held_to_every_unit_ledger_and_serve_entry():
    """romper is more than its run service, and the setup has to bring all of
    it back."""
    import runs_smoke

    back = {entry.name: entry for entry in runs_smoke.RESTORED}
    units = back["romper units"]
    assert units.want.split() == ["active"] * 7
    assert {unit for unit in units.argv if unit.startswith("romper-")} == {
        f"romper-{one}.service"
        for one in ("desktop", "firewall", "mcp", "runs", "stream", "tunnel", "web")
    }
    for name in ("romper ledgers", "serve entries", "firewall rules"):
        assert back[name].want == runs_smoke.SAME
    assert back["romper ledgers"].argv[-4] == runs_smoke.SETTINGS
    assert back["romper ledgers"].argv[-3:] == tuple(
        f"/var/lib/romper/{one}" for one in ("owned", "accounts", "packages")
    )

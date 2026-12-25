"""One path for every run action, whoever asked for it.

A mutation is the same sequence every time: write the audit record before
anything happens, refuse what the request itself got wrong, then let the
manager probe the daemon's lock and commit. The command line, a REST route and
an MCP tool each call one function here and print or serialize what it returns,
so the three surfaces cannot drift apart and the audit log keeps one shape.

A read is the same shape without the record: the caller's scope first, because
it needs no read at all, then the run, then the run's own repository. The two
remote transports share these functions for the same reason they share the
mutations, and a read writes nothing, so it leaves no audit record.

Every function takes the caller, so the record names who asked and through
which door. Nothing here opens a layout, loads a config or writes to a
terminal: that is each surface's own work.
"""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO

from romper.runs import (
    GUI_UNAVAILABLE,
    MAX_PROMPT_BYTES,
    Caller,
    RunError,
    RunsConfig,
    Transport,
    check_idempotency_key,
    readiness,
    valid_idempotency_key,
    valid_repo_slug,
    valid_run_id,
)
from romper.runs.adapters import ADAPTERS
from romper.runs.artifacts import (
    ARTIFACT_ID_RE,
    ARTIFACT_NOT_FOUND,
    ARTIFACT_UNAVAILABLE,
    STATE_COMPLETE,
    open_artifact_file,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.authz import (
    RunAction,
    authorize,
    refusal,
    settled_state,
    turn_action,
)
from romper.runs.layout import RunsLayout, RunsMode
from romper.runs.manager import Created, LocalRunManager
from romper.runs.store import RUN_STATES, RUNS_PAGE_LIMIT, RunStore
from romper.runs.transitions import Action, RunState
from romper.runs.worktree import read_snapshot_diff

PROMPT_TOO_LONG = "prompt_too_long"


def _check_run_id(run_id: str) -> None:
    if not valid_run_id(run_id):
        raise RunError("invalid_run_id", "run id is invalid")


def _recorded_run_id(run_id: str) -> str | dict[str, int | str]:
    """The run id a record holds: the id itself, or its digest when the rules
    refuse it, because a refused id is a caller's own string."""
    return run_id if valid_run_id(run_id) else digest_text(run_id)


def _named_run(
    manager: LocalRunManager, *, run_id: str, deny: Callable[[str], None]
) -> dict[str, object]:
    """The run a mutation names, with its refusal recorded when there is none.

    A request that named no run of this root still leaves a record, because
    every mutating request does. `deny` writes it, and the record names no
    repository: a run the host has not got belongs to none.
    """
    if not valid_run_id(run_id):
        deny("invalid_run_id")
        _check_run_id(run_id)
    try:
        return manager.show(run_id)
    except RunError as error:
        if error.code == "run_not_found":
            deny(error.code)
        raise


def _prompt_fits(prompt: str) -> bool:
    return len(prompt.encode("utf-8")) <= MAX_PROMPT_BYTES


def _prompt_refusal() -> RunError:
    """One bound for every surface, so a prompt the CLI takes is a prompt REST
    takes. The message carries the limit and nothing from the request."""
    return RunError(
        PROMPT_TOO_LONG,
        f"prompt is longer than {MAX_PROMPT_BYTES} bytes",
    )


def authorized_run(
    layout: RunsLayout, *, action: RunAction, run_id: str, caller: Caller
) -> dict[str, object]:
    """The run a read names, once its caller may read it.

    The scope is checked first, because it needs no read. Then the run is
    resolved, and its own repository is checked: a run of another repository
    answers `repo_not_allowed` and one that does not exist answers
    `run_not_found`, so a caller that already holds an id can tell the two
    apart (5.3).

    It is public because an event stream resolves its run here too, and then
    reads the events itself for as long as the connection lasts.
    """
    authorize(caller, action, None)
    _check_run_id(run_id)
    run = RunStore(layout).show_run(run_id)
    authorize(caller, action, str(run["repo"]))
    return run


def read_run(layout: RunsLayout, *, run_id: str, caller: Caller) -> dict[str, object]:
    """One run with its turns and its events, as `run show --json` prints
    it."""
    return authorized_run(layout, action=RunAction.GET, run_id=run_id, caller=caller)


def read_events(
    layout: RunsLayout, *, run_id: str, after_seq: int, limit: int, caller: Caller
) -> dict[str, object]:
    """One page of a run's events, as `run events --json` prints it. The
    store holds the range each of the two numbers may take."""
    run = authorized_run(layout, action=RunAction.EVENTS, run_id=run_id, caller=caller)
    return RunStore(layout).events_page(
        str(run["run_id"]), after_seq=after_seq, limit=limit
    )


def read_diff(layout: RunsLayout, *, run_id: str, caller: Caller) -> dict[str, object]:
    """The file changes and the patch of a settled run, read from the trusted
    snapshot and never from a worker's checkout."""
    run = authorized_run(layout, action=RunAction.DIFF, run_id=run_id, caller=caller)
    return read_snapshot_diff(layout, run)


def read_artifacts(
    layout: RunsLayout, *, run_id: str, caller: Caller
) -> dict[str, object]:
    """Every artifact one run left, as `run artifacts --json` prints it. No
    object carries a path: the bytes come only from the fetch below."""
    run = authorized_run(
        layout, action=RunAction.ARTIFACTS, run_id=run_id, caller=caller
    )
    return {"artifacts": RunStore(layout).list_artifacts(str(run["run_id"]))}


@dataclass(frozen=True)
class ArtifactFile:
    """One artifact a caller may have: what it is, and the file itself.

    The file is open and verified, and the surface that streams or copies the
    bytes reads it as it is: no path of this host reaches a client, and no
    second open can be given another file. The surface closes `handle`.
    `name` is the file name for a copy a caller asked to keep, and `size` is
    what that one read holds.
    """

    artifact: dict[str, object]
    media_type: str
    name: str
    size: int
    handle: BinaryIO


def read_artifact_file(
    layout: RunsLayout, *, run_id: str, artifact_id: str, caller: Caller
) -> ArtifactFile:
    """The one file of one artifact, once its caller may read that run.

    A fetch passes the gate the listing passes, and then the artifact's own
    state: only a `complete` artifact is a finished file, so a recording or a
    failed one answers `artifact_unavailable` with its state rather than a
    partial file (4.7). The media type comes from the row, which took it from
    the fixed table, and never from the file.
    """
    run = authorized_run(
        layout, action=RunAction.ARTIFACTS, run_id=run_id, caller=caller
    )
    if not ARTIFACT_ID_RE.fullmatch(artifact_id):
        raise RunError("invalid_request", "artifact id is invalid")
    record = RunStore(layout).read_artifact(str(run["run_id"]), artifact_id)
    if record is None:
        raise RunError(ARTIFACT_NOT_FOUND, "artifact was not found")
    name = str(record.pop("name"))
    if record["state"] != STATE_COMPLETE:
        raise RunError(
            ARTIFACT_UNAVAILABLE,
            "artifact is not a finished file",
            state=str(record["state"]),
        )
    handle = open_artifact_file(layout, run_id=str(run["run_id"]), name=name)
    try:
        size = os.fstat(handle.fileno()).st_size
    except BaseException:
        handle.close()
        raise
    return ArtifactFile(
        artifact=record,
        media_type=str(record["media_type"]),
        name=name,
        size=size,
        handle=handle,
    )


def agent_reports(
    layout: RunsLayout, config: RunsConfig, *, caller: Caller
) -> list[readiness.AgentReport]:
    """Every agent's readiness, probed once.

    Each call probes: there is no cache, so the answer is about the root as it
    stands. The command line renders the reports as text and a remote caller
    gets `read_agents`, which is their JSON form; both carry a missing
    prerequisite as its code alone.
    """
    authorize(caller, RunAction.AGENTS, None)
    return readiness.report(
        layout,
        config,
        active=RunStore(layout).active_counts(),
        allow_account_probe=caller.transport is Transport.CLI,
    )


def read_agents(
    layout: RunsLayout, config: RunsConfig, *, caller: Caller
) -> dict[str, object]:
    """Which agents this root could run now, one row per adapter.

    A row carries kinds, versions, capabilities, slot counts and the reasons a
    worker could not start. The serializer's own allowlist is what keeps a
    path, a credential or a fact about this host out of it.
    """
    reports = agent_reports(layout, config, caller=caller)
    return {"agents": [one.as_json() for one in reports]}


def read_runs(
    layout: RunsLayout, *, repo: str | None, state: str | None, caller: Caller
) -> dict[str, object]:
    """One page of runs, newest first, filtered in SQL to the repositories
    this caller may see at all. A filter outside them is `repo_not_allowed`,
    so a caller cannot learn which repositories the host has."""
    if state is not None and state not in RUN_STATES:
        raise RunError("invalid_request", "state is not a run state")
    authorize(caller, RunAction.LIST, repo)
    grant = caller.grant
    page = RunStore(layout).list_runs(
        repo=repo,
        state=state,
        repos=None if grant is None else grant.repos,
        limit=RUNS_PAGE_LIMIT,
    )
    return {"runs": page.runs, "has_more": page.has_more}


def _no_screen(
    layout: RunsLayout, config: RunsConfig, *, agent: str, gui: bool
) -> RunError | None:
    """Why this root gives this request no display of its own, or None.

    Every reason a screen is refused is here, so each one is refused where the
    run was asked for: before anything is stored, with the reason in the
    create's own audit record. A display and the data it leaves are a second
    kind of resource on the host, so the request alone does not earn one (O5).
    """
    if not gui:
        return None
    if not config.gui.enabled:
        return RunError(
            GUI_UNAVAILABLE, "this root gives no run a display of its own (runs.gui)"
        )
    if layout.mode is RunsMode.LOCAL:
        # A display is a systemd unit running as the run account, and a local
        # root has neither. The driver holds the same line at the acquire,
        # because that is where the display is taken.
        return RunError(
            GUI_UNAVAILABLE, "a local root has no display unit to give a run (runs.gui)"
        )
    if not ADAPTERS[config.agent(agent).worker].gui:
        return RunError(GUI_UNAVAILABLE, "the run's adapter has no GUI support")
    return None


def create(
    layout: RunsLayout,
    config: RunsConfig,
    *,
    repo: str,
    agent: str,
    prompt: str,
    idempotency_key: str | None,
    wait: bool,
    caller: Caller,
    gui: bool = False,
) -> Created:
    """Queue a new run of one configured repository.

    Every refusal is recorded before it is raised, so a request that stored
    nothing still left a line. The worker this run would use is checked before
    anything is stored, so a run that could never start is refused where it was
    asked for.
    """
    audit = RunsAudit(layout)
    # What the caller may do comes before what the host has: a token without
    # the scope learns nothing about this host's repositories.
    unauthorized = refusal(caller, RunAction.CREATE, repo)
    configured = config.repos.get(repo)
    key_valid = idempotency_key is None or valid_idempotency_key(idempotency_key)
    fits = _prompt_fits(prompt)
    no_screen = _no_screen(layout, config, agent=agent, gui=gui)
    not_ready: RunError | None = None
    if (
        unauthorized is None
        and configured is not None
        and key_valid
        and fits
        and no_screen is None
    ):
        try:
            readiness.check_ready_to_create(layout, config, agent)
        except RunError as error:
            not_ready = error
    reason = (
        unauthorized.code
        if unauthorized is not None
        else "repo_not_allowed"
        if configured is None
        else "invalid_idempotency_key"
        if not key_valid
        else PROMPT_TOO_LONG
        if not fits
        else no_screen.code
        if no_screen is not None
        else not_ready.code
        if not_ready is not None
        else None
    )
    try:
        if reason is None:
            audit_time = audit.record_create(
                repo=configured.slug,
                agent=agent,
                prompt=prompt,
                idempotency_key=idempotency_key,
                caller=caller,
            )
        else:
            audit.record_denied_create(
                # A slug the config does not name is still a caller's string,
                # so the record holds its digest unless it is a valid slug.
                repo=repo if valid_repo_slug(repo) else digest_text(repo),
                agent=agent,
                prompt=prompt,
                reason=reason,
                idempotency_key=idempotency_key,
                caller=caller,
            )
            audit_time = ""
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None
    if unauthorized is not None:
        raise unauthorized
    if configured is None:
        raise RunError("repo_not_allowed", "repository is not allowed")
    if not key_valid:
        check_idempotency_key(idempotency_key)
    if not fits:
        raise _prompt_refusal()
    if no_screen is not None:
        raise no_screen
    if not_ready is not None:
        raise not_ready
    return LocalRunManager(layout).create(
        repo=configured,
        agent=agent,
        worker=config.agent(agent).worker,
        prompt=prompt,
        gui=gui,
        audit_time=audit_time,
        idempotency_key=idempotency_key,
        wait=wait,
        actor=caller.actor,
    )


@contextmanager
def _recording_denial(
    layout: RunsLayout, *, action: str, run_id: str, repo: str, caller: Caller
) -> Iterator[None]:
    """Record the code the manager refused a request for, then let it raise.

    Every refusal of a mutating request leaves a denied record beside the
    request's own one. A refusal decided here is the request's own record; one
    the manager raises comes after that record, so only the attempt knows the
    code (3C-A1-7).

    An error that carries the run's own state is how the run or the turn
    ended, not a refusal of this request: a wait reports that after the
    request was accepted and stored.
    """
    try:
        yield
    except RunError as error:
        if error.run is None:
            try:
                RunsAudit(layout).record_denied(
                    action=action,
                    run_id=run_id,
                    repo=repo,
                    reason=error.code,
                    caller=caller,
                )
            except (OSError, ValueError):
                raise RunError(
                    "audit_unavailable", "audit log could not be written safely"
                ) from None
        raise


def _control_record(
    layout: RunsLayout,
    *,
    action: RunAction,
    run_id: str,
    repo: str | None,
    caller: Caller,
    reason: str | None,
) -> str:
    """One stop or interrupt record, written where a refusal is still
    undecided, so a log that cannot be written stops the request."""
    try:
        return RunsAudit(layout).record_control(
            action=action.value,
            run_id=_recorded_run_id(run_id),
            repo=repo,
            caller=caller,
            reason=reason,
        )
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None


def _record_control(
    layout: RunsLayout,
    manager: LocalRunManager,
    *,
    action: RunAction,
    run_id: str,
    caller: Caller,
) -> tuple[str, str]:
    """The record a stop or an interrupt writes before it asks for anything,
    and the repository of the run it names.

    The run is read first, because the record names the repository the run
    belongs to and the caller is judged against it. A run of a repository the
    caller may not reach is refused, and the refusal is recorded before it is
    raised. A request that named no run at all is recorded too, with no
    repository to name.
    """
    run = _named_run(
        manager,
        run_id=run_id,
        deny=lambda reason: _control_record(
            layout,
            action=action,
            run_id=run_id,
            repo=None,
            caller=caller,
            reason=reason,
        ),
    )
    repo = str(run["repo"])
    unauthorized = refusal(caller, action, repo)
    audit_time = _control_record(
        layout,
        action=action,
        run_id=run_id,
        repo=repo,
        caller=caller,
        reason=None if unauthorized is None else unauthorized.code,
    )
    if unauthorized is not None:
        raise unauthorized
    return audit_time, repo


def stop(
    layout: RunsLayout, *, run_id: str, caller: Caller, wait: bool
) -> dict[str, object]:
    """Ask the run to stop. With `wait` the answer is the settled run."""
    manager = LocalRunManager(layout)
    _, repo = _record_control(
        layout, manager, action=RunAction.STOP, run_id=run_id, caller=caller
    )
    with _recording_denial(
        layout, action=RunAction.STOP.value, run_id=run_id, repo=repo, caller=caller
    ):
        return manager.stop(run_id, wait=wait)


def interrupt(
    layout: RunsLayout, *, run_id: str, caller: Caller, wait: bool
) -> dict[str, object]:
    """Ask the active turn to end. With `wait` the answer is the settled
    turn."""
    manager = LocalRunManager(layout)
    audit_time, repo = _record_control(
        layout, manager, action=RunAction.INTERRUPT, run_id=run_id, caller=caller
    )
    with _recording_denial(
        layout,
        action=RunAction.INTERRUPT.value,
        run_id=run_id,
        repo=repo,
        caller=caller,
    ):
        return manager.interrupt(run_id, audit_time=audit_time, wait=wait)


def _turn_record(
    layout: RunsLayout,
    *,
    action: str,
    run_id: str,
    repo: str | None,
    prompt: str,
    idempotency_key: str | None,
    caller: Caller,
    reason: str | None,
) -> str:
    """One turn record, with the prompt as a digest, written while the
    request's own refusal is still undecided."""
    try:
        return RunsAudit(layout).record_turn(
            action=action,
            run_id=_recorded_run_id(run_id),
            repo=repo,
            prompt=prompt,
            idempotency_key=idempotency_key,
            reason=reason,
            caller=caller,
        )
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None


def _turn_run(
    layout: RunsLayout,
    manager: LocalRunManager,
    *,
    action: str,
    run_id: str,
    prompt: str,
    idempotency_key: str | None,
    caller: Caller,
) -> dict[str, object]:
    """The run one more turn is asked of, with the refusal recorded when the
    host has no such run."""
    return _named_run(
        manager,
        run_id=run_id,
        deny=lambda reason: _turn_record(
            layout,
            action=action,
            run_id=run_id,
            repo=None,
            prompt=prompt,
            idempotency_key=idempotency_key,
            caller=caller,
            reason=reason,
        ),
    )


def _record_turn(
    layout: RunsLayout,
    *,
    action: str,
    authorized: RunAction,
    run: dict[str, object],
    prompt: str,
    idempotency_key: str | None,
    caller: Caller,
) -> str:
    """The record one more turn of an existing run writes before it asks for
    anything, and the three refusals that record names: a caller the matrix
    refuses, a key the store would not take, and a prompt past the bound. All
    three are decided before the store is touched, and authorization is
    decided before the key is read, so a stale key cannot outlive a scope the
    token has lost."""
    run_id = str(run["run_id"])
    repo = str(run["repo"])
    unauthorized = refusal(caller, authorized, repo)
    key_valid = idempotency_key is None or valid_idempotency_key(idempotency_key)
    fits = _prompt_fits(prompt)
    reason = (
        unauthorized.code
        if unauthorized is not None
        else "invalid_idempotency_key"
        if not key_valid
        else PROMPT_TOO_LONG
        if not fits
        else None
    )
    audit_time = _turn_record(
        layout,
        action=action,
        run_id=run_id,
        repo=repo,
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
        reason=reason,
    )
    # The record goes first, so even a request refused before the daemon is
    # probed leaves one.
    if unauthorized is not None:
        raise unauthorized
    if not key_valid:
        check_idempotency_key(idempotency_key)
    if not fits:
        raise _prompt_refusal()
    return audit_time


def queue_turn(
    layout: RunsLayout,
    *,
    action: Action,
    run_id: str,
    prompt: str,
    idempotency_key: str | None,
    wait: bool,
    caller: Caller,
) -> dict[str, object]:
    """Queue one more turn of a run: a message behind the turn that runs, or a
    resume of a run that settled.

    Which of the two it is depends on the run's state, and so does the scope it
    needs. The caller is judged twice for that reason: once on the run this
    request read, which refuses early and cheaply, and once inside the write
    transaction on the run that transaction read. The second check is the
    authority, because a run that settles in between turns a message into a
    resume, and writes nothing when the caller may not ask for one.
    """
    manager = LocalRunManager(layout)
    run = _turn_run(
        layout,
        manager,
        action=action.value,
        run_id=run_id,
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
    )
    repo = str(run["repo"])
    audit_time = _record_turn(
        layout,
        action=action.value,
        authorized=turn_action(action, settled=settled_state(run["state"])),
        run=run,
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
    )

    def check_state(state: RunState) -> None:
        authorize(caller, turn_action(action, settled=settled_state(state)), repo)

    with _recording_denial(
        layout, action=action.value, run_id=run_id, repo=repo, caller=caller
    ):
        return manager.queue_turn(
            action=action,
            run_id=run_id,
            prompt=prompt,
            audit_time=audit_time,
            wait=wait,
            actor=caller.actor,
            idempotency_key=idempotency_key,
            check_state=check_state,
        )


def steer(
    layout: RunsLayout,
    *,
    run_id: str,
    prompt: str,
    idempotency_key: str | None,
    wait: bool,
    caller: Caller,
) -> dict[str, object]:
    """Steer the turn that runs now. With `wait` the answer is the worker's,
    and without it the steer this request committed."""
    manager = LocalRunManager(layout)
    run = _turn_run(
        layout,
        manager,
        action=RunAction.STEER.value,
        run_id=run_id,
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
    )
    audit_time = _record_turn(
        layout,
        action=RunAction.STEER.value,
        authorized=RunAction.STEER,
        run=run,
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
    )
    with _recording_denial(
        layout,
        action=RunAction.STEER.value,
        run_id=run_id,
        repo=str(run["repo"]),
        caller=caller,
    ):
        return manager.steer(
            run_id=run_id,
            prompt=prompt,
            audit_time=audit_time,
            wait=wait,
            actor=caller.actor,
            idempotency_key=idempotency_key,
        )

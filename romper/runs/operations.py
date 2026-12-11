"""One path for every run mutation, whoever asked for it.

A mutation is the same sequence every time: write the audit record before
anything happens, refuse what the request itself got wrong, then let the
manager probe the daemon's lock and commit. The command line, a REST route and
an MCP tool each call one function here and print or serialize what it returns,
so the three surfaces cannot drift apart and the audit log keeps one shape.

Every function takes the caller, so the record names who asked and through
which door. Nothing here opens a layout, loads a config or writes to a
terminal: that is each surface's own work.
"""

from romper.runs import (
    MAX_PROMPT_BYTES,
    Caller,
    RunError,
    RunsConfig,
    check_idempotency_key,
    readiness,
    valid_idempotency_key,
    valid_repo_slug,
    valid_run_id,
)
from romper.runs.audit import RunsAudit, digest_text
from romper.runs.authz import (
    RunAction,
    authorize,
    refusal,
    settled_state,
    turn_action,
)
from romper.runs.layout import RunsLayout
from romper.runs.manager import Created, LocalRunManager
from romper.runs.transitions import Action, RunState

PROMPT_TOO_LONG = "prompt_too_long"


def _check_run_id(run_id: str) -> None:
    if not valid_run_id(run_id):
        raise RunError("invalid_run_id", "run id is invalid")


def _prompt_fits(prompt: str) -> bool:
    return len(prompt.encode("utf-8")) <= MAX_PROMPT_BYTES


def _prompt_refusal() -> RunError:
    """One bound for every surface, so a prompt the CLI takes is a prompt REST
    takes. The message carries the limit and nothing from the request."""
    return RunError(
        PROMPT_TOO_LONG,
        f"prompt is longer than {MAX_PROMPT_BYTES} bytes",
    )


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
    not_ready: RunError | None = None
    if unauthorized is None and configured is not None and key_valid and fits:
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
    if not_ready is not None:
        raise not_ready
    return LocalRunManager(layout).create(
        repo=configured,
        agent=agent,
        prompt=prompt,
        audit_time=audit_time,
        idempotency_key=idempotency_key,
        wait=wait,
        actor=caller.actor,
    )


def _record_control(
    layout: RunsLayout,
    manager: LocalRunManager,
    *,
    action: RunAction,
    run_id: str,
    caller: Caller,
) -> str:
    """The record a stop or an interrupt writes before it asks for anything.

    The run is read first, because the record names the repository the run
    belongs to and the caller is judged against it. A run of a repository the
    caller may not reach is refused, and the refusal is recorded before it is
    raised.
    """
    repo = str(manager.show(run_id)["repo"])
    unauthorized = refusal(caller, action, repo)
    try:
        audit_time = RunsAudit(layout).record_control(
            action=action.value,
            run_id=run_id,
            repo=repo,
            caller=caller,
            reason=None if unauthorized is None else unauthorized.code,
        )
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None
    if unauthorized is not None:
        raise unauthorized
    return audit_time


def stop(
    layout: RunsLayout, *, run_id: str, caller: Caller, wait: bool
) -> dict[str, object]:
    """Ask the run to stop. With `wait` the answer is the settled run."""
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    _record_control(
        layout, manager, action=RunAction.STOP, run_id=run_id, caller=caller
    )
    return manager.stop(run_id, wait=wait)


def interrupt(
    layout: RunsLayout, *, run_id: str, caller: Caller, wait: bool
) -> dict[str, object]:
    """Ask the active turn to end. With `wait` the answer is the settled
    turn."""
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    audit_time = _record_control(
        layout, manager, action=RunAction.INTERRUPT, run_id=run_id, caller=caller
    )
    return manager.interrupt(run_id, audit_time=audit_time, wait=wait)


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
    try:
        audit_time = RunsAudit(layout).record_turn(
            action=action,
            run_id=run_id,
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
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    run = manager.show(run_id)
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
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    audit_time = _record_turn(
        layout,
        action=RunAction.STEER.value,
        authorized=RunAction.STEER,
        run=manager.show(run_id),
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
    )
    return manager.steer(
        run_id=run_id,
        prompt=prompt,
        audit_time=audit_time,
        wait=wait,
        actor=caller.actor,
        idempotency_key=idempotency_key,
    )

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
from romper.runs.layout import RunsLayout
from romper.runs.manager import LocalRunManager
from romper.runs.transitions import Action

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
) -> dict[str, object]:
    """Queue a new run of one configured repository.

    Every refusal is recorded before it is raised, so a request that stored
    nothing still left a line. The worker this run would use is checked before
    anything is stored, so a run that could never start is refused where it was
    asked for.
    """
    audit = RunsAudit(layout)
    configured = config.repos.get(repo)
    key_valid = idempotency_key is None or valid_idempotency_key(idempotency_key)
    fits = _prompt_fits(prompt)
    not_ready: RunError | None = None
    if configured is not None and key_valid and fits:
        try:
            readiness.check_ready_to_create(layout, config, agent)
        except RunError as error:
            not_ready = error
    reason = (
        "repo_not_allowed"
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
    )


def _record_control(
    layout: RunsLayout,
    manager: LocalRunManager,
    *,
    action: str,
    run_id: str,
    caller: Caller,
) -> str:
    """The record a stop or an interrupt writes before it asks for anything.
    The run is read first, because the record names the repository the run
    belongs to."""
    repo = str(manager.show(run_id)["repo"])
    try:
        return RunsAudit(layout).record_control(
            action=action, run_id=run_id, repo=repo, caller=caller
        )
    except (OSError, ValueError):
        raise RunError(
            "audit_unavailable", "audit log could not be written safely"
        ) from None


def stop(layout: RunsLayout, *, run_id: str, caller: Caller) -> dict[str, object]:
    """Ask the run to stop and wait for it to settle."""
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    _record_control(layout, manager, action="stop", run_id=run_id, caller=caller)
    return manager.stop(run_id)


def interrupt(layout: RunsLayout, *, run_id: str, caller: Caller) -> dict[str, object]:
    """Ask the active turn to end and wait for it to settle."""
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    audit_time = _record_control(
        layout, manager, action="interrupt", run_id=run_id, caller=caller
    )
    return manager.interrupt(run_id, audit_time=audit_time)


def _record_turn(
    layout: RunsLayout,
    manager: LocalRunManager,
    *,
    action: str,
    run_id: str,
    prompt: str,
    idempotency_key: str | None,
    caller: Caller,
) -> str:
    """The record one more turn of an existing run writes before it asks for
    anything, and the two refusals that record names: a key the store would not
    take, and a prompt past the bound. Both are the request's own fault, so
    both are refused before the store is touched."""
    repo = str(manager.show(run_id)["repo"])
    key_valid = idempotency_key is None or valid_idempotency_key(idempotency_key)
    fits = _prompt_fits(prompt)
    reason = (
        "invalid_idempotency_key"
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
    resume of a run that settled."""
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    audit_time = _record_turn(
        layout,
        manager,
        action=action.value,
        run_id=run_id,
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
    )
    return manager.queue_turn(
        action=action,
        run_id=run_id,
        prompt=prompt,
        audit_time=audit_time,
        wait=wait,
        idempotency_key=idempotency_key,
    )


def steer(
    layout: RunsLayout,
    *,
    run_id: str,
    prompt: str,
    idempotency_key: str | None,
    caller: Caller,
) -> dict[str, object]:
    """Steer the turn that runs now, and wait for the worker's answer."""
    _check_run_id(run_id)
    manager = LocalRunManager(layout)
    audit_time = _record_turn(
        layout,
        manager,
        action="steer",
        run_id=run_id,
        prompt=prompt,
        idempotency_key=idempotency_key,
        caller=caller,
    )
    return manager.steer(
        run_id=run_id,
        prompt=prompt,
        audit_time=audit_time,
        idempotency_key=idempotency_key,
    )

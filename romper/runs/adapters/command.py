"""Start a pinned stdio command with the mounts named by its adapter row."""

import os
import subprocess
from contextlib import ExitStack

from romper.runs import RunError, credentials, launcher
from romper.runs.adapters.base import (
    AdapterSpec,
    BoundData,
    LaunchContext,
    credential_target,
)
from romper.runs.adapters.hermes import Runtime


def start_command(
    spec: AdapterSpec,
    ctx: LaunchContext,
    arguments: tuple[str, ...],
    *,
    prompt: str | None = None,
    interrupt_fd: int | None = None,
    prompt_stdin: bool = False,
) -> subprocess.Popen[bytes]:
    if ctx.pinned is None or ctx.settings is None:
        raise RunError("binary_mismatch", "the worker needs a pinned command")
    if ctx.sandbox is None:
        raise RunError("sandbox_unavailable", "the worker needs a sandbox")

    with ExitStack() as opened:
        pin = ctx.pinned
        program: int | Runtime
        if isinstance(pin, Runtime):
            program = pin
        else:
            program = launcher.open_command(
                pin.path, pin.sha256, ctx.layout.trusted_uid
            )
            opened.callback(os.close, program)
        prompt_fd = None
        if prompt is not None:
            prompt_fd = launcher._memfd_holding(prompt.encode("utf-8"), "romper-prompt")
            opened.callback(os.close, prompt_fd)
        bound_credentials = []
        target = credential_target(spec, ctx.settings)
        if target is None and spec.catalog_id is not None:
            raise RunError(
                "credential_channel_absent", "the worker has no credential file channel"
            )
        if target is not None:
            if not isinstance(target, BoundData):
                raise RunError(
                    "credential_missing", "the worker needs a bound credential"
                )
            credential = opened.enter_context(
                credentials.handover(ctx.layout, ctx.settings.agent)
            )
            for path, content in credentials.bound_files(credential, target):
                fd = launcher._memfd_holding(content, "romper-auth")
                opened.callback(os.close, fd)
                bound_credentials.append((path, fd))

        proc = launcher.start_worker(
            worktree=ctx.worktree,
            home_dir=ctx.home_dir,
            lock_fd=ctx.lock_fd,
            sandbox=ctx.sandbox,
            display=ctx.display,
            launch_command=launcher.CommandLaunch(
                program=program,
                arguments=arguments,
                session=ctx.thread_id or "",
                prompt_fd=prompt_fd,
                interrupt_fd=interrupt_fd,
                credentials=tuple(bound_credentials),
                prompt_stdin=prompt_stdin,
            ),
        )
        ctx.on_spawn(proc)
        return proc

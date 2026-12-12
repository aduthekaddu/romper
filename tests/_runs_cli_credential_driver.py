"""Test-only child bootstrap for the host's own run commands.

A run credential lives in `/etc/romper/secrets/runs/`, which root alone may
read or write, so Tier 1 reaches those commands the way
`tests/test_runs_host_layout.py` reaches the host layout: in a child process
that builds the host layout on a temporary root, with this test user standing
in for root. Nothing here touches `/etc/romper`. The real root gate is proven
without this bootstrap, by driving the installed CLI in
`tests/test_runs_credential_e2e.py`.

With `--swap-to`, one synthetic fault swaps the secrets directory for a
symlink to another directory between the open of that directory and the rename
that commits the credential.

With `--fail-the-sync`, one synthetic fault fails the `fsync` inside the write
of the temporary credential file, and that one alone. It is the window a failed
write or a failed sync leaves open: the typed value is on disk under a name
nothing publishes.

With `--no-uid-switch`, the uid switch a host launch makes is dropped. This
test user stands in for root and for the run account at once, so there is no
other account to drop to and `setpriv` would refuse a switch it has no
privilege to make. It is the same stand-in as the root gate, one step further
in: the readiness probe's own sandbox, which a host runs as `romper-run`. The
real switch is read back on the host at Tier 2A.
"""

import argparse
import json
import os
import pwd
import runpy
import sys
from pathlib import Path

SECRETS_PARTS = ("etc", "romper", "secrets", "runs")


def _install_host_root(root: Path) -> None:
    """Point `RunsLayout.host()` at a temporary root owned by this user, and
    drop the root gate, which has its own test."""
    from romper.commands import run as run_command
    from romper.runs.layout import RunsLayout

    original_host = RunsLayout.host.__func__
    run_user = pwd.getpwuid(os.getuid()).pw_name

    def host_on_temp_root(cls: type, **_: object) -> object:
        return original_host(cls, root=root, trusted_uid=os.getuid(), run_user=run_user)

    RunsLayout.host = classmethod(host_on_temp_root)  # type: ignore[method-assign]
    run_command._check_mode = lambda args: None  # type: ignore[assignment]


def _install_no_uid_switch() -> None:
    """Build the probe's sandbox argv with no uid switch in front of it."""
    from romper.runs import launcher

    launcher.setpriv_argv = lambda ids: []  # type: ignore[assignment]


def _install_no_systemd() -> None:
    from romper.runs import scopes

    scopes.launch_argv = lambda record, argv: list(argv)  # type: ignore[assignment]
    scopes.wait_invocation_id = lambda handle, record, timeout: None  # type: ignore[assignment]
    scopes._read_unit = lambda record, cgroup_root: scopes.Gone()  # type: ignore[assignment]


def _install_fail_the_sync() -> None:
    """Fail the sync inside the write of the temporary credential file, so a
    test can read what that write leaves behind.

    Only that one sync fails: the audit log's own writes happen before it and
    must go through, or the command would refuse for another reason.
    """
    from romper.runs import credentials

    original_write = credentials._write_temp_credential
    original_sync = os.fsync
    writing = [False]

    def wrapped_sync(fd: int) -> None:
        if writing[0]:
            raise OSError(5, "the credential could not be synced")
        original_sync(fd)

    def wrapped_write(dir_fd: int, payload: bytes) -> str:
        writing[0] = True
        try:
            return original_write(dir_fd, payload)
        finally:
            writing[0] = False

    os.fsync = wrapped_sync
    credentials._write_temp_credential = wrapped_write


def _install_swap_secrets_dir(observer: Path, secrets_dir: Path, decoy: Path) -> None:
    """Between the write of the temporary file and the rename, move the opened
    secrets directory aside and leave a symlink to another directory in its
    place."""
    from romper.runs import credentials

    original_write = credentials._write_temp_credential
    swapped = False

    def wrapped_write(dir_fd: int, payload: bytes) -> str:
        nonlocal swapped
        name = original_write(dir_fd, payload)
        if not swapped:
            swapped = True
            moved = secrets_dir.with_name(f"{secrets_dir.name}.moved")
            os.rename(secrets_dir, moved)
            os.symlink(decoy, secrets_dir)
            with observer.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "fault": "swap_secrets_dir",
                            "temp_name": name,
                            "moved": str(moved),
                            "decoy": str(decoy),
                        },
                        sort_keys=True,
                    )
                    + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
        return name

    credentials._write_temp_credential = wrapped_write


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw_argv:
        raise SystemExit("credential driver requires '--' before romper arguments")
    split_index = raw_argv.index("--")

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--romper-bin", type=Path, required=True)
    parser.add_argument("--swap-to", type=Path)
    parser.add_argument("--observer", type=Path)
    parser.add_argument("--no-uid-switch", action="store_true")
    parser.add_argument("--no-systemd", action="store_true")
    parser.add_argument("--fixture-idle-seconds", type=float)
    parser.add_argument("--fail-the-sync", action="store_true")
    parsed = parser.parse_args(raw_argv[:split_index])

    if not parsed.romper_bin.is_file() or not os.access(parsed.romper_bin, os.X_OK):
        raise SystemExit(
            f"installed romper console script not found: {parsed.romper_bin}"
        )

    _install_host_root(parsed.root)
    if parsed.no_uid_switch:
        _install_no_uid_switch()
    if parsed.no_systemd:
        _install_no_systemd()
    if parsed.fixture_idle_seconds is not None:
        from romper.runs.adapters import codex

        codex.BACKGROUND_FIXTURE_TIMEOUT_SECONDS = parsed.fixture_idle_seconds
    if parsed.fail_the_sync:
        _install_fail_the_sync()
    if parsed.swap_to is not None:
        if parsed.observer is None:
            raise SystemExit("--swap-to requires --observer")
        _install_swap_secrets_dir(
            parsed.observer, parsed.root.joinpath(*SECRETS_PARTS), parsed.swap_to
        )

    sys.argv = [str(parsed.romper_bin), *raw_argv[split_index + 1 :]]
    runpy.run_path(str(parsed.romper_bin), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

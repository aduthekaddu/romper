"""Running the firewall step, remote/install.d/40-firewall.sh, in a test's
own root.

The step names two paths of an installed host: the romper binary it asks for
the worker egress plan, and the ruleset it loads, which it copies first so a
failed load can go back to it. No flag or environment variable moves either,
the way `tests/test_runs_service_install.py` moves the run step's paths, so
every test that runs the step rewrites both through `firewall_program` and
answers the plan call with `write_plan_stub`. A test that ran the step as it
stands would reach the romper installed on this host and read its loaded
rules.
"""

from pathlib import Path

from romper.runs.egress import build_plan, render_nft

ROOT = Path(__file__).resolve().parent.parent
FIREWALL = ROOT / "remote/install.d/40-firewall.sh"
# The paths the step names, and what it must not still name once a test has
# moved them.
HOST_ROMPER = "romper=/opt/romper/bin/romper"
HOST_LOADED = "loaded=/etc/romper/nftables.nft"
HOST_PATHS = ("/opt/romper", "/etc/romper")
# The uid the stubs give the romper-run account.
RUN_UID = 1502
# The step calls die when the plan or the load fails, so a lib.sh stub needs
# it; without one bash answers "die: command not found" and exits 127.
DIE = "die() { printf 'romper: %s\\n' \"$*\" >&2; exit 1; }\n"


def empty_plan_block(run_uid: int = RUN_UID) -> str:
    """The block the step splices in where no resolver is listed and the host
    has no route of its own: the plan's shape, with nothing in its lists."""
    plan = build_plan(listed=[], host_resolvers=[], routes=[], host_addresses=[])
    return render_nft(plan, run_uid=run_uid)


def loaded_path(tmp_path: Path) -> Path:
    """Where the test's own root holds the ruleset the step loads."""
    return tmp_path / "etc" / "nftables.nft"


def write_plan_stub(tmp_path: Path, block: str | None = None) -> Path:
    """A romper stub that answers the plan call with one block and records
    the call in `calls`. It fails instead while `plan-fails` exists."""
    plan = tmp_path / "plan.nft"
    plan.write_text(block if block is not None else empty_plan_block())
    stub = tmp_path / "romper"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "romper %s\\n" "$*" >> "{tmp_path}/calls"\n'
        f"[[ ! -e {tmp_path}/plan-fails ]] || exit 1\n"
        f'cat "{plan}"\n'
    )
    stub.chmod(0o755)
    return stub


def firewall_program(tmp_path: Path, romper: Path) -> str:
    """The step, with the romper it asks for the plan and the ruleset it
    loads under the test's own root."""
    assert FIREWALL.is_file(), f"{FIREWALL} does not exist"
    program = (
        FIREWALL.read_text()
        .replace(HOST_ROMPER, f"romper={romper}")
        .replace(HOST_LOADED, f"loaded={loaded_path(tmp_path)}")
    )
    code = "\n".join(
        line for line in program.splitlines() if not line.lstrip().startswith("#")
    )
    for outside in HOST_PATHS:
        assert outside not in code, f"the step still names {outside}"
    return program

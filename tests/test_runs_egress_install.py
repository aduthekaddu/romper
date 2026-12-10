"""The installer's two egress steps: the helper a worker reaches out through,
and the command the firewall step asks for the plan.

The plan command itself is the host's, so this reaches only its gate. What it
prints is tested in tests/test_runs_egress_plan.py, and where the firewall
step puts it in tests/test_runs_firewall_install.py.
"""

import os
import subprocess
from pathlib import Path

from test_runs_core_e2e import _romper_executable
from test_runs_service_install import calls, run_installer

CLI_TIMEOUT_SECONDS = 30

# Slirp4netns is candidate E1 of prototype P-egress, with its own library.
# apt_install records every package it installs, so uninstall keeps them by
# policy and the host diff can account for both.
HELPER_PACKAGES = "apt_install slirp4netns libslirp0"


def test_runs_install_installs_and_records_the_helper(tmp_path):
    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert HELPER_PACKAGES in recorded
    assert recorded.index(HELPER_PACKAGES) < recorded.index(
        "systemctl restart romper-runs.service"
    )


def test_egress_plan_is_a_host_command_that_needs_root(tmp_path: Path) -> None:
    """The plan reads /etc/romper/romper.toml, which root alone can read, so
    the command is refused for anyone else before it reads anything."""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    results = []
    for extra in ([], ["--nft"]):
        results.append(
            subprocess.run(
                [str(_romper_executable()), "run", "egress-plan", *extra],
                cwd=home,
                env={
                    **{
                        key: value
                        for key, value in os.environ.items()
                        if key not in ("HOME", "TMPDIR")
                    },
                    "HOME": str(home),
                    "TMPDIR": str(home),
                },
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=CLI_TIMEOUT_SECONDS,
            )
        )

    for result in results:
        assert result.returncode == 1, (
            f"rc={result.returncode}\nstdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )
        assert "root" in result.stderr
        assert result.stdout == ""

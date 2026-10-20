import shutil
import subprocess
from pathlib import Path

import pytest

CHECK_SHELL = Path(__file__).resolve().parent.parent / "scripts" / "check-shell.sh"
GOOD = "#!/usr/bin/env bash\nset -euo pipefail\necho ok\n"


def run_check_shell(root: Path, files: dict[str, str]):
    subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
    for name, text in files.items():
        (root / name).write_text(text)
    return subprocess.run(
        ["bash", str(CHECK_SHELL)],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )


def test_shell_files_with_another_shebang_are_rejected(tmp_path):
    result = run_check_shell(
        tmp_path,
        {
            "ok.sh": GOOD,
            "lib.sh": "#!/bin/sh\necho lib\n",
            "tool": "#!/usr/bin/env -S bash -e\necho tool\n",
            "dash-tool": "#!/bin/dash\necho dash\n",
            "zsh-tool": "#!/usr/bin/env zsh\necho zsh\n",
            "script.py": "#!/usr/bin/env python3\nprint('ok')\n",
        },
    )
    assert result.returncode == 1
    named = set(result.stderr.splitlines()[1:])
    assert named == {"lib.sh", "tool", "dash-tool", "zsh-tool"}


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="needs ShellCheck")
def test_extensionless_bash_scripts_are_shellchecked(tmp_path):
    result = run_check_shell(
        tmp_path, {"ok.sh": GOOD, "tool": "#!/usr/bin/env bash\necho $1\n"}
    )
    assert result.returncode == 1
    assert "SC2086" in result.stdout

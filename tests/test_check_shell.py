import os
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
    other_shells = {
        "lib.sh": "#!/bin/sh\n",
        "env-flags": "#!/usr/bin/env -S bash -e\n",
        "env-path": "#!/usr/bin/env -S /bin/zsh\n",
        "env-assignment": "#!/usr/bin/env PATH=/bin bash\n",
        "spaced": "#! /bin/sh\n",
        "dash-tool": "#!/bin/dash\n",
        "ash-tool": "#!/bin/ash\n",
        "yash-tool": "#!/usr/bin/env yash\n",
        "zsh-tool": "#!/usr/bin/env zsh\n",
        "fish-tool": "#!/usr/bin/env fish\n",
    }
    not_shell = {
        "script.py": "#!/usr/bin/env python3\n",
        "unbuffered": "#!/usr/bin/env -S python3 -u\n",
        "tk-tool": "#!/usr/bin/wish\n",
        "notes.txt": "plain text\n",
    }
    result = run_check_shell(tmp_path, {"ok.sh": GOOD, **other_shells, **not_shell})
    assert result.returncode == 1
    assert set(result.stderr.splitlines()[1:]) == set(other_shells)


def test_a_git_failure_fails_the_check(tmp_path):
    (tmp_path / "tool").write_text("#!/usr/bin/env zsh\n")
    result = subprocess.run(
        ["bash", str(CHECK_SHELL)],
        cwd=tmp_path,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "not a git repository" in result.stderr


def test_unusual_file_names_are_read_as_they_are(tmp_path):
    result = run_check_shell(
        tmp_path,
        {
            "ok.sh": GOOD,
            'notes "draft".md': "plain text\n",
            'odd"tool': "#!/usr/bin/env zsh\n",
        },
    )
    assert result.returncode == 1
    assert result.stderr.splitlines()[1:] == ['odd"tool']


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="needs ShellCheck")
def test_extensionless_bash_scripts_are_shellchecked(tmp_path):
    result = run_check_shell(
        tmp_path, {"ok.sh": GOOD, "tool": "#!/usr/bin/env bash\necho $1\n"}
    )
    assert result.returncode == 1
    assert "SC2086" in result.stdout

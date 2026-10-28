import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FEATURES = ROOT / ".agents" / "skills" / "verify-romper" / "features"


def shell_blocks(path: Path) -> list[str]:
    return re.findall(
        r"^[ \t]*```(?:sh|bash)\n(.*?)^[ \t]*```",
        path.read_text(),
        re.DOTALL | re.MULTILINE,
    )


def test_stream_recipe_saves_and_restores_the_initial_screen_size():
    block = shell_blocks(FEATURES / "stream.md")[0]
    capture = re.search(r"screen_size=.*xrandr --current", block)
    smoke = block.find("tests/stream_smoke.py")
    trap = block.find("trap restore_screen EXIT")

    assert capture and smoke >= 0 and trap >= 0
    assert capture.start() < trap < smoke
    assert "xrandr --fb $screen_size" in block


def test_backup_recipe_restores_the_snapshot_created_by_this_run():
    block = shell_blocks(FEATURES / "backup.md")[0]
    created_id = block.find("created_id=$(printf")
    restore = block.find("restore_result=$(sudo")

    assert created_id >= 0 and restore >= 0
    assert created_id < restore
    assert re.search(r'backup restore ["\']?\$created_id', block[restore:])


def test_node_recipe_checks_https_team_domain_and_requested_app():
    block = next(
        block
        for block in shell_blocks(FEATURES / "node.md")
        if "access_app_aud" in block
    )

    assert "redirect.scheme == 'https'" in block
    assert "redirect.hostname == facts['team_domain']" in block
    assert 'redirect.path == f"/cdn-cgi/access/login/{hostname}"' in block
    assert "facts['access_app_domain'] == hostname" in block


def test_make_check_recipe_creates_private_evidence(tmp_path):
    skill = ROOT / ".agents" / "skills" / "verify-romper" / "SKILL.md"
    block = next(
        block for block in shell_blocks(skill) if ".proof/make-check.log" in block
    )
    proof = tmp_path / ".proof"
    proof.mkdir(mode=0o755)
    proof.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make = bin_dir / "make"
    make.write_text("#!/bin/sh\nprintf 'check passed\\n'\n")
    make.chmod(0o755)
    env = os.environ | {"PATH": f"{bin_dir}:/usr/bin:/bin"}

    result = subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", "umask 022\n" + block],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert proof.stat().st_mode & 0o777 == 0o700
    assert (proof / "make-check.log").stat().st_mode & 0o777 == 0o600


def test_planned_mcp_recipe_sends_text_to_check_audit_redaction():
    planned = (
        ROOT
        / ".agents"
        / "skills"
        / "verify-romper"
        / "references"
        / "planned-slices.md"
    )
    text = (
        planned.read_text()
        .split("## Slice 5, computer-use MCP", 1)[1]
        .split("## Slice 6", 1)[0]
    )

    assert "call `type`" in text
    assert "romper-audit-redaction-proof" in text
    assert "raw marker is absent" in text

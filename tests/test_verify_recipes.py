import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from pathlib import Path

import pytest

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


def test_mcp_recipe_sends_text_to_check_audit_redaction():
    text = (FEATURES / "mcp.md").read_text()

    assert "calls `type`" in text
    assert "romper-audit-redaction-proof" in text
    assert "raw marker is absent" in text


SKILL = ROOT / ".agents" / "skills" / "verify-romper"
# The steps of the runs recipe that change the host. The session's before
# snapshot must already exist when the first of them runs.
RUNS_HOST_CHANGES = (
    "./setup",
    "tests/runs_probe_marker.py",
    "run serve enable",
    "romper run create",
    "tests/runs_host_proof.py",
    "tests/runs_smoke.py",
    "romper uninstall",
)
RUNS_UNINSTALL = "--uninstall-reinstall"


def runs_recipe() -> str:
    return "\n".join(shell_blocks(FEATURES / "runs.md"))


def test_runs_recipe_takes_the_before_snapshot_before_any_host_change():
    script = runs_recipe()
    before = script.find('test -s "$proof/before.private"')
    changes = [script.find(step) for step in RUNS_HOST_CHANGES if step in script]
    before_uninstall = script.find(
        'remote/host-diff.sh >"$proof/before-uninstall.private"'
    )

    assert before >= 0 and "./setup" in script
    assert before < min(changes)
    assert 0 <= before_uninstall < script.find(RUNS_UNINSTALL)


def test_runs_recipe_reuses_expected_across_the_uninstall():
    script = runs_recipe()
    session = shell_blocks(SKILL / "references" / "host-session.md")[0]
    expected = script.find('apps expected >"$proof/expected.private"')
    reuse = script.find("reuse_expected=1")

    assert 0 <= expected < reuse < script.find(RUNS_UNINSTALL)
    assert "apps expected" not in script[reuse:]
    assert '"${reuse_expected:-0}" -eq 1' in session
    # The driver's uninstall phase reads it from its own environment and
    # refuses without it, so the session exports it instead of keeping it to
    # the shell `finish` runs in.
    assert "export reuse_expected=1" in script


def test_runs_recipe_names_the_runs_serve_target():
    from romper.config import RUNS_HTTPS_PORT
    from romper.runs.serve import TARGET

    script = runs_recipe()

    assert re.search(
        rf'compare_serve\([^)]*\b{RUNS_HTTPS_PORT}, target="{re.escape(TARGET)}"\)',
        script,
    )
    assert re.search(rf"without_serve_sockets\([^)]*\b{RUNS_HTTPS_PORT}\)", script)
    assert "romper-mcp/http.sock" not in script


def test_runs_recipe_reads_the_store_version_from_the_installed_code():
    """A number typed here goes stale with the next migration."""
    script = runs_recipe()

    assert "from romper.runs.store import SCHEMA_VERSION" in script
    assert not re.search(r"user_version[^\n]*== *\d", script)


def test_runs_recipe_spends_a_turn_only_on_a_ready_agent_with_a_real_worker():
    """romper's own fixture is every agent's default worker, and it is always
    ready. A row it answered says nothing about the agent it is named for."""
    script = runs_recipe()
    source = re.search(r"ready=\$\(python3 -c '([^']+)'", script)
    assert source is not None
    rows = [
        {"agent": "codex", "worker": "fixture", "status": "ready"},
        {"agent": "claude", "worker": "claude", "status": "ready"},
        {"agent": "grok", "worker": "grok", "status": "not_ready"},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".json") as answer:
        json.dump({"agents": rows}, answer)
        answer.flush()
        done = subprocess.run(
            [sys.executable, "-c", source[1], answer.name],
            capture_output=True,
            text=True,
            check=True,
        )

    assert done.stdout.split() == ["claude"]


def test_runs_recipe_prompts_reach_the_host_as_one_argument(tmp_path):
    """ssh joins its words with spaces and a shell on the host splits them
    again, so a prompt quoted once arrives as many arguments."""
    script = runs_recipe()
    commands = re.findall(
        r"ssh \"\$HOST\" (sudo -n romper run (?:create|steer) [^|]*?--json)", script
    )
    assert len(commands) == 3
    for command in commands:
        split = f'joined="$(echo {command})"; eval "set -- $joined"; '
        argv = subprocess.run(
            ["bash", "-c", split + 'printf "%s\\n" "$@"'],
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": os.environ["PATH"], "agent": "claude", "run_id": "r1"},
        ).stdout.splitlines()
        prompt = argv.index("--prompt") + 1
        assert " " in argv[prompt] and argv[prompt + 1] == "--json", argv


def test_runs_recipe_waits_for_an_agent_only_so_long(tmp_path):
    """An agent that never settles must not hold the host session open. One
    deadline holds for all the questions together, and each ends on its own."""
    script = runs_recipe()
    wait = re.search(r"^ *ended=no(?:.*\n)*?^ *fi\n", script, re.MULTILINE)
    settled = re.search(r"^ *settled=.*\n", script, re.MULTILINE)
    assert wait is not None and "+ 600" in wait[0] and settled is not None
    assert re.search(r"timeout \d+ ssh [^\n]*run show", wait[0])
    waits = settled[0] + "agent=claude run_id=r1\n" + wait[0].replace("+ 600", "+ 1")

    def shown(state):
        said = {"run show": (0, json.dumps({"state": state}))}
        return _in_the_session(tmp_path, waits, ssh=said)

    done, asked = shown("completed")
    assert done.returncode == 0 and "FAIL" not in done.stdout, done.stderr
    assert len(asked) == 1
    done, asked = shown("running")
    assert done.returncode == 0 and "FAIL runs.adapters claude" in done.stdout
    assert "run stop r1" in asked[-1]


def test_runs_recipe_shows_a_real_agent_its_own_screen():
    """The host proof's fixture has no way to look at a display, so its row
    stays BLOCKED and this run answers it."""
    [asks] = re.findall(r"run create [^|]*--gui[^|]*--json", runs_recipe())

    assert "xdpyinfo" in asks and "/tmp/.X11-unix" in asks
    # The desktop's own display runs beside it, and must not answer.
    assert "xdpyinfo -display :77" in asks


def _in_the_session(tmp_path, script, **answers):
    """Run a piece of the recipe under the session's own shell options. `ssh`
    and the commands of the host are stand-ins: each writes down its words,
    and prints and exits as `answers` says for the words that hold a key."""
    asked = tmp_path / "asked"
    asked.write_text("")
    for name in ("ssh", "romper", "systemctl", "sleep"):
        cases = "".join(
            f'  *"{key}"*) printf "%s\\n" {shlex.quote(said)}; exit {code} ;;\n'
            for key, (code, said) in answers.get(name, {}).items()
        )
        stub = tmp_path / name
        stub.write_text(
            f'#!/bin/bash\necho "{name} $*" >>{asked}\ncase "$*" in\n{cases}esac\n'
        )
        stub.chmod(0o700)
    done = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOST": "HOST"},
    )
    return done, asked.read_text().splitlines()


@pytest.mark.parametrize("active", [None, "queued", "stopping"])
def test_runs_recipe_deploys_only_on_a_host_with_no_active_run(tmp_path, active):
    """Setup stops the run service, which interrupts whatever it is running."""
    script = runs_recipe()
    checks = [
        block
        for block in re.finditer(
            r"<<'SH'\n(.*?)^ *SH\n", script, re.DOTALL | re.MULTILINE
        )
        if "for state in" in block[1]
    ]
    assert len(checks) == 1
    assert checks[0].start() < script.index('./setup "$HOST"')

    states = ("queued", "starting", "running", "stopping")
    lists = {
        f"--state {state}": (0, json.dumps({"runs": [{}] if state == active else []}))
        for state in states
    }
    done, asked = _in_the_session(tmp_path, checks[0][1], romper=lists)
    # systemd saying "not active" and "no such unit" is no run at all. Its not
    # answering is not.
    for code, may in ((3, True), (4, True), (1, False)):
        unit = {"is-active": (code, "")}
        said, _ = _in_the_session(tmp_path, checks[0][1], romper=lists, systemctl=unit)
        assert (said.returncode == 0) is may, code

    assert (done.returncode == 0) is (active is None), done.stderr
    assert active is None or active in done.stderr
    if active is None:
        assert [line.split("--state ")[1].split()[0] for line in asked[1:]] == [*states]


@pytest.mark.parametrize(
    "silent", [None, "//pypi.org/", "/uv/releases/download/", "//x.ai/cli/"]
)
def test_runs_recipe_uninstalls_only_when_every_file_it_needs_is_there(
    tmp_path, silent
):
    """The setup that brings romper back downloads each of them again. A
    server that answers may still have dropped the file."""
    script = runs_recipe()
    check = re.search(r"^ *files=(?:.*\n)*? *test -z .*\n", script, re.MULTILINE)
    assert check is not None and check.end() < script.index(RUNS_UNINSTALL)

    refused = {silent: (22, "")} if silent else {}
    done, asked = _in_the_session(tmp_path, check[0], ssh=refused)

    assert (done.returncode == 0) is (silent is None), done.stderr
    assert len(asked) > 5 and not any("$" in one for one in asked), asked
    assert silent is None or silent in done.stdout + done.stderr


@pytest.mark.parametrize("ends", ["true", "false", "exit 7", "host gone"])
def test_runs_recipe_revokes_its_tokens_however_the_session_ends(tmp_path, ends):
    """`finish` only compares. A token left behind still opens the service."""
    script = runs_recipe()
    cleanup = re.search(
        r"^ *unrelated=(?:.*\n)*? *trap .* EXIT\n", script, re.MULTILINE
    )
    made = re.search(r"3<<'TOKENS'\n((?:.*\n)*?) *TOKENS\n", script)
    assert cleanup is not None and made is not None
    assert cleanup.end() < made.start()

    finish = 'finish() { echo "finish $?"; }\n'
    # With the host out of reach nothing is revoked, and the session says so.
    gone = f"cp {shutil.which('false')} {tmp_path / 'ssh'}"
    done, asked = _in_the_session(
        tmp_path,
        finish + cleanup[0] + (gone if ends == "host gone" else ends) + "\n",
        ssh={"token revoke": (1, ""), "token list": (0, '{"tokens": []}')},
    )

    code = {"true": 0, "false": 1, "exit 7": 7, "host gone": 1}[ends]
    assert done.stdout.splitlines()[-1] == f"finish {code}"
    if ends == "host gone":
        return
    for line in made[1].splitlines():
        name = line.split()[0]
        assert any(f"run token revoke proof-{name}" in one for one in asked), name
    assert any("rm -rf /root/romper-proof" in one for one in asked)

    # What is there before the session is somebody else's.
    theirs = {"token list": (0, '{"tokens": [{"name": "proof-read"}]}')}
    done, asked = _in_the_session(tmp_path, finish + cleanup[0], ssh=theirs)
    assert done.returncode != 0
    assert not any("revoke" in one or "rm -rf" in one for one in asked)


def test_runs_recipe_settings_are_the_ones_both_host_proofs_need():
    """A slug, a branch or a limit missing here is a phase that stops on the
    host, after its snapshot and its deploy."""
    import runs_probe_marker
    import runs_smoke

    from romper.runs import DEFAULT_MAX_CONCURRENT, parse_agents_table, parse_runs_table

    text = (FEATURES / "runs.md").read_text()
    [block] = re.findall(r"^ *```toml\n(.*?)^ *```", text, re.DOTALL | re.MULTILINE)
    runs = tomllib.loads(textwrap.dedent(block))["runs"]

    repos = parse_runs_table(runs)
    assert {slug: repo.base_ref for slug, repo in repos.items()} == {
        "scratch": "refs/heads/main",
        "hold": "refs/heads/hold",
        "probe": "refs/heads/probe",
        "gate": "refs/heads/gate",
    }
    assert {str(repo.path) for repo in repos.values()} == {runs_probe_marker.MIRROR}
    assert {runs_smoke.REPO, runs_smoke.OTHER_REPO} <= repos.keys()
    agent = parse_agents_table(runs)[runs_smoke.AGENT]
    assert (agent.worker, agent.max_concurrent) == ("fixture", 2)
    assert runs.get("max_concurrent", DEFAULT_MAX_CONCURRENT) == 2
    assert runs["gui"]["enabled"] is True


def test_runs_recipe_makes_the_mirror_and_runs_every_host_proof():
    """The two proofs cover different ground, so a recipe with one of them is
    no acceptance. The egress check needs its own marker in the mirror, and
    the exit gate the other one."""
    script = runs_recipe()
    uninstall = script.find(RUNS_UNINSTALL)

    def at(text):
        assert text in script, text
        return script.index(text)

    assert at("- mirror matrix") < at("gate --unrelated-scope") < uninstall
    assert (
        at("- mirror egress") < at("egress --egress") < script.rindex("- mirror matrix")
    )
    for mode in ("service --service", "slice3e --slice3e"):
        assert at(mode) < uninstall
    for flag in ("--token-file", "--scope-poor-token-file", "--other-repo-token-file"):
        at(flag)
    # A failed host proof ends the recipe. A blocked check is a row of its own.
    assert at("0 | 2) ;; *) proof_rc=$rc ;;") < uninstall
    assert at('test "$proof_rc" -eq 0') > uninstall


def test_feature_map_row_names_the_runs_recipe():
    feature_map = (FEATURES / "README.md").read_text()
    row = next(line for line in feature_map.splitlines() if "v2 slice 3" in line)
    proof_level = next(
        line
        for line in (SKILL / "SKILL.md").read_text().splitlines()
        if line.startswith("| v2 slice 3")
    )
    planned = (SKILL / "references" / "planned-slices.md").read_text()
    section = planned.split("## v2 slice 3", 1)[1].split("\n## ", 1)[0]

    assert "](runs.md)" in row
    assert 'tests/runs_smoke.py HOST --out "$proof/runs"' in row
    assert "](features/runs.md)" in proof_level
    assert "](../features/runs.md)" in section

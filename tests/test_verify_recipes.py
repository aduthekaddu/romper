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


@pytest.mark.parametrize(
    ("missing", "failing"),
    [
        (None, None),
        ("8786", None),
        ("romper-run-bwrap", None),
        (None, "nft"),
        (None, "aa-status"),
    ],
)
def test_runs_recipe_readback_reads_a_long_answer_to_its_end(
    tmp_path, missing, failing
):
    """`grep -q` leaves at its first match. A command that still has more to
    say then dies of the closed pipe, and `pipefail` fails a good readback. A
    command that breaks off after the match has not given a whole answer."""
    [block] = [
        found
        for found in re.findall(
            r"<<'SH'\n(.*?)^ *SH\n", runs_recipe(), re.DOTALL | re.MULTILINE
        )
        if "PASS setup readback" in found
    ]
    long = tmp_path / "long"
    said = [word for word in ("8786", "romper-run-bwrap") if word != missing]
    long.write_text("\n".join([*said, *["another line"] * 100_000]) + "\n")
    host = f"""
systemctl() {{ :; }}
stat() {{ case "$3" in /run/romper-runs) echo 700 root:root ;; *) echo 600 root:root ;; esac; }}
/opt/romper/tools/romper/bin/python() {{ :; }}
nft() {{ cat {long}; [ {failing} != nft ]; }}
aa-status() {{ cat {long}; [ {failing} != aa-status ]; }}
grep() {{ case "${{@: -1}}" in /var/lib/romper/owned) ;; *) command grep "$@" ;; esac; }}
"""
    done = subprocess.run(
        ["bash", "-c", host + textwrap.dedent(block)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    whole = missing is None and failing is None
    assert (done.returncode == 0) is whole, done.returncode
    assert ("PASS setup readback" in done.stdout) is whole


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
    assert len(commands) == 4
    for command in commands:
        split = f'joined="$(echo {command})"; eval "set -- $joined"; '
        argv = subprocess.run(
            ["bash", "-c", split + 'printf "%s\\n" "$@"'],
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": os.environ["PATH"], "agent": "claude", "run_id": "r1"}
            | {"gui_agent": "claude", "beside": "77 78"},
        ).stdout.splitlines()
        prompt = argv.index("--prompt") + 1
        assert " " in argv[prompt] and argv[prompt + 1] == "--json", argv


def _adapters(tmp_path, *state, blocks=1, **answers):
    """Run step 5 with one ready agent whose run is in `state`, or in one state
    after another, with its limits cut to a second. Then end the session as
    step 8 does."""
    steps = [
        block
        for block in shell_blocks(FEATURES / "runs.md")
        if "within 600" in block or "gui_agent=" in block
    ]
    assert len(steps) == 2
    script = "\n".join(steps[:blocks])
    # States that follow each other come to an end, so they need no short limit.
    short = 1 if len(state) == 1 else 30
    limits = {"within 120 ": short, "within 600 ": short, "within 170 ": 1}
    for limit, seconds in list(limits.items())[: blocks + 1]:
        assert limit in script
        script = script.replace(limit, f"within {seconds} ")
    end = re.search(
        r"^ *for one in .*\n(?:.*\n)*? *done$", runs_recipe(), re.MULTILINE
    )[0]
    script += f"\necho 'the steps ran'\n{end}"
    listed = {"agent": "claude", "worker": "claude", "status": "ready"}
    ssh = {
        "run agents": (0, json.dumps({"agents": [listed]})),
        "run show": (0, [json.dumps({"state": one}) if one else "" for one in state]),
        "run create": (0, json.dumps({"run_id": "r1"})),
    }
    # A checkout may lie in a folder whose name reads as a pattern.
    proof = tmp_path / "proof [x]"
    proof.mkdir(exist_ok=True)
    done, asked = _in_the_session(
        tmp_path, f"proof={shlex.quote(str(proof))}\n{script}", ssh=answers | ssh
    )
    # A failed row stops nothing before the end.
    assert "the steps ran" in done.stdout or blocks == 2, done.stderr
    return done, [line for line in asked if line.startswith("ssh")]


# A turn that starts, still runs when it is steered, and then ends.
RAN = ("queued", "running", "running", "completed")


def test_runs_recipe_steers_an_agent_only_once_its_turn_runs(tmp_path):
    """A queued run refuses a steer, and a turn spent on that proves nothing."""
    done, asked = _adapters(tmp_path, *RAN)

    assert done.returncode == 0 and "FAIL" not in done.stdout, done.stderr
    [created], [steered] = (
        [n for n, line in enumerate(asked) if f"run {word} " in line]
        for word in ("create", "steer")
    )
    assert any("run show r1" in line for line in asked[created:steered])
    assert "'Also add a second line.'" in asked[steered]


def test_runs_recipe_interrupts_an_agent_that_takes_no_steer(tmp_path):
    """Its row needs one or the other, and one turn answers both that and
    the changed file."""
    refused = {"run steer": (1, '{"error": "steer_unsupported"}')}
    done, asked = _adapters(tmp_path, *RAN, **refused)

    assert done.returncode == 0, done.stderr
    words = [line.split("romper run ")[1].split()[0] for line in asked[1:]]
    assert words.index("steer") < words.index("interrupt") < words.index("diff")
    assert not any("run interrupt" in line for line in _adapters(tmp_path, *RAN)[1])


def test_runs_recipe_steers_no_run_that_never_ran(tmp_path):
    done, asked = _adapters(tmp_path, "queued")

    assert done.returncode == 1 and "FAIL runs.adapters claude" in done.stdout
    assert not any("run steer" in line for line in asked)
    assert "run stop r1" in asked[-1]


def test_runs_recipe_does_not_take_an_unread_state_for_an_ended_turn(tmp_path):
    """The connection drops once, right after the turn was seen to run."""
    done, asked = _adapters(tmp_path, "queued", "running", None, "completed")

    assert done.returncode == 0 and "FAIL" not in done.stdout, done.stdout
    assert any("run steer" in line for line in asked)


@pytest.mark.parametrize("ended", ["failed", "completed"])
def test_runs_recipe_steers_no_turn_that_is_over(tmp_path, ended):
    """It proves no steer, and what it left still says why it ended."""
    done, asked = _adapters(tmp_path, "queued", ended)

    assert done.returncode == 1 and "FAIL runs.adapters claude" in done.stdout
    assert not any("run steer" in line for line in asked)
    assert any("run events r1" in line for line in asked)


def test_runs_recipe_judges_an_agent_by_its_last_turn(tmp_path):
    """Step 5 runs its block again for an agent whose turn ended too early.
    The second answer is the one that counts, and it says nothing of Codex,
    which this block leaves for later."""
    assert _adapters(tmp_path, "queued", "failed")[0].returncode == 1
    (tmp_path / "proof [x]" / "adapter-codex-failed.private").write_text("")
    done, _ = _adapters(tmp_path, *RAN)
    assert done.returncode == 1 and "FAIL" not in done.stdout

    (tmp_path / "proof [x]" / "adapter-codex-failed.private").unlink()
    # An agent that is not ready any more had no second try.
    assert _adapters(tmp_path, "queued", "failed")[0].returncode == 1
    gone = {"run agents --json": (0, json.dumps({"agents": []}))}
    done, _ = _adapters(tmp_path, *RAN, **gone)
    assert done.returncode == 1 and "BLOCKED runs.adapters claude" in done.stdout

    assert _adapters(tmp_path, *RAN)[0].returncode == 0


@pytest.mark.parametrize("missing", [None, "timeout", "sha256sum"])
def test_runs_recipe_asks_for_the_tools_a_mac_does_not_have(tmp_path, missing):
    """The deploy is behind them by the time the first of them is used."""
    [first] = [b for b in shell_blocks(FEATURES / "runs.md") if "displays-before" in b]
    (tmp_path / "before.private").write_text("tailscale-serve absent\n")
    for name in ("grep", "ssh", "timeout", "sha256sum"):
        if name != missing:
            (tmp_path / name).write_text("#!/bin/sh\nexit 0\n")
            (tmp_path / name).chmod(0o700)

    done = subprocess.run(
        ["/bin/bash", "-c", f"set -euo pipefail\nproof={tmp_path}\n{first}"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": str(tmp_path), "HOST": "HOST"},
    )

    assert (done.returncode == 0) is (missing is None), done.stderr
    assert (tmp_path / "displays-before.private").exists() is (missing is None)
    # The Bash of a Mac takes one name it finds for all of them.
    assert not re.search(r"^ *type \S+ [^>\s]", first, re.MULTILINE)


def test_runs_recipe_puts_its_stand_in_for_ssh_before_the_first_use(tmp_path):
    """The host session asks the host over ssh in its first block, so a host
    without ssh to itself never got as far as the stand-in."""
    [stand_in] = [b for b in shell_blocks(FEATURES / "runs.md") if "<<'SSH'" in b]
    session = shell_blocks(SKILL / "references" / "host-session.md")[0]
    asked = tmp_path / "asked"
    for name, does in {"ssh": "exit 255", "sudo": "exit 1"}.items():
        stub = tmp_path / name
        stub.write_text(f'#!/bin/bash\necho "{name} $*" >>{asked}\n{does}\n')
        stub.chmod(0o700)

    done = subprocess.run(
        ["bash", "-c", f"{textwrap.dedent(stand_in)}\n{session}"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
    )

    assert done.returncode == 1 and "BLOCKED: HOST" in done.stdout, done.stderr
    assert asked.read_text() == "sudo -n true\n"


def test_runs_recipe_works_on_a_host_without_ssh_to_itself(tmp_path):
    """Its `ssh` stands in for the real one: the words joined by spaces, one
    more shell, and the options skipped."""
    [stand_in] = re.findall(
        r"<<'SSH'\n(.*?)^ *SSH\n", runs_recipe(), re.DOTALL | re.MULTILINE
    )
    local = tmp_path / "ssh"
    local.write_text(textwrap.dedent(stand_in))
    local.chmod(0o700)

    def said(*words):
        return subprocess.run(
            [local, *words], input="in", capture_output=True, text=True, check=True
        ).stdout

    assert said("HOST", "printf", "'%s|'", "'a b'", "c") == "a b|c|"
    assert said("-o", "BatchMode=yes", "-T", "HOST", "echo 'x  y'; cat") == "x  y\nin"


def test_runs_recipe_waits_for_an_agent_only_so_long(tmp_path):
    """An agent that never settles must not hold the host session open. One
    deadline holds for all the questions together, and each ends on its own."""
    assert re.search(r"timeout \d+ ssh [^\n]*run show", runs_recipe())

    done, asked = _adapters(tmp_path, "running")

    assert done.returncode == 1 and "FAIL runs.adapters claude" in done.stdout
    assert any("run stop r1" in line for line in asked)


@pytest.mark.parametrize(
    ("sockets", "state"),
    [("X77\nX78", "completed"), ("X77", "completed"), ("X77\nX78", "running")],
)
def test_runs_recipe_shows_a_real_agent_its_own_screen(tmp_path, sockets, state):
    """The host proof's fixture has no way to look at a display, so its row
    stays BLOCKED and this run answers it. The desktop's display and another
    run's are both up beside it, and neither may answer."""
    done, asked = _adapters(
        tmp_path,
        *RAN,
        blocks=2,
        **{
            "sudo -n ls /tmp/.X11-unix": (0, sockets),
            "--repo gate": (0, json.dumps({"run_id": "held"})),
            "--repo scratch --agent claude --gui": (0, json.dumps({"run_id": "seen"})),
            "run show seen": (0, json.dumps({"state": state})),
            "run show held": (0, json.dumps({"state": "running"})),
        },
    )

    asks = [n for n, line in enumerate(asked) if "--agent claude --gui" in line]
    if sockets == "X77":
        assert done.returncode != 0 and not asks
        return
    assert done.returncode == (0 if state == "completed" else 1), done.stderr
    [ask] = asks
    assert "for n in 77 78; do xdpyinfo -display :$n" in asked[ask]
    assert "xdpyinfo -display $DISPLAY" in asked[ask]
    assert any("--repo gate" in line and "--gui" in line for line in asked[:ask])
    # The other run is up until the agent has looked, and is then stopped.
    ended = max(n for n, line in enumerate(asked) if "run show seen" in line)
    [stopped] = [n for n, line in enumerate(asked) if "run stop held" in line]
    assert ask < ended < stopped
    assert any("run show held" in line for line in asked[ended:stopped])


def _in_the_session(tmp_path, script, **answers):
    """Run a piece of the recipe under the session's own shell options. `ssh`
    and the commands of the host are stand-ins: each writes down its words,
    and prints and exits as `answers` says for the words that hold a key. A
    list is printed one a time, and its last again and again."""
    asked = tmp_path / "asked"
    asked.write_text("")
    for name in ("ssh", "romper", "systemctl", "sleep"):
        cases = "".join(
            f'  *"{key}"*) said=({shlex.join([said] if isinstance(said, str) else said)})\n'
            f'    n=$(grep -cF -- "{key}" {asked}); n=$((n < ${{#said[@]}} ? n : ${{#said[@]}}))\n'
            f'    printf "%s\\n" "${{said[n - 1]}}"; exit {code} ;;\n'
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
    # One that hangs would keep every line after it from running.
    assert len(re.findall(r"\bssh ", cleanup[0])) == cleanup[0].count("timeout 60 ssh ")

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

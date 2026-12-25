"""The standalone Hermes runtime a coding run drives.

A run gets its own copy of the pinned Hermes tree under `/opt`, built by
`96-runs.sh` from the same script and the same commit the catalog pins, owned
by root and writable by nobody else. The desktop's install, in the `romper`
account's home, is never read, changed or removed: no sandbox mounts that home
and its sign-ins are the desktop's.

Setup runs the vendor's own install script, so these tests stand a script of
their own in its place, the way 3B's installer tests stand in for systemd and
apt: it writes a git checkout and a program under the home it is given, as
that script does, and the step's checks then read back what it left. Nothing
here runs the real script, reaches the network, touches `/opt` or
`/home/romper`, or needs root. Every path is under a temporary root.
"""

import json
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from test_runs_host_layout import _host_layout, _host_root
from test_runs_service_install import INSTALLER, calls, run_installer, run_uninstall

from romper import catalog

ROOT = Path(__file__).resolve().parent.parent
RECIPE = ROOT / "catalog" / "hermes.toml"
# What the recipe says, read once so a version bump moves these tests with it.
PINNED = catalog.load_file(RECIPE)
VERSION = PINNED.version
# Where the vendor's script puts its checkout and its program, relative to the
# home it is given, and where the program sits inside the checkout.
CHECKOUT = PINNED.source.checkout.removeprefix("~/")
BINARY = PINNED.source.binary.removeprefix("~/")
INSIDE = BINARY.removeprefix(f"{CHECKOUT}/")


def _git(repo: Path, *args: str) -> str:
    """git inside REPO, with this machine's hooks, excludes, signing key and
    identity left out, as the run tests do."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_CEILING_DIRECTORIES=str(repo.parent),
    )
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.excludesFile=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Romper Test",
            "-c",
            "user.email=you@example.com",
            *args,
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _head(checkout: Path) -> str:
    return _git(checkout, "rev-parse", "--verify", "HEAD^{commit}").strip()


@dataclass(frozen=True)
class Hermes:
    """A stand-in for the vendor's install script, and the recipe that pins
    it: the commit the script's checkout is at, and the commit the recipe
    says it must be at."""

    commit: str
    pinned: str
    url: str
    sha256: str
    log: Path


def _fixture(
    tmp_path: Path, *, pinned: str | None = None, repo_above: bool = False
) -> Hermes:
    """The install script `fetch` delivers and the recipe the step reads.

    The script copies a git checkout it was given into the home it runs with,
    and records what setup handed it. `pinned` is the commit the recipe names,
    so a test can pin a commit the script's own checkout is not at, and
    `repo_above` leaves the checkout's path a plain directory with the
    repository one level above it instead.
    """
    source = tmp_path / "hermes-source"
    binary = source / INSIDE
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/usr/bin/env bash\nexit 0\n")
    binary.chmod(0o755)
    (source / "README.md").write_text("synthetic Hermes fixture\n")
    _git(source, "-c", "init.defaultBranch=main", "init", "--quiet")
    _git(source, "add", "-A")
    _git(source, "commit", "--quiet", "-m", "Synthetic Hermes fixture")
    commit = _head(source)
    log = tmp_path / "script-log"
    script = tmp_path / "hermes-script"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf -- "--\\nhome=%s\\npwd=%s\\nargs=%s\\npath=%s\\nenv=%s\\n" '
        f'"$HOME" "$PWD" "$*" "$PATH" '
        f'"$(compgen -e | sort | tr "\\n" " ")" >> "{log}"\n'
        f'mkdir -p "$HOME/{Path(CHECKOUT).parent}"\n'
        f'cp -R "{source}" "$HOME/{CHECKOUT}"\n'
        # A vendor script sets its own modes, and this one leaves a settings
        # file and a directory that anybody may write, as a script with a
        # loose umask does.
        f'printf "defaults\\n" > "$HOME/{CHECKOUT}/.env"\n'
        f'chmod 0666 "$HOME/{CHECKOUT}/.env"\n'
        f'chmod 0777 "$HOME/{Path(BINARY).parent}" "$HOME/{CHECKOUT}"\n'
        # A script whose build left no checkout of its own, inside a tree that
        # holds a repository of its own at the pinned commit: what is at the
        # checkout's path is then a plain directory, and only a reader that
        # looks nowhere else says so.
        + (
            f'rm -rf "$HOME/{CHECKOUT}/.git"\ncp -R "{source}/.git" "$HOME/.git"\n'
            if repo_above
            else ""
        )
    )
    recipe = tmp_path / "catalog" / "hermes.toml"
    recipe.parent.mkdir(exist_ok=True)
    text = RECIPE.read_text()
    recipe.write_text(text.replace(PINNED.source.commit, pinned or commit))
    read = catalog.load_file(recipe)
    assert read.source.commit == (pinned or commit)
    return Hermes(
        commit=commit,
        pinned=pinned or commit,
        url=read.source.download.url,
        sha256=read.source.download.sha256,
        log=log,
    )


def _desktop_install(tmp_path: Path) -> dict[str, tuple[int, bytes]]:
    """The Hermes install the desktop uses, in the `romper` account's home,
    with a sign-in beside it. Nothing of a run's may read or change it."""
    home = tmp_path / "homes" / "romper" / ".hermes"
    (home / "hermes-agent" / ".hermes" / "bin").mkdir(parents=True)
    (home / "hermes-agent" / ".hermes" / "bin" / "hermes").write_text("desktop\n")
    (home / "auth.json").write_text('{"token": "the desktop sign-in"}\n')
    (home / "auth.json").chmod(0o600)
    return _bytes(home)


def _bytes(tree: Path) -> dict[str, tuple[int, bytes]]:
    """Every file under TREE, by relative path, with its mode."""
    return {
        str(path.relative_to(tree)): (
            stat.S_IMODE(path.lstat().st_mode),
            path.read_bytes() if path.is_file() else b"",
        )
        for path in sorted(tree.rglob("*"))
    }


def _runtime(tmp_path: Path) -> Path:
    return tmp_path / "apps" / "hermes-run" / VERSION


def _writable_by_others(tree: Path) -> list[Path]:
    """Every path in TREE an account other than its owner may write."""
    return [path for path in sorted(tree.rglob("*")) if path.lstat().st_mode & 0o022]


def _ledger(tmp_path: Path) -> list[str]:
    path = tmp_path / "owned"
    return path.read_text().splitlines() if path.exists() else []


def _said(tmp_path: Path) -> str:
    """What the step told the operator, as lib.sh's log would print it."""
    path = tmp_path / "log"
    return path.read_text() if path.exists() else ""


def _script_log(fixture: Hermes) -> dict[str, str]:
    """What setup handed the install script, from the one run it made."""
    lines = fixture.log.read_text().splitlines()
    assert lines.count("--") == 1, f"the script ran {lines.count('--')} times"
    return dict(line.split("=", 1) for line in lines if line != "--")


def test_installer_builds_the_runtime_outside_the_desktop_home(tmp_path):
    desktop = _desktop_install(tmp_path)
    fixture = _fixture(tmp_path)

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    tree = _runtime(tmp_path)
    checkout = tree / CHECKOUT
    binary = tree / BINARY
    # The tree the launcher binds: the pinned checkout, the program inside it,
    # and no part of it writable by anyone but its owner.
    assert binary.is_file() and not binary.is_symlink()
    assert _head(checkout) == fixture.commit
    assert _writable_by_others(tree) == []
    assert f"chown -R root:root {tree}" in calls(tmp_path)
    # Only the script the recipe pins, at the digest it pins.
    assert f"fetch {fixture.url} {fixture.sha256}" in calls(tmp_path)
    # Recorded, so uninstall knows romper made it.
    assert str(tree) in _ledger(tmp_path)
    # Setup gave the script a home under /opt, nothing of romper's own
    # environment, and no answer to read.
    log = _script_log(fixture)
    assert log["home"] == str(tree)
    assert log["pwd"] == str(tree)
    assert log["args"] == f"--commit {fixture.pinned} --non-interactive"
    # The six setup sets, and PWD and SHLVL, which the script's own shell
    # sets. Nothing of romper's own environment reaches a vendor script.
    assert log["env"].split() == [
        "HOME",
        "LANG",
        "LOGNAME",
        "PATH",
        "PWD",
        "SHLVL",
        "TERM",
        "USER",
    ]
    # The desktop's install is still every byte it was.
    assert _bytes(tmp_path / "homes" / "romper" / ".hermes") == desktop


def test_installer_refuses_a_checkout_at_another_commit(tmp_path):
    """A script that leaves a checkout at another commit leaves no runtime.

    The bytes of the script are the pinned ones, so a checkout at another
    commit means the tree it built is not the pinned tree. Setup keeps none of
    it, and the agent reads `runtime_absent` until a later setup gets it right.
    """
    other = "0" * 39 + "1"
    fixture = _fixture(tmp_path, pinned=other)

    result = run_installer(tmp_path)

    # The rest of setup is unharmed: a host keeps working and `hermes` runs
    # are the only thing missing.
    assert result.returncode == 0, result.stderr
    assert "Hermes runs are unavailable" in _said(tmp_path)
    assert fixture.log.is_file(), "the step never ran the script"
    assert not _runtime(tmp_path).exists()
    assert not any(
        line.startswith(str(_runtime(tmp_path))) for line in _ledger(tmp_path)
    )


def test_installer_leaves_the_desktop_hermes_install_alone(tmp_path):
    desktop_dir = tmp_path / "homes" / "romper" / ".hermes"
    desktop = _desktop_install(tmp_path)
    _fixture(tmp_path)

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _bytes(desktop_dir) == desktop
    assert not any(str(desktop_dir) in line for line in calls(tmp_path))
    # The step names no path in that home at all: the checkout and the
    # program it reads are the recipe's own paths, under the home setup hands
    # the script, and that home is under /opt.
    code = "\n".join(
        line
        for line in INSTALLER.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )
    assert "/home" not in code
    assert ".hermes" not in code


# The commands setup runs, and hands a vendor script, come from romper's own
# list of trusted directories, not from whatever started setup.
TRUSTED_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def test_installer_gives_the_install_script_a_fixed_path(tmp_path, monkeypatch):
    """What the vendor's script runs as root must not come from the caller.

    Setup passes the script an environment of six variables, and `PATH` is the
    one that decides which program each name in it runs. A caller's own `PATH`
    would choose those programs.
    """
    fixture = _fixture(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}/theirs:{os.environ['PATH']}")

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _script_log(fixture)["path"] == TRUSTED_PATH


def test_the_commit_check_reads_neither_a_caller_s_git_nor_its_repository(
    tmp_path, monkeypatch
):
    """The commit check must read the checkout setup built and nothing else.

    Two things in a caller's environment would otherwise answer it: `PATH`
    chooses which `git` runs, and `GIT_DIR` names the repository that git
    reads, whatever directory it is run in. Either one could have setup accept
    and record a tree whose checkout is at the wrong commit, so the check runs
    a git of romper's own PATH with an environment of nothing at all.
    """
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / "README.md").write_text("another repository\n")
    _git(decoy, "-c", "init.defaultBranch=main", "init", "--quiet")
    _git(decoy, "add", "-A")
    _git(decoy, "commit", "--quiet", "-m", "The commit the recipe pins")
    fixture = _fixture(tmp_path, pinned=_head(decoy))
    assert fixture.commit != fixture.pinned
    # A git of the caller's own, which answers with the commit the recipe
    # pins whatever it is asked about.
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "git").write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' {fixture.pinned}\n"
    )
    (theirs / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{theirs}:{os.environ['PATH']}")
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Hermes runs are unavailable" in _said(tmp_path)
    assert not _runtime(tmp_path).exists()
    assert str(_runtime(tmp_path)) not in _ledger(tmp_path)


def test_installer_refuses_a_tree_whose_checkout_is_no_checkout(tmp_path):
    """A plain directory at the checkout's path is not a checkout.

    Read from inside such a directory, git answers from the first repository
    above it, so a check that names no repository of its own reads a commit
    from a tree the catalog never pinned and accepts a runtime with no pinned
    checkout in it at all.
    """
    fixture = _fixture(tmp_path, repo_above=True)

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert fixture.log.is_file(), "the step never ran the script"
    assert "Hermes runs are unavailable" in _said(tmp_path)
    assert not _runtime(tmp_path).exists()
    assert str(_runtime(tmp_path)) not in _ledger(tmp_path)


def test_installer_builds_the_runtime_once(tmp_path):
    """A second setup keeps the tree it built, records it once, and runs no
    install script again."""
    fixture = _fixture(tmp_path)
    assert run_installer(tmp_path).returncode == 0
    marker = _runtime(tmp_path) / CHECKOUT / "README.md"
    before = marker.stat().st_mtime_ns

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert marker.stat().st_mtime_ns == before
    assert _ledger(tmp_path).count(str(_runtime(tmp_path))) == 1
    # _script_log fails when the script ran more than once.
    assert _script_log(fixture)["home"] == str(_runtime(tmp_path))


def test_installer_leaves_a_runtime_tree_romper_did_not_record_and_goes_on(tmp_path):
    """A tree at that path that romper did not create is somebody else's.

    Setup replaces nothing of theirs, builds no runtime beside it, and
    finishes: Hermes is the one agent that is then unavailable, as it is for
    every other reason this step can fail (plan 4.2 and risk 5).
    """
    fixture = _fixture(tmp_path)
    planted = _runtime(tmp_path)
    planted.mkdir(parents=True)
    (planted / "theirs").write_text("not romper's\n")

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (planted / "theirs").read_text() == "not romper's\n"
    assert "did not create it" in _said(tmp_path)
    assert "Hermes runs are unavailable" in _said(tmp_path)
    # Nothing was downloaded, nothing ran, and nothing was recorded.
    assert not fixture.log.exists()
    assert not any(line.startswith("fetch ") for line in calls(tmp_path))
    assert str(planted) not in _ledger(tmp_path)
    # The run daemon is installed and started, as every other setup does it.
    assert "unit romper-runs.service" in calls(tmp_path)


@pytest.mark.parametrize("link", ["apps", "apps/hermes-run"])
def test_installer_leaves_a_runtime_under_a_linked_parent_and_goes_on(tmp_path, link):
    """A link above the version directory makes that path somebody else's.

    The record says romper created the path, and only the last component of it
    is read: a link at a directory above it points the whole path into a tree
    romper never made, and both the removal that starts a build and the
    `install -d` that follows it go through that link. So setup reads every
    directory from its own folder down, refuses the chain, and leaves the tree
    alone.
    """
    fixture = _fixture(tmp_path)
    linked = tmp_path / link
    inside = _runtime(tmp_path).relative_to(linked)
    foreign = tmp_path / "elsewhere"
    (foreign / inside).mkdir(parents=True)
    (foreign / inside / "theirs").write_text("not romper's\n")
    linked.parent.mkdir(parents=True, exist_ok=True)
    linked.symlink_to(foreign)
    # The record an earlier setup left, from before the link was put there.
    (tmp_path / "owned").write_text(f"{_runtime(tmp_path)}\n")

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (foreign / inside / "theirs").read_text() == "not romper's\n"
    assert f"{linked} is a link" in _said(tmp_path)
    assert "Hermes runs are unavailable" in _said(tmp_path)
    # Nothing was downloaded and no script ran, so nothing was built there.
    assert not fixture.log.exists()
    assert not any(line.startswith("fetch ") for line in calls(tmp_path))
    # The run daemon is installed and started, as every other setup does it.
    assert "unit romper-runs.service" in calls(tmp_path)


@pytest.mark.parametrize("writable", ["", "apps", "apps/hermes-run"])
def test_installer_leaves_a_runtime_under_a_writable_parent_and_goes_on(
    tmp_path, writable
):
    """A link is not the only way a checked directory stops being romper's.

    Another account that may write a directory above the version directory can
    move the checked directory aside and put its own in its place after setup
    read it and before setup uses it, and the removal that starts a build, the
    `install -d` that follows it and the commit check all go through that
    directory. So setup refuses a chain it does not own alone, which is the
    chain readiness refuses as well (`hermes.runtime`), and leaves the
    tree where it is.
    """
    fixture = _fixture(tmp_path)
    parent = tmp_path / writable if writable else tmp_path
    parent.mkdir(parents=True, exist_ok=True)
    parent.chmod(0o777)

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert f"{parent} is not a directory" in _said(tmp_path)
    assert "Hermes runs are unavailable" in _said(tmp_path)
    # Nothing was downloaded, no script ran, and no runtime was left behind.
    assert not fixture.log.exists()
    assert not any(line.startswith("fetch ") for line in calls(tmp_path))
    assert not _runtime(tmp_path).exists()
    assert str(_runtime(tmp_path)) not in _ledger(tmp_path)
    # The run daemon is installed and started, as every other setup does it.
    assert "unit romper-runs.service" in calls(tmp_path)


def test_installer_goes_on_when_it_cannot_read_the_hermes_recipe(tmp_path):
    """The recipe is the only thing that says what to build and from where.

    A stage whose copy of it cannot be read leaves setup with no runtime to
    build, and that ends Hermes runs, not the setup: every other agent's runs
    need nothing of this step.
    """
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / "hermes.toml").write_text("version = \n")

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Hermes runs are unavailable" in _said(tmp_path)
    assert not (tmp_path / "apps").exists()
    assert not any(line.startswith("fetch ") for line in calls(tmp_path))
    assert "unit romper-runs.service" in calls(tmp_path)


def test_installer_bounds_the_commit_check_and_goes_on(tmp_path):
    """A git that never answers must not hold setup at the commit check.

    The check runs a program whose state setup does not control, over a tree
    a vendor script just wrote. With no bound, a git that hangs leaves the
    whole run of setup waiting at this line, with no log line and no failure,
    and nothing above it to end one. With a bound, the check fails the way an
    unreadable commit fails: Hermes is unavailable, nothing of the half-built
    tree is kept, and the rest of setup goes on.
    """
    _fixture(tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    # A git that answers nothing for longer than this test will wait, with no
    # child left holding the pipe the check reads once the bound ends it.
    (tools / "git").write_text("#!/bin/sh\nexec sleep 120\n")
    (tools / "git").chmod(0o755)

    # The deadline is the assertion: the step's own bound is what ends the
    # check, so the run finishes long before this one.
    result = run_installer(tmp_path, commit_deadline=1, deadline=30, git_dir=tools)

    assert result.returncode == 0, result.stderr
    assert "Hermes runs are unavailable" in _said(tmp_path)
    assert not _runtime(tmp_path).exists()
    assert str(_runtime(tmp_path)) not in _ledger(tmp_path)
    # The run daemon is installed and started, as every other setup does it.
    assert "unit romper-runs.service" in calls(tmp_path)


def test_uninstall_removes_only_the_run_runtime(tmp_path):
    """With no marker in it, `/opt/romper` is not romper's to remove, so each
    tree under it is judged on its own record."""
    runtime = tmp_path / "opt" / "apps" / "hermes-run" / VERSION
    (runtime / CHECKOUT).mkdir(parents=True)
    (runtime / CHECKOUT / "README.md").write_text("the run runtime\n")
    # A tree at a sibling version that romper did not record, and the
    # desktop's own install.
    foreign = runtime.parent / "9.9.9"
    foreign.mkdir()
    (foreign / "theirs").write_text("not romper's\n")
    desktop = _desktop_install(tmp_path)

    result = run_uninstall(tmp_path, ledger=(str(runtime),))

    assert result.returncode == 0, result.stderr
    assert not runtime.exists()
    assert str(runtime) not in _ledger(tmp_path)
    assert (foreign / "theirs").read_text() == "not romper's\n"
    # With no marker the folder is not romper's to remove, so the tree it has
    # no record of stays, and uninstall says exactly that.
    assert f"Left {foreign}" in result.stdout
    assert (tmp_path / "opt").is_dir()
    assert _bytes(tmp_path / "homes" / "romper" / ".hermes") == desktop


def test_uninstall_names_the_runtime_trees_it_removes_with_romper_s_folder(tmp_path):
    """`/opt/romper` is romper's own folder, and uninstall removes it whole.

    A tree under it that romper did not record goes with it, so saying it was
    left in place would be untrue: the next line removes it. Uninstall names
    what goes, and the desktop's install, which is not under that folder,
    stays where it is.
    """
    opt = tmp_path / "opt"
    runtime = opt / "apps" / "hermes-run" / VERSION
    (runtime / CHECKOUT).mkdir(parents=True)
    (runtime / CHECKOUT / "README.md").write_text("the run runtime\n")
    foreign = runtime.parent / "9.9.9"
    foreign.mkdir()
    (foreign / "theirs").write_text("not romper's\n")
    (opt / "bin").mkdir()
    # The marker install.sh writes into the folder it created. With it,
    # uninstall removes the folder; without it, the folder is not romper's to
    # remove and the trees under it are read one at a time.
    (opt / "marker").write_text("romper\n")
    desktop = _desktop_install(tmp_path)

    result = run_uninstall(tmp_path, ledger=(str(runtime),))

    assert result.returncode == 0, result.stderr
    assert not opt.exists()
    assert str(runtime) not in _ledger(tmp_path)
    assert f"Removing {foreign} with {opt}" in result.stdout
    assert f"Left {foreign}" not in result.stdout
    assert _bytes(tmp_path / "homes" / "romper" / ".hermes") == desktop


@pytest.mark.parametrize("link", ["opt", "opt/apps", "opt/apps/hermes-run"])
def test_uninstall_leaves_the_runtimes_under_a_linked_parent(tmp_path, link):
    """A link above a runtime tree points the recorded path at another tree.

    The glob walks through a linked parent and `rm -rf` follows one, so a
    removal that reads the record and the last component alone would take a
    tree romper never made. Uninstall reads every directory from romper's own
    folder down, removes nothing under a link, and says which one it refused.
    """
    linked = tmp_path / link
    runtime = tmp_path / "opt" / "apps" / "hermes-run" / VERSION
    inside = runtime.relative_to(linked)
    foreign = tmp_path / "elsewhere"
    (foreign / inside).mkdir(parents=True)
    (foreign / inside / "theirs").write_text("not romper's\n")
    linked.parent.mkdir(parents=True, exist_ok=True)
    linked.symlink_to(foreign)

    result = run_uninstall(tmp_path, ledger=(str(runtime),))

    assert result.returncode == 0, result.stderr
    assert (foreign / inside / "theirs").read_text() == "not romper's\n"
    assert f"{linked} is a link" in result.stdout
    # The link and the record both stay: neither is romper's to act on.
    assert linked.is_symlink()
    assert str(runtime) in _ledger(tmp_path)


@pytest.mark.parametrize("writable", ["opt", "opt/apps", "opt/apps/hermes-run"])
def test_uninstall_leaves_the_runtimes_under_a_writable_parent(tmp_path, writable):
    """A directory another account may write is one it can swap for its own.

    The glob reads the directory and `rm -rf` follows what it finds, so an
    account that may write any directory above a runtime tree can put its own
    tree at the recorded path between the two. Uninstall reads every directory
    from romper's own folder down, removes nothing under one it does not own
    alone, and says which one it refused.
    """
    writer = tmp_path / writable
    runtime = tmp_path / "opt" / "apps" / "hermes-run" / VERSION
    runtime.mkdir(parents=True)
    (runtime / "inside").write_text("whatever is there now\n")
    writer.chmod(0o777)

    result = run_uninstall(tmp_path, ledger=(str(runtime),))

    assert result.returncode == 0, result.stderr
    assert (runtime / "inside").read_text() == "whatever is there now\n"
    assert f"{writer} is not a directory" in result.stdout
    # The record stays: the tree is not uninstall's to remove or to forget.
    assert str(runtime) in _ledger(tmp_path)


def _runtime_parents(tree: Path) -> Path:
    """The directories above a runtime tree, as install.sh and setup leave
    them: real directories, owned by this user and writable by nobody else."""
    for path in reversed(tree.parents):
        if not path.exists():
            path.mkdir(0o755)
    return tree


# Where the vendor's installer keeps what it knows about a checkout, beside that
# checkout: one directory per checkout, with the record of the package
# environment it built inside it.
INSTALL = f"{Path(CHECKOUT).parent}/installs/0123456789abcdef"
RECORD = f"{INSTALL}/facts.json"
ENVIRONMENT = f"{INSTALL}/environments/26bad273/venv"
PROGRAM = f"{ENVIRONMENT}/bin/hermes"


def _record(tree: Path, environment: object) -> None:
    record = tree / RECORD
    record.write_text(
        json.dumps({"packages": {"venv": {"environment": environment}}, "schema": 1})
    )
    record.chmod(0o644)


def build_runtime(tree: Path, program: bytes = b"#!/bin/sh\nexit 0\n") -> Path:
    """The runtime tree the way setup leaves it: the pinned checkout with its
    launcher, the package environment with the program a run starts, and the
    installer's record of that environment by its path on the host. All of it
    is owned by this user and writable by nobody else."""
    for path, content in ((BINARY, b"#!/bin/sh\nexit 1\n"), (PROGRAM, program)):
        _runtime_parents(tree / path).write_bytes(content)
        (tree / path).chmod(0o755)
    _record(tree, f"/opt/romper/apps/hermes-run/{VERSION}/{ENVIRONMENT}")
    return tree


def _refused(host, recipe) -> str:
    """What readiness says about a tree no run may start Hermes from."""
    from romper.runs import RunError
    from romper.runs.adapters import hermes

    with pytest.raises(RunError) as refusal:
        hermes.runtime(host, recipe)
    assert refusal.value.code == "runtime_absent"
    return refusal.value.message


@pytest.fixture
def host(tmp_path):
    layout = _host_layout(_host_root(tmp_path))
    try:
        yield layout
    finally:
        layout.close()


def test_hermes_row_is_not_ready_without_the_runtime(host):
    from romper.runs import AgentConfig, RunsConfig, readiness
    from romper.runs.adapters import hermes

    config = RunsConfig(
        repos={},
        sandbox=None,
        agents={"hermes": AgentConfig("hermes", worker="hermes")},
    )
    # No slot counts: this asks what the row needs, not what runs on it.
    report = readiness._agent_report(host, config, "hermes", handshake=False, active={})
    assert report.status == "not_ready"
    assert "runtime_absent" in {reason.code for reason in report.reasons}

    recipe = catalog.load_file(RECIPE)
    tree = host.root.joinpath(*hermes.RUNTIME_PARENT.parts[1:], VERSION)
    # An installed host with no runtime built yet: romper's own folder and the
    # directories under it, and nothing at the version directory.
    _runtime_parents(tree)
    assert str(tree) in _refused(host, recipe)

    assert build_runtime(tree) == hermes.runtime(host, recipe).tree
    # No slot counts: this asks what the row needs, not what runs on it.
    report = readiness._agent_report(host, config, "hermes", handshake=False, active={})
    assert "runtime_absent" not in {reason.code for reason in report.reasons}
    assert report.version == recipe.version
    # Decision 44: `verified` names only the checks that ran and passed. The
    # resolver that proved this tree reports under `binary`, and nothing
    # hashed the tree, so the report claims no digest of it.
    assert readiness.CHECK_BINARY in report.verified
    assert readiness.CHECK_DIGEST not in report.verified, report.verified


@pytest.mark.parametrize(
    "kind",
    ["group-writable tree", "other-writable program", "a link for the program"],
)
def test_the_runtime_check_refuses_a_tree_another_account_could_change(host, kind):
    """A tree anyone but its owner can write is not the tree setup built, and
    the program inside it is not the program the catalog pinned."""
    from romper.runs.adapters import hermes

    recipe = catalog.load_file(RECIPE)
    tree = build_runtime(host.root.joinpath(*hermes.RUNTIME_PARENT.parts[1:], VERSION))
    binary = hermes.runtime(host, recipe).binary
    if kind == "group-writable tree":
        tree.chmod(0o775)
    elif kind == "other-writable program":
        binary.chmod(0o757)
    else:
        # A link to a program that is a program, so only reading the link
        # itself tells romper the tree is not the one setup built.
        elsewhere = host.root / "elsewhere"
        elsewhere.write_text("#!/usr/bin/env bash\nexit 0\n")
        elsewhere.chmod(0o755)
        binary.unlink()
        binary.symlink_to(elsewhere)

    _refused(host, recipe)


def test_a_run_starts_hermes_from_the_environment_its_installer_built(host):
    """The checkout's own launcher looks for its packages in the home of the
    account that runs it. A run's home is its own and holds none, so every
    Hermes run ended before its first frame. The program inside the package
    environment carries them (3E-DD-3)."""
    from romper.runs.adapters import hermes

    tree = build_runtime(host.root.joinpath(*hermes.RUNTIME_PARENT.parts[1:], VERSION))

    assert hermes.runtime(host, catalog.load_file(RECIPE)).binary == tree / PROGRAM


@pytest.mark.parametrize(
    "kind",
    [
        "no record",
        "a second record",
        "no JSON",
        "no environment",
        "an environment outside the tree",
        "a way out of the tree",
        "a path no file can have",
        "a path no terminal can print",
        "an environment that is gone",
        "a record another account may write",
        "a linked record",
    ],
)
def test_a_tree_whose_record_names_no_usable_environment_is_not_ready(host, kind):
    """The record says which program a run starts, so one that is missing, that
    names something outside the tree, or that another account could write is a
    tree no run may use (3E-DD-3). A refusal is one agent's: any other error here
    ended the report of every agent (3E-EE-2)."""
    from romper.runs.adapters import hermes

    tree = build_runtime(host.root.joinpath(*hermes.RUNTIME_PARENT.parts[1:], VERSION))
    record = tree / RECORD
    inside = f"/opt/romper/apps/hermes-run/{VERSION}"
    if kind == "no record":
        record.unlink()
    elif kind == "a second record":
        _runtime_parents(record.parent.with_name("f" * 16) / record.name).write_bytes(
            record.read_bytes()
        )
    elif kind == "no JSON":
        record.write_text("{")
    elif kind == "no environment":
        _record(tree, None)
    elif kind == "an environment outside the tree":
        _record(tree, "/usr")
    elif kind == "a way out of the tree":
        _record(tree, f"{inside}/../{VERSION}/{ENVIRONMENT}")
    elif kind == "a path no file can have":
        _record(tree, f"{inside}/{INSTALL}/\0")
    elif kind == "a path no terminal can print":
        _record(tree, f"{inside}/{INSTALL}/\ud800")
    elif kind == "an environment that is gone":
        _record(tree, f"{inside}/{INSTALL}/environments/other/venv")
    elif kind == "a record another account may write":
        record.chmod(0o666)
    else:
        record.rename(record.with_name("elsewhere.json"))
        record.symlink_to("elsewhere.json")

    _refused(host, catalog.load_file(RECIPE))


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_the_runtime_check_refuses_a_linked_parent(host, depth):
    """A link above the version directory is a whole tree romper never built.

    The path is the one setup recorded, and every directory under the link is
    that other tree's own: reading from the version directory down reads the
    other tree and finds nothing wrong with it. So the check reads each
    directory from romper's own folder down and refuses a link on the chain,
    whichever one it is.
    """
    from romper.runs.adapters import hermes

    recipe = catalog.load_file(RECIPE)
    tree = host.root.joinpath(*hermes.RUNTIME_PARENT.parts[1:], VERSION)
    linked = tree.parents[depth - 1]
    # Somebody else's tree, laid out exactly as setup leaves its own.
    foreign = host.root / "elsewhere"
    build_runtime(foreign / tree.relative_to(linked))
    _runtime_parents(linked)
    linked.symlink_to(foreign)
    # The program is there to read, through the link.
    assert (tree / PROGRAM).is_file()

    assert str(linked) in _refused(host, recipe)

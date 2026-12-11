"""Each configured repository pins its runs to its base_ref, not the source HEAD."""

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from test_runs_core_e2e import (
    TERMINAL_RUN_STATES,
    LocalRunsEnv,
    _assert_no_run_state,
    _assert_no_stored_runs,
    _cli_output,
    _run_git,
    _run_romper_cli,
    _seed_scratch_repo,
    _wait_for_run_state,
)

from romper.runs import RunError, worktree
from romper.runs.layout import RunsLayout
from romper.runs.worktree import prepare_run_workspace, resolve_source_repo

FIXTURE_OUTPUT = "fixture-output.txt"
# What each turn's worker records about itself in its checkout.
FIXTURE_TURNS = "fixture-turns.jsonl"


@pytest.fixture
def local_root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "local-root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def _write_config(local_root: Path, repos: dict[str, dict[str, object]]) -> Path:
    lines: list[str] = []
    for slug, keys in repos.items():
        lines.append(f"[runs.repos.{slug}]")
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in keys.items())
        lines.append("")
    config = local_root / "romper.toml"
    config.write_text("\n".join(lines), encoding="utf-8")
    return config


def _create(
    local_root: Path, config: Path, repo: str, *extra: str, wait: bool = True
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    result = _run_romper_cli(
        "run",
        "create",
        "--repo",
        repo,
        "--agent",
        "codex",
        "--prompt",
        "SYNTHETIC-BASE-REF-RUN",
        *(["--wait"] if wait else []),
        *extra,
        "--config",
        str(config),
        "--local-root",
        str(local_root),
        "--json",
        cwd=local_root,
    )
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict), _cli_output(result)
    return result, payload


def _outcome(
    result: subprocess.CompletedProcess[str], payload: dict[str, object]
) -> dict[str, object]:
    return {
        "returncode": result.returncode,
        "error": payload.get("error"),
        "repo": payload.get("repo"),
        "state": payload.get("state"),
        "base_sha": payload.get("base_sha"),
    }


def _completed(repo: str, base_sha: str) -> dict[str, object]:
    return {
        "returncode": 0,
        "error": None,
        "repo": repo,
        "state": "completed",
        "base_sha": base_sha,
    }


def _git(cwd: Path, local_root: Path, *args: str) -> str:
    return _run_git(cwd, *args, ceiling=local_root).stdout.strip()


def _commit_file(repo: Path, local_root: Path, name: str) -> str:
    (repo / name).write_text(f"synthetic {name}\n", encoding="utf-8")
    _git(repo, local_root, "add", name)
    _git(repo, local_root, "commit", "--quiet", "-m", f"Add {name}")
    return _git(repo, local_root, "rev-parse", "HEAD")


def _source_state(repo: Path, local_root: Path) -> dict[str, object]:
    return {
        "head": _git(repo, local_root, "symbolic-ref", "HEAD"),
        "refs": _git(
            repo, local_root, "for-each-ref", "--format=%(refname) %(objectname)"
        ).splitlines(),
        "status": _git(repo, local_root, "status", "--porcelain"),
        "entries": sorted(path.name for path in repo.iterdir()),
    }


def _run_files(local_root: Path, run_id: object) -> dict[str, object]:
    assert isinstance(run_id, str)
    run_dir = local_root / "state" / "runs" / run_id
    snapshots = run_dir / "snapshots.git"
    worktree = run_dir / "worktree"
    store = ("--git-dir", str(snapshots))
    latest = _git(local_root, local_root, *store, "rev-parse", "refs/romper/latest")
    return {
        "snapshot_base": _git(
            local_root, local_root, *store, "rev-parse", "refs/romper/base"
        ),
        "revision_parent": _git(
            local_root, local_root, *store, "rev-parse", f"{latest}^"
        ),
        "worktree_head": _git(worktree, local_root, "rev-parse", "HEAD"),
        "worktree_entries": sorted(
            path.name for path in worktree.iterdir() if path.name != ".git"
        ),
    }


def test_create_pins_configured_base_ref_not_source_head(
    local_root: Path, run_daemon
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    _git(repo, local_root, "switch", "--quiet", "-c", "wip")
    wip_sha = _commit_file(repo, local_root, "wip.txt")
    source_before = _source_state(repo, local_root)
    assert source_before["head"] == "refs/heads/wip"
    assert source_before["refs"] == [
        f"refs/heads/main {main_sha}",
        f"refs/heads/wip {wip_sha}",
    ]
    config = _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/main"}},
    )
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()

    result, payload = _create(local_root, config, "scratch")

    assert _outcome(result, payload) == _completed("scratch", main_sha), _cli_output(
        result
    )
    assert _run_files(local_root, payload["run_id"]) == {
        "snapshot_base": main_sha,
        "revision_parent": main_sha,
        "worktree_head": main_sha,
        "worktree_entries": ["README.md", FIXTURE_OUTPUT, FIXTURE_TURNS],
    }
    assert _source_state(repo, local_root) == source_before


def test_background_create_pins_configured_base_ref_not_source_head(
    local_root: Path,
    run_daemon,
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    _git(repo, local_root, "switch", "--quiet", "-c", "wip")
    _commit_file(repo, local_root, "wip.txt")
    source_before = _source_state(repo, local_root)
    config = _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/main"}},
    )
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()

    result, payload = _create(local_root, config, "scratch", wait=False)

    assert (result.returncode, payload.get("base_sha")) == (0, main_sha), _cli_output(
        result
    )
    run_id = payload["run_id"]
    assert isinstance(run_id, str)
    env = LocalRunsEnv(
        local_root=local_root, config_path=config, scratch_repo=repo, base_sha=main_sha
    )
    shown = _wait_for_run_state(env, run_id, TERMINAL_RUN_STATES)
    assert (shown.get("state"), shown.get("base_sha")) == ("completed", main_sha)
    assert _run_files(local_root, run_id) == {
        "snapshot_base": main_sha,
        "revision_parent": main_sha,
        "worktree_head": main_sha,
        "worktree_entries": ["README.md", FIXTURE_OUTPUT, FIXTURE_TURNS],
    }
    assert _source_state(repo, local_root) == source_before


def test_config_refuses_missing_short_or_head_base_ref(
    local_root: Path, run_daemon
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    source_before = _source_state(repo, local_root)
    refused: dict[str, object] = {
        "missing": None,
        "short branch name": "main",
        "HEAD": "HEAD",
        "prefix only": "refs/heads/",
        "remote-tracking ref": "refs/remotes/origin/main",
        "revision expression": "refs/heads/main^{commit}",
        "not a string": 7,
    }

    outcomes: dict[str, object] = {}
    for label, base_ref in refused.items():
        keys: dict[str, object] = {"path": str(repo)}
        if base_ref is not None:
            keys["base_ref"] = base_ref
        config = _write_config(local_root, {"scratch": keys})
        result, payload = _create(local_root, config, "scratch")
        message = payload.get("message")
        outcomes[label] = {
            "returncode": result.returncode,
            "error": payload.get("error"),
            "names the key": isinstance(message, str)
            and "runs.repos.scratch.base_ref" in message,
        }

    assert outcomes == {
        label: {"returncode": 1, "error": "invalid_config", "names the key": True}
        for label in refused
    }
    _assert_no_run_state(local_root)
    assert not (local_root / "logs").exists()
    assert _source_state(repo, local_root) == source_before

    # Control: the full branch name is accepted. A daemon starts only now,
    # because a daemon serving the root would create the state checked above.
    config = _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/main"}},
    )
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()
    result, payload = _create(local_root, config, "scratch")
    assert _outcome(result, payload) == _completed("scratch", main_sha), _cli_output(
        result
    )


def test_config_refuses_bad_turn_timeout(local_root: Path, run_daemon) -> None:
    """`[runs] turn_timeout` is a whole number of minutes from 1 to 1440. Any
    other value is refused with the key named, before anything is stored;
    both ends of the range are accepted."""
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    repo_keys = {"path": str(repo), "base_ref": "refs/heads/main"}

    def write(turn_timeout: str) -> Path:
        config = _write_config(local_root, {"scratch": repo_keys})
        config.write_text(
            f"[runs]\nturn_timeout = {turn_timeout}\n\n{config.read_text('utf-8')}",
            encoding="utf-8",
        )
        return config

    refused = ("0", "1441", "-5", "1.5", '"120"', "true", "[1]")
    outcomes: dict[str, object] = {}
    for value in refused:
        result, payload = _create(local_root, write(value), "scratch")
        message = payload.get("message")
        outcomes[value] = {
            "returncode": result.returncode,
            "error": payload.get("error"),
            "names the key": isinstance(message, str)
            and "runs.turn_timeout" in message,
        }
    assert outcomes == {
        value: {"returncode": 1, "error": "invalid_config", "names the key": True}
        for value in refused
    }
    _assert_no_run_state(local_root)
    assert not (local_root / "logs").exists()

    for value in ("1", "1440"):
        config = write(value)
        daemon = run_daemon(local_root, config)
        assert daemon.notify == "READY=1", daemon.output()
        result, payload = _create(local_root, config, "scratch")
        assert _outcome(result, payload) == _completed("scratch", main_sha), (
            _cli_output(result)
        )
        assert daemon.stop() == 0, daemon.output()


def test_create_refuses_base_ref_missing_from_repo(
    local_root: Path, run_daemon
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    source_before = _source_state(repo, local_root)
    config = _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/release"}},
    )
    # create reaches its own repository checks only while a daemon serves the
    # root, so the daemon runs for the refusal as well as for the control.
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()

    result, payload = _create(local_root, config, "scratch")

    assert {
        "returncode": result.returncode,
        "error": payload.get("error"),
        "run_id": payload.get("run_id"),
    } == {"returncode": 1, "error": "invalid_repo", "run_id": None}, _cli_output(result)
    _assert_no_stored_runs(local_root)
    assert _source_state(repo, local_root) == source_before

    # Control: once the branch exists, the same config starts a run from it.
    _git(repo, local_root, "branch", "release")
    result, payload = _create(local_root, config, "scratch")
    assert _outcome(result, payload) == _completed("scratch", main_sha), _cli_output(
        result
    )


def test_create_selects_among_several_configured_repos(
    local_root: Path, run_daemon
) -> None:
    alpha = local_root / "repos" / "alpha"
    alpha_sha = _seed_scratch_repo(alpha, ceiling=local_root)
    beta = local_root / "repos" / "beta"
    _seed_scratch_repo(beta, ceiling=local_root)
    tagged_sha = _commit_file(beta, local_root, "beta.txt")
    _git(beta, local_root, "tag", "-a", "v1", "-m", "Synthetic release")
    _commit_file(beta, local_root, "after-tag.txt")
    config = _write_config(
        local_root,
        {
            "alpha": {"path": str(alpha), "base_ref": "refs/heads/main"},
            "beta": {"path": str(beta), "base_ref": "refs/tags/v1"},
        },
    )
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()

    alpha_result, alpha_run = _create(local_root, config, "alpha")
    beta_result, beta_run = _create(local_root, config, "beta")
    gamma_result, gamma = _create(local_root, config, "gamma")

    assert {
        "alpha": _outcome(alpha_result, alpha_run),
        "beta": _outcome(beta_result, beta_run),
        "gamma": _outcome(gamma_result, gamma)["error"],
    } == {
        "alpha": _completed("alpha", alpha_sha),
        "beta": _completed("beta", tagged_sha),
        "gamma": "repo_not_allowed",
    }, "\n".join(map(_cli_output, (alpha_result, beta_result, gamma_result)))
    assert _run_files(local_root, alpha_run["run_id"])["worktree_entries"] == [
        "README.md",
        FIXTURE_OUTPUT,
        FIXTURE_TURNS,
    ]
    assert _run_files(local_root, beta_run["run_id"]) == {
        "snapshot_base": tagged_sha,
        "revision_parent": tagged_sha,
        "worktree_head": tagged_sha,
        "worktree_entries": [
            "README.md",
            "beta.txt",
            FIXTURE_OUTPUT,
            FIXTURE_TURNS,
        ],
    }

    listed = _run_romper_cli(
        "run",
        "list",
        "--repo",
        "beta",
        "--config",
        str(config),
        "--local-root",
        str(local_root),
        "--json",
        cwd=local_root,
    )
    assert listed.returncode == 0, _cli_output(listed)
    assert [run["run_id"] for run in json.loads(listed.stdout)["runs"]] == [
        beta_run["run_id"]
    ]


def test_idempotency_key_conflicts_when_base_ref_changes(
    local_root: Path, run_daemon
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    _git(repo, local_root, "branch", "release")
    key = ("--idempotency-key", "synthetic-base-ref-key")
    config = _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/main"}},
    )
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()
    first_result, first = _create(local_root, config, "scratch", *key)
    assert _outcome(first_result, first) == _completed("scratch", main_sha), (
        _cli_output(first_result)
    )

    # Control: the same request replays the run.
    replay_result, replay = _create(local_root, config, "scratch", *key)
    assert (replay_result.returncode, replay.get("run_id")) == (0, first["run_id"])

    # Both refs name the same commit, so only base_ref differs.
    _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/release"}},
    )
    moved_result, moved = _create(local_root, config, "scratch", *key)
    assert (moved_result.returncode, moved.get("error")) == (
        1,
        "idempotency_conflict",
    ), _cli_output(moved_result)


def test_workspace_refuses_base_ref_the_config_would_refuse(
    local_root: Path, tmp_path: Path
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    marker = tmp_path / "upload-pack-ran"
    refs = {
        "HEAD": "HEAD",
        "option": f"--upload-pack=touch {marker} #",
        "control": "refs/heads/main",
    }
    outcomes: dict[str, object] = {}
    layout = RunsLayout.local(local_root)
    try:
        src_git_dir = repo / ".git"
        for index, (label, base_ref) in enumerate(refs.items()):
            outcomes[f"resolve {label}"] = _outcome_of(
                resolve_source_repo, layout, repo, base_ref
            )
            run_id = f"base-ref-check-{index}"
            run_dir_fd = layout.open_run_dir(run_id, create=True)
            try:
                outcomes[f"prepare {label}"] = _outcome_of(
                    prepare_run_workspace,
                    run_dir_fd,
                    layout.run_dir(run_id),
                    src_git_dir,
                    base_ref,
                    main_sha,
                    layout,
                )
            finally:
                os.close(run_dir_fd)
    finally:
        layout.close()

    assert {**outcomes, "upload-pack ran": marker.exists()} == {
        "resolve HEAD": "invalid_config",
        "prepare HEAD": "invalid_config",
        "resolve option": "invalid_config",
        "prepare option": "invalid_config",
        "resolve control": "accepted",
        "prepare control": "accepted",
        "upload-pack ran": False,
    }


def test_fetch_takes_an_unchecked_option_shaped_base_ref_as_a_refspec(
    local_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    marker = tmp_path / "upload-pack-ran"
    monkeypatch.setattr(worktree, "valid_base_ref", lambda _: True)
    layout = RunsLayout.local(local_root)
    try:
        run_dir_fd = layout.open_run_dir("option-ref", create=True)
        try:
            outcome = _outcome_of(
                prepare_run_workspace,
                run_dir_fd,
                layout.run_dir("option-ref"),
                repo / ".git",
                f"--upload-pack=touch {marker} #",
                main_sha,
                layout,
            )
        finally:
            os.close(run_dir_fd)
    finally:
        layout.close()

    assert (outcome, marker.exists()) == ("git_failed", False)


def _outcome_of(call: Callable[..., object], *args: object) -> str:
    try:
        call(*args)
    except RunError as error:
        return error.code
    return "accepted"


def test_config_refuses_a_sandbox_way_out_that_is_half_named(
    local_root: Path,
) -> None:
    """`[runs.sandbox]` egress and resolver are one way out, so one without the
    other is refused with the key named, and so is a resolver that is not a
    plain address or an egress path that is not absolute. Nothing is stored."""
    repo = local_root / "repos" / "scratch"
    _seed_scratch_repo(repo, ceiling=local_root)
    repo_keys = {"path": str(repo), "base_ref": "refs/heads/main"}

    def write(table: str) -> Path:
        config = _write_config(local_root, {"scratch": repo_keys})
        config.write_text(
            f'{config.read_text("utf-8")}\n[runs.sandbox]\nbwrap = "/usr/bin/bwrap"\n{table}',
            encoding="utf-8",
        )
        return config

    refused = {
        "a helper with no resolver": 'egress = "/usr/bin/slirp4netns"\n',
        "a resolver with no helper": 'resolver = "10.0.0.53"\n',
        "a relative helper": 'egress = "slirp4netns"\nresolver = "10.0.0.53"\n',
        "a resolver that is a name": (
            'egress = "/usr/bin/slirp4netns"\nresolver = "dns.example.com"\n'
        ),
        "a resolver with a prefix": (
            'egress = "/usr/bin/slirp4netns"\nresolver = "10.0.0.53/32"\n'
        ),
        "a key of its own": (
            'egress = "/usr/bin/slirp4netns"\nresolver = "10.0.0.53"\nhelper = "x"\n'
        ),
    }
    outcomes: dict[str, object] = {}
    for label, table in refused.items():
        result, payload = _create(local_root, write(table), "scratch")
        message = payload.get("message")
        outcomes[label] = {
            "returncode": result.returncode,
            "error": payload.get("error"),
            "names the table": isinstance(message, str) and "runs.sandbox" in message,
        }
    assert outcomes == {
        label: {"returncode": 1, "error": "invalid_config", "names the table": True}
        for label in refused
    }
    _assert_no_run_state(local_root)

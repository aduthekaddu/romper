"""Runs read from operator bare mirrors and refuse metadata others could change."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_runs_config_e2e import (
    _commit_file,
    _completed,
    _create,
    _git,
    _outcome,
    _write_config,
)
from test_runs_core_e2e import (
    CLI_TIMEOUT_SECONDS,
    FAULT_DRIVER_SCRIPT,
    LocalRunsEnv,
    _assert_no_run_state,
    _cli_output,
    _git_env,
    _observer_lines,
    _romper_executable,
    _run_git,
    _seed_scratch_repo,
)


@pytest.fixture
def local_root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "local-root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def _seed_upstream(local_root: Path) -> Path:
    upstream = local_root.parent / "upstream"
    _seed_scratch_repo(upstream, ceiling=upstream.parent)
    _git(upstream, upstream.parent, "branch", "wip")
    _git(upstream, upstream.parent, "tag", "-a", "v1", "-m", "Synthetic release")
    return upstream


def _clone(local_root: Path, kind: str, upstream: Path, name: str) -> Path:
    target = local_root / "repos" / name
    _run_git(
        local_root,
        "clone",
        "--quiet",
        kind,
        upstream.as_uri(),
        str(target),
        ceiling=local_root,
    )
    return target


def _bare_repo_state(repo: Path, local_root: Path) -> dict[str, object]:
    return {
        "refs": _git(
            repo, local_root, "for-each-ref", "--format=%(refname) %(objectname)"
        ).splitlines(),
        "config": (repo / "config").read_bytes(),
        "fsck": _git(repo, local_root, "fsck", "--strict", "--no-progress"),
    }


def _refusal(local_root: Path, config: Path, repo: str) -> dict[str, object]:
    result, payload = _create(local_root, config, repo)
    return {
        "returncode": result.returncode,
        "error": payload.get("error"),
        "run_id": payload.get("run_id"),
    }


REFUSED = {"returncode": 1, "error": "invalid_repo", "run_id": None}


def test_create_accepts_real_mirror_and_bare_clones(
    local_root: Path, run_daemon
) -> None:
    upstream = _seed_upstream(local_root)
    mirror = _clone(local_root, "--mirror", upstream, "mirror.git")
    main_sha = _commit_file(upstream, upstream.parent, "second.txt")
    _run_git(mirror, "fetch", "--quiet", ceiling=local_root)
    bare = _clone(local_root, "--bare", upstream, "bare.git")
    fetch_head = mirror / "FETCH_HEAD"
    assert fetch_head.is_file() and not fetch_head.is_symlink()
    repos = {"mirror": mirror, "bare": bare}
    before = {slug: _bare_repo_state(path, local_root) for slug, path in repos.items()}
    config = _write_config(
        local_root,
        {
            slug: {"path": str(path), "base_ref": "refs/heads/main"}
            for slug, path in repos.items()
        },
    )
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()

    outcomes = {}
    for slug in repos:
        result, payload = _create(local_root, config, slug)
        outcomes[slug] = {
            **_outcome(result, payload),
            "message": payload.get("message"),
        }

    assert outcomes == {
        slug: {**_completed(slug, main_sha), "message": None} for slug in repos
    }
    assert {
        slug: _bare_repo_state(path, local_root) for slug, path in repos.items()
    } == before

    # Control: FETCH_HEAD passes only as an owned, single-link regular file.
    fetch_head_bytes = fetch_head.read_bytes()
    outside = local_root.parent / "fetch-head-outside"
    outside.write_bytes(fetch_head_bytes)
    fetch_head.unlink()
    fetch_head.symlink_to(outside)
    refusals = {"symlink": _refusal(local_root, config, "mirror")}
    fetch_head.unlink()
    os.mkfifo(fetch_head, 0o600)
    refusals["fifo"] = _refusal(local_root, config, "mirror")
    fetch_head.unlink()
    fetch_head.write_bytes(fetch_head_bytes)
    fetch_head.chmod(0o644)
    second_link = local_root.parent / "fetch-head-second-link"
    os.link(fetch_head, second_link)
    refusals["second link"] = _refusal(local_root, config, "mirror")
    second_link.unlink()

    assert refusals == {label: REFUSED for label in ("symlink", "fifo", "second link")}


def test_create_names_hard_links_and_the_fix_for_a_plain_path_clone(
    local_root: Path,
    run_daemon,
) -> None:
    upstream = _seed_upstream(local_root)
    main_sha = _git(upstream, upstream.parent, "rev-parse", "refs/heads/main")
    repos = {
        "linked": local_root / "repos" / "linked.git",
        "unlinked": local_root / "repos" / "unlinked.git",
    }
    for slug, options in (("linked", ()), ("unlinked", ("--no-hardlinks",))):
        _run_git(
            local_root,
            "clone",
            "--quiet",
            "--mirror",
            *options,
            str(upstream),
            str(repos[slug]),
            ceiling=local_root,
        )
    assert any(
        path.lstat().st_nlink > 1
        for path in (repos["linked"] / "objects").rglob("*")
        if path.is_file()
    )
    config = _write_config(
        local_root,
        {
            slug: {"path": str(path), "base_ref": "refs/heads/main"}
            for slug, path in repos.items()
        },
    )

    result, payload = _create(local_root, config, "linked")
    message = payload.get("message")
    assert {
        "returncode": result.returncode,
        "error": payload.get("error"),
        "names hard links": isinstance(message, str) and "hard link" in message,
        "names the fix": isinstance(message, str) and "--no-hardlinks" in message,
    } == {
        "returncode": 1,
        "error": "invalid_repo",
        "names hard links": True,
        "names the fix": True,
    }, _cli_output(result)
    _assert_no_run_state(local_root)

    # Control: the same upstream cloned with the named fix starts a run. The
    # daemon starts only here, because the refusal above leaves no state.
    daemon = run_daemon(local_root, config)
    assert daemon.notify == "READY=1", daemon.output()
    result, payload = _create(local_root, config, "unlinked")
    assert _outcome(result, payload) == _completed("unlinked", main_sha), _cli_output(
        result
    )


def _add_config(local_root: Path, config_file: Path, key: str, value: str) -> None:
    _run_git(
        local_root,
        "config",
        "--file",
        str(config_file),
        "--add",
        key,
        value,
        ceiling=local_root,
    )


def test_mirror_config_still_refuses_active_keys(local_root: Path) -> None:
    upstream = _seed_upstream(local_root)
    mirror = _clone(local_root, "--mirror", upstream, "mirror.git")
    _run_git(mirror, "fetch", "--quiet", ceiling=local_root)
    main_sha = _git(mirror, local_root, "rev-parse", "refs/heads/main")
    mirror_config = mirror / "config"
    for key, value in (
        ("remote.origin.prune", "true"),
        ("remote.origin.pruneTags", "true"),
        ("remote.origin.tagOpt", "--no-tags"),
        ("branch.main.remote", "origin"),
        ("branch.main.merge", "refs/heads/main"),
    ):
        _add_config(local_root, mirror_config, key, value)
    config_before = mirror_config.read_bytes()
    config = _write_config(
        local_root,
        {"mirror": {"path": str(mirror), "base_ref": "refs/heads/main"}},
    )
    refused = {
        "remote uploadpack": ("remote.origin.uploadpack", "/bin/false"),
        "remote receivepack": ("remote.origin.receivepack", "/bin/false"),
        "remote proxy": ("remote.origin.proxy", "http://proxy.example.com:3128"),
        "remote pushurl": ("remote.origin.pushurl", "https://example.com/push.git"),
        "url insteadOf": ("url.https://example.com/.insteadOf", upstream.as_uri()),
        "include": ("include.path", os.devnull),
        "includeIf": ("includeIf.gitdir:/.path", os.devnull),
        "core sshCommand": ("core.sshCommand", "/bin/false"),
        "core fsmonitor": ("core.fsmonitor", "/bin/false"),
        "remote name": ("remote.bad..name.url", upstream.as_uri()),
        "url with leading dash": ("remote.origin.url", "-uexample"),
        "url with a control character": (
            "remote.origin.url",
            "https://example.com/\x01",
        ),
        "fetch without destination": ("remote.origin.fetch", "refs/heads/main"),
        "fetch with one wildcard": ("remote.origin.fetch", "+refs/*:refs/heads/main"),
        "fetch source outside refs/": ("remote.origin.fetch", "+HEAD:refs/heads/main"),
        "fetch with two wildcards": ("remote.origin.fetch", "+refs/*/*:refs/*/*"),
        "mirror not a boolean": ("remote.origin.mirror", "sometimes"),
        "tagOpt other value": ("remote.origin.tagOpt", "--all"),
        "branch remote not a remote name": ("branch.main.remote", "bad..name"),
        "branch merge outside refs/heads/": ("branch.main.merge", "refs/tags/v1"),
    }

    outcomes = {}
    for label, (key, value) in refused.items():
        _add_config(local_root, mirror_config, key, value)
        try:
            outcomes[label] = _refusal(local_root, config, "mirror")
        finally:
            mirror_config.write_bytes(config_before)

    assert outcomes == {label: REFUSED for label in refused}
    _assert_no_run_state(local_root)

    # Control: the same mirror, with every accepted remote and branch key and
    # without the added one, starts a run.
    result, payload = _create(local_root, config, "mirror")
    assert _outcome(result, payload) == _completed("mirror", main_sha), _cli_output(
        result
    )
    assert mirror_config.read_bytes() == config_before


def test_repo_refuses_group_writable_git_metadata(local_root: Path) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    git_dir = repo / ".git"
    loose_object = min((git_dir / "objects").glob("[0-9a-f][0-9a-f]/*"))
    config = _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/main"}},
    )
    targets = {
        "parent directory in the local root": (repo.parent, stat.S_IWGRP),
        "repository directory": (repo, stat.S_IWGRP),
        "git directory": (git_dir, stat.S_IWGRP),
        "loose object": (loose_object, stat.S_IWGRP),
        "ref directory": (git_dir / "refs" / "heads", stat.S_IWGRP),
        "config": (git_dir / "config", stat.S_IWGRP),
        "config, other write": (git_dir / "config", stat.S_IWOTH),
    }

    outcomes = {}
    for label, (path, bit) in targets.items():
        mode = stat.S_IMODE(path.lstat().st_mode)
        assert not mode & (stat.S_IWGRP | stat.S_IWOTH)
        path.chmod(mode | bit)
        try:
            result, payload = _create(local_root, config, "scratch")
        finally:
            path.chmod(mode)
        message = payload.get("message")
        outcomes[label] = {
            "returncode": result.returncode,
            "error": payload.get("error"),
            "names the fix": isinstance(message, str) and "chmod -R go-w" in message,
        }

    assert outcomes == {
        label: {"returncode": 1, "error": "invalid_repo", "names the fix": True}
        for label in targets
    }
    _assert_no_run_state(local_root)

    # Control: the same repository without the bit starts a run.
    result, payload = _create(local_root, config, "scratch")
    assert _outcome(result, payload) == _completed("scratch", main_sha), _cli_output(
        result
    )


def _run_store_holds(local_root: Path, run_id: object, sha: str) -> bool:
    store = local_root / "state" / "runs" / str(run_id) / "snapshots.git"
    if not store.is_dir():
        return False
    probe = subprocess.run(
        ["git", "--git-dir", str(store), "cat-file", "-e", f"{sha}^{{commit}}"],
        env=_git_env(local_root),
        capture_output=True,
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
    )
    return probe.returncode == 0


GROUP_WRITE_FAULTS = ("group_write_after_resolve", "group_write_after_tree_check")


def _create_scratch_run_with_fault(
    runs_env: LocalRunsEnv,
    *,
    prompt: str,
    fault: str,
    observer_path: Path,
    target: Path,
) -> subprocess.CompletedProcess[str]:
    """Create one run with the fault inside the create process itself: the
    repository turns group-writable between create's own checks, so create
    refuses before it stores a run. The 3A path, which B8 replaces."""
    assert FAULT_DRIVER_SCRIPT.is_file() and not FAULT_DRIVER_SCRIPT.is_symlink()
    return subprocess.run(
        [
            sys.executable,
            "-P",
            str(FAULT_DRIVER_SCRIPT),
            "--fault",
            fault,
            "--observer",
            str(observer_path),
            "--romper-bin",
            str(_romper_executable()),
            "--target",
            str(target),
            "--",
            "run",
            "create",
            "--repo",
            "scratch",
            "--agent",
            "codex",
            "--prompt",
            prompt,
            "--wait",
            "--config",
            str(runs_env.config_path),
            "--local-root",
            str(runs_env.local_root),
            "--json",
        ],
        cwd=runs_env.local_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
    )


def test_repo_made_group_writable_after_resolve_is_never_fetched(
    local_root: Path, tmp_path: Path
) -> None:
    repo = local_root / "repos" / "scratch"
    main_sha = _seed_scratch_repo(repo, ceiling=local_root)
    config = _write_config(
        local_root,
        {"scratch": {"path": str(repo), "base_ref": "refs/heads/main"}},
    )
    env = LocalRunsEnv(
        local_root=local_root,
        config_path=config,
        scratch_repo=repo,
        base_sha=main_sha,
    )
    mode = stat.S_IMODE(repo.lstat().st_mode)
    assert not mode & (stat.S_IWGRP | stat.S_IWOTH)

    outcomes = {}
    for fault in GROUP_WRITE_FAULTS:
        observer = tmp_path / f"{fault}.json"
        try:
            result = _create_scratch_run_with_fault(
                env,
                prompt="SYNTHETIC-GROUP-WRITE-AFTER-RESOLVE",
                fault=fault,
                observer_path=observer,
                target=repo,
            )
        finally:
            repo.chmod(mode)
        payload = json.loads(result.stdout)
        message = payload.get("message")
        outcomes[fault] = {
            "repo made group-writable": _observer_lines(observer)[0]["target_mode"]
            == mode | stat.S_IWGRP,
            "returncode": result.returncode,
            "error": payload.get("error"),
            "names the fix": isinstance(message, str) and "chmod -R go-w" in message,
            "run store holds the source commit": _run_store_holds(
                local_root, payload.get("run_id"), main_sha
            ),
        }

    assert outcomes == {
        fault: {
            "repo made group-writable": True,
            "returncode": 1,
            "error": "invalid_repo",
            "names the fix": True,
            "run store holds the source commit": False,
        }
        for fault in GROUP_WRITE_FAULTS
    }

    # Control: the same repository, left without the bit, starts a run whose
    # store holds the source commit.
    result, payload = _create(local_root, config, "scratch")
    assert _outcome(result, payload) == _completed("scratch", main_sha), _cli_output(
        result
    )
    assert _run_store_holds(local_root, payload.get("run_id"), main_sha)

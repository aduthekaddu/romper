"""Run tokens: a private record per client, printed once, and a store that
shares no directory and no file format with the MCP tokens."""

import hashlib
import json
import os
import pty
import select
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import CLI_TIMEOUT_SECONDS, romper_executable
from test_runs_host_layout import _host_layout, _host_root, _mkdir

from romper.mcp.tokens import AUTH_SCOPES, Tokens
from romper.runs import RunError
from romper.runs.layout import RunsLayout
from romper.runs.tokens import MAX_RECORD_BYTES, RunsTokens

ALL_SCOPES = ("runs:create", "runs:publish", "runs:read", "runs:steer", "runs:stop")
# Where a local root keeps its run tokens; a host keeps them in
# /etc/romper/secrets/runs-tokens.
LOCAL_TOKENS_PARTS = ("state", "runs-tokens")


@pytest.fixture
def local_root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "local-root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    lines: list[str] = []
    for slug in ("scratch", "other"):
        (root / slug).mkdir(mode=0o700)
        lines += [
            f"[runs.repos.{slug}]",
            f"path = {json.dumps(str(root / slug))}",
            'base_ref = "refs/heads/main"',
            "",
        ]
    config = root / "romper.toml"
    config.write_text("\n".join(lines), encoding="utf-8")
    config.chmod(0o600)
    return root


def _tokens_dir(local_root: Path) -> Path:
    return local_root.joinpath(*LOCAL_TOKENS_PARTS)


@contextmanager
def _local_tokens(root: Path) -> Iterator[RunsTokens]:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    layout = RunsLayout.local(root)
    try:
        yield RunsTokens(layout)
    finally:
        layout.close()


def _records(local_root: Path) -> list[str]:
    directory = _tokens_dir(local_root)
    if not directory.exists():
        return []
    return sorted(path.name for path in directory.iterdir() if path.name != ".lock")


def _token_args(local_root: Path, action: str, *args: str) -> list[str]:
    extra = ["--config", str(local_root / "romper.toml")] if action == "add" else []
    return [
        "run",
        "token",
        action,
        *args,
        *extra,
        "--local-root",
        str(local_root),
        "--json",
    ]


def _in_terminal(local_root: Path, *args: str) -> tuple[int, str]:
    """Run romper with stdin, stdout and stderr on one pseudo-terminal, and
    return its exit code and everything it wrote there.

    The umask is the loose one an operator's shell usually has, so the private
    mode of a token record and of its directory is the command's own doing and
    not the umask's.
    """
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [romper_executable(), *args],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=local_root,
        umask=0o022,
    )
    os.close(slave)
    raw = bytearray()
    try:
        deadline = time.monotonic() + CLI_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.1)[0]:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            raw.extend(chunk)
        returncode = proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(master)
    return returncode, raw.decode("utf-8").replace("\r\n", "\n")


def _piped(local_root: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        [romper_executable(), *args],
        cwd=local_root,
        capture_output=True,
        text=True,
        check=False,
        timeout=CLI_TIMEOUT_SECONDS,
        **kwargs,
    )


def _add(local_root: Path, name: str, *args: str) -> tuple[int, str]:
    return _in_terminal(local_root, *_token_args(local_root, "add", name, *args))


def _name(grant) -> str | None:
    return None if grant is None else grant.name


def _grant_fields(grant) -> tuple:
    return (grant.name, grant.digest, grant.scopes, grant.repos)


def test_token_add_prints_one_bearer_and_writes_a_private_record(local_root):
    returncode, output = _add(
        local_root,
        "proof",
        "--scope",
        "runs:steer,runs:read,runs:read",
        "--repo",
        "scratch",
    )
    assert returncode == 0, output
    lines = output.split()
    assert len(lines) == 1, output
    bearer = lines[0]
    assert len(bearer) >= 43
    digest = hashlib.sha256(bearer.encode()).hexdigest()

    directory = _tokens_dir(local_root)
    assert stat.S_IMODE(directory.lstat().st_mode) == 0o700
    assert _records(local_root) == ["proof.json"]
    record = directory / "proof.json"
    info = record.lstat()
    assert stat.S_ISREG(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert info.st_nlink == 1
    assert json.loads(record.read_text(encoding="utf-8")) == {
        "sha256": digest,
        "scopes": ["runs:read", "runs:steer"],
        "repos": ["scratch"],
    }
    for path in local_root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            assert bearer.encode() not in path.read_bytes(), path

    with _local_tokens(local_root) as tokens:
        grant = tokens.authenticate(bearer)
        assert grant is not None and _grant_fields(grant) == (
            "proof",
            digest,
            frozenset({"runs:read", "runs:steer"}),
            frozenset({"scratch"}),
        )

        before = record.read_bytes()
        again, refusal = _add(
            local_root, "proof", "--scope", "runs:read", "--repo", "scratch"
        )
        assert again == 1, refusal
        assert json.loads(refusal.strip().splitlines()[-1])["error"] == "token_exists"
        assert record.read_bytes() == before
        assert tokens.authenticate(bearer) is not None


@pytest.mark.parametrize("redirected", ["stdout", "stdin"])
def test_token_add_refuses_redirected_output(local_root, redirected):
    args = _token_args(
        local_root, "add", "proof", "--scope", "runs:read", "--repo", "scratch"
    )
    if redirected == "stdout":
        result = _piped(local_root, *args, stdin=subprocess.DEVNULL)
        returncode, output = result.returncode, result.stdout + result.stderr
    else:
        returncode, output = _in_terminal_with_stdin_null(local_root, *args)
    assert returncode == 1, output
    assert json.loads(output.strip().splitlines()[-1])["error"] == "terminal_required"
    assert _records(local_root) == []


def _in_terminal_with_stdin_null(local_root: Path, *args: str) -> tuple[int, str]:
    master, slave = pty.openpty()
    try:
        result = subprocess.run(
            [romper_executable(), *args],
            stdin=subprocess.DEVNULL,
            stdout=slave,
            stderr=slave,
            cwd=local_root,
            check=False,
            timeout=CLI_TIMEOUT_SECONDS,
        )
        os.close(slave)
        slave = -1
        raw = bytearray()
        while select.select([master], [], [], 0.1)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            raw.extend(chunk)
        return result.returncode, raw.decode("utf-8").replace("\r\n", "\n")
    finally:
        if slave >= 0:
            os.close(slave)
        os.close(master)


@pytest.mark.parametrize(
    ("scope", "repo", "code"),
    [
        ("runs:admin", "scratch", "invalid_scope"),
        ("runs:*", "scratch", "invalid_scope"),
        ("*", "scratch", "invalid_scope"),
        ("mcp", "scratch", "invalid_scope"),
        ("RUNS:READ", "scratch", "invalid_scope"),
        ("", "scratch", "invalid_scope"),
        ("runs:read,", "scratch", "invalid_scope"),
        ("runs:read", "missing", "repo_not_allowed"),
        ("runs:read", "scratch,missing", "repo_not_allowed"),
        ("runs:read", "*", "repo_not_allowed"),
        ("runs:read", "Scratch", "repo_not_allowed"),
        ("runs:read", "../scratch", "repo_not_allowed"),
        ("runs:read", "", "repo_not_allowed"),
        ("runs:read", "scratch,", "repo_not_allowed"),
    ],
)
def test_token_add_refuses_an_unknown_scope_or_repo(local_root, scope, repo, code):
    returncode, output = _add(local_root, "proof", "--scope", scope, "--repo", repo)
    assert returncode == 1, output
    assert json.loads(output.strip().splitlines()[-1])["error"] == code
    assert _records(local_root) == []


def test_token_list_never_prints_a_digest(local_root):
    first_code, first = _add(
        local_root, "first", "--scope", "runs:read", "--repo", "scratch,other"
    )
    second_code, second = _add(
        local_root, "second", "--scope", "runs:stop,runs:create", "--repo", "other"
    )
    assert (first_code, second_code) == (0, 0), (first, second)
    digests = [
        hashlib.sha256(bearer.strip().encode()).hexdigest()
        for bearer in (first, second)
    ]

    listed = _piped(local_root, *_token_args(local_root, "list"))
    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout) == {
        "tokens": [
            {"name": "first", "scopes": ["runs:read"], "repos": ["other", "scratch"]},
            {
                "name": "second",
                "scopes": ["runs:create", "runs:stop"],
                "repos": ["other"],
            },
        ]
    }
    text = _piped(local_root, "run", "token", "list", "--local-root", str(local_root))
    assert text.returncode == 0, text.stderr
    assert "first" in text.stdout and "second" in text.stdout
    for output in (listed.stdout + listed.stderr, text.stdout + text.stderr):
        for digest in digests:
            assert digest not in output
            assert digest[:16] not in output
        for bearer in (first.strip(), second.strip()):
            assert bearer not in output


def test_revoked_token_stops_authenticating(local_root):
    bearers = {}
    for name in ("first", "second"):
        returncode, output = _add(
            local_root, name, "--scope", "runs:read", "--repo", "scratch"
        )
        assert returncode == 0, output
        bearers[name] = output.strip()
    with _local_tokens(local_root) as tokens:
        assert {_name(tokens.authenticate(b)) for b in bearers.values()} == {
            "first",
            "second",
        }

        revoked = _piped(local_root, *_token_args(local_root, "revoke", "first"))
        assert revoked.returncode == 0, revoked.stderr
        assert json.loads(revoked.stdout) == {"revoked": 1}
        assert tokens.authenticate(bearers["first"]) is None
        assert _name(tokens.authenticate(bearers["second"])) == "second"

        again = _piped(local_root, *_token_args(local_root, "revoke", "first"))
        assert again.returncode == 0, again.stderr
        assert json.loads(again.stdout) == {"revoked": 0}

        everything = _piped(local_root, *_token_args(local_root, "revoke", "--all"))
        assert everything.returncode == 0, everything.stderr
        assert json.loads(everything.stdout) == {"revoked": 1}
        assert tokens.authenticate(bearers["second"]) is None
        assert _records(local_root) == []


def test_mcp_token_never_authenticates_to_runs(tmp_path):
    mcp = Tokens(tmp_path / "secrets" / "mcp-tokens")
    with _local_tokens(tmp_path / "runs-root") as runs:
        control = runs.add("control", scopes=ALL_SCOPES, repos=["scratch"])
        assert _name(runs.authenticate(control)) == "control"
        for index, scope in enumerate(("mcp", "usage-sync", "mcp,mcp:exec")):
            name = f"desktop-{index}"
            bearer = mcp.add(name, scope=scope)
            assert mcp.authenticate(bearer, scope.split(",")[-1]) == name
            assert runs.authenticate(bearer) is None
            # Even the MCP record itself, dropped into the run token directory
            # under either suffix, is not a run token.
            for suffix in (".json", ".sha256"):
                copy = runs.directory / f"{name}{suffix}"
                shutil.copyfile(mcp.directory / f"{name}.sha256", copy)
                copy.chmod(0o600)
                assert runs.authenticate(bearer) is None
        assert _name(runs.authenticate(control)) == "control"


def test_run_token_never_authenticates_to_mcp(tmp_path):
    mcp = Tokens(tmp_path / "secrets" / "mcp-tokens")
    with _local_tokens(tmp_path / "runs-root") as runs:
        control = mcp.add("control", scope="mcp,mcp:exec")
        assert mcp.authenticate(control, "mcp:exec") == "control"
        bearer = runs.add("proof", scopes=ALL_SCOPES, repos=["scratch", "other"])
        assert _name(runs.authenticate(bearer)) == "proof"
        for scope in sorted(AUTH_SCOPES):
            assert mcp.authenticate(bearer, scope) is None
        # Even the run record itself, dropped into the MCP token directory under
        # either suffix, is not an MCP token.
        for suffix in (".json", ".sha256"):
            copy = mcp.directory / f"proof{suffix}"
            shutil.copyfile(runs.directory / "proof.json", copy)
            copy.chmod(0o600)
            for scope in sorted(AUTH_SCOPES):
                assert mcp.authenticate(bearer, scope) is None
        assert mcp.authenticate(control, "mcp:exec") == "control"


def test_romper_token_revoke_all_keeps_run_tokens(tmp_path, monkeypatch, capsys):
    from romper.cli import main
    from romper.commands import mcp as mcp_command

    secrets = tmp_path / "secrets"
    mcp = Tokens(secrets / "mcp-tokens")
    with _local_tokens(tmp_path / "runs-root") as runs:
        desktop = mcp.add("shared-name")
        run_bearer = runs.add("shared-name", scopes=["runs:read"], repos=["scratch"])
        monkeypatch.setattr(mcp_command.services, "become_root", lambda: None)
        monkeypatch.setattr(mcp_command, "Tokens", lambda: mcp)

        assert main(["token", "revoke", "--all"]) == 0
        assert "Revoked 1 clients." in capsys.readouterr().out
        assert mcp.authenticate(desktop) is None
        assert _name(runs.authenticate(run_bearer)) == "shared-name"
        assert sorted(p.name for p in runs.directory.iterdir()) == [
            ".lock",
            "shared-name.json",
        ]


def _valid(digest: str) -> dict[str, object]:
    return {"sha256": digest, "scopes": ["runs:read"], "repos": ["scratch"]}


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _json(change: Callable[[dict], object]) -> Callable[[Path, str], None]:
    def build(path: Path, digest: str) -> None:
        record = _valid(digest)
        result = change(record)
        _write(path, json.dumps(record if result is None else result))

    return build


def _public(path: Path, digest: str) -> None:
    _write(path, json.dumps(_valid(digest)))
    path.chmod(0o644)


def _symlink(path: Path, digest: str) -> None:
    outside = path.parent.parent / "outside.json"
    _write(outside, json.dumps(_valid(digest)))
    path.symlink_to(outside)


def _hardlink(path: Path, digest: str) -> None:
    outside = path.parent.parent / "outside.json"
    _write(outside, json.dumps(_valid(digest)))
    os.link(outside, path)


def _oversize(path: Path, digest: str) -> None:
    _write(path, json.dumps(_valid(digest)) + " " * 4096)


def _directory(path: Path, digest: str) -> None:
    path.mkdir(mode=0o700)


MALFORMED: dict[str, Callable[[Path, str], None]] = {
    "extra key": _json(lambda r: r.update(version=1)),
    "missing repos": _json(lambda r: r.pop("repos")),
    "upper-case digest": _json(lambda r: r.update(sha256=r["sha256"].upper())),
    "short digest": _json(lambda r: r.update(sha256=r["sha256"][:63])),
    "empty scopes": _json(lambda r: r.update(scopes=[])),
    "unknown scope": _json(lambda r: r.update(scopes=["runs:admin"])),
    "wildcard scope": _json(lambda r: r.update(scopes=["runs:*"])),
    "unsorted scopes": _json(lambda r: r.update(scopes=["runs:steer", "runs:read"])),
    "duplicate scope": _json(lambda r: r.update(scopes=["runs:read", "runs:read"])),
    "scopes as a string": _json(lambda r: r.update(scopes="runs:read")),
    "empty repos": _json(lambda r: r.update(repos=[])),
    "wildcard repo": _json(lambda r: r.update(repos=["*"])),
    "bad repo slug": _json(lambda r: r.update(repos=["Scratch"])),
    "repo as a number": _json(lambda r: r.update(repos=[1])),
    "an array": _json(lambda r: [r]),
    "duplicate key": lambda path, digest: _write(
        path,
        json.dumps(_valid(digest))[:-1] + ', "repos": ["other"]}',
    ),
    "not json": lambda path, digest: _write(path, digest + "\n"),
    "public mode": _public,
    "symbolic link": _symlink,
    "second hard link": _hardlink,
    "over 4 KiB": _oversize,
    "a directory": _directory,
}


@pytest.mark.parametrize("defect", sorted(MALFORMED))
def test_malformed_token_file_authenticates_nothing_and_blocks_no_other_token(
    local_root, defect
):
    returncode, output = _add(
        local_root, "good", "--scope", "runs:read", "--repo", "scratch"
    )
    assert returncode == 0, output
    good = output.strip()
    directory = _tokens_dir(local_root)
    bad_bearer = "bad-bearer-" + "x" * 40
    bad_digest = hashlib.sha256(bad_bearer.encode()).hexdigest()
    # Sorted before "good", so a reader that stopped at it would miss "good".
    MALFORMED[defect](directory / "bad.json", bad_digest)

    with _local_tokens(local_root) as tokens:
        assert tokens.authenticate(bad_bearer) is None
        assert _name(tokens.authenticate(good)) == "good"

    listed = _piped(local_root, *_token_args(local_root, "list"))
    assert listed.returncode == 0, listed.stderr
    assert [token["name"] for token in json.loads(listed.stdout)["tokens"]] == ["good"]


def test_token_add_refuses_a_record_its_reader_would_refuse(tmp_path: Path) -> None:
    """A bearer is printed once, so it is never printed for a record that
    authenticates nothing.

    The reader refuses a record over 4 KiB whole, as it refuses every other
    defect, so a record that many repositories push past the bound has to be
    refused where it is written and not where it is read.
    """
    with _local_tokens(tmp_path / "runs-root") as tokens:
        many = [f"repo-{index:04d}" for index in range(MAX_RECORD_BYTES // 8)]

        with pytest.raises(RunError) as refusal:
            tokens.add("too-big", scopes=("runs:read",), repos=many)

        assert refusal.value.code == "token_too_large"
        assert str(MAX_RECORD_BYTES) in refusal.value.message
        assert not (tokens.directory / "too-big.json").exists()
        # The bound the writer holds is the reader's own: one more repository than
        # a record can hold is refused, and the record just inside it is kept.
        fits = many[: len(many) // 2]
        bearer = tokens.add("fits", scopes=("runs:read",), repos=fits)
        assert len(
            json.loads((tokens.directory / "fits.json").read_bytes())["repos"]
        ) == len(fits)
        assert tokens.authenticate(bearer) is not None


@pytest.mark.parametrize(
    "fault",
    ["linked_tokens", "dangling_tokens", "open_tokens", "open_state", "linked_state"],
)
def test_token_cli_refuses_linked_or_open_token_directory(
    local_root: Path, tmp_path: Path, fault: str
) -> None:
    returncode, output = _add(
        local_root, "good", "--scope", "runs:read", "--repo", "scratch"
    )
    assert returncode == 0, output
    tokens_dir = _tokens_dir(local_root)
    state_dir = local_root / "state"
    elsewhere = tmp_path / "elsewhere"
    moved_record: Path | None = None

    try:
        if fault == "linked_tokens":
            shutil.move(str(tokens_dir), str(elsewhere))
            elsewhere.chmod(0o700)
            tokens_dir.symlink_to(elsewhere)
            moved_record = elsewhere / "good.json"
        elif fault == "dangling_tokens":
            shutil.rmtree(tokens_dir)
            tokens_dir.symlink_to(tmp_path / "missing")
        elif fault == "open_tokens":
            tokens_dir.chmod(0o750)
            moved_record = tokens_dir / "good.json"
        elif fault == "open_state":
            state_dir.chmod(0o755)
            moved_record = tokens_dir / "good.json"
        else:
            shutil.move(str(state_dir), str(elsewhere))
            elsewhere.chmod(0o700)
            state_dir.symlink_to(elsewhere)
            moved_record = elsewhere / "runs-tokens" / "good.json"

        listed = _piped(local_root, *_token_args(local_root, "list"))
        assert listed.returncode == 1, listed.stdout + listed.stderr
        assert json.loads(listed.stdout)["error"] == "store_unavailable", listed.stdout

        added_code, added_out = _add(
            local_root, "second", "--scope", "runs:read", "--repo", "scratch"
        )
        assert added_code == 1, added_out
        assert (
            json.loads(added_out.strip().splitlines()[-1])["error"]
            == "store_unavailable"
        ), added_out

        revoked = _piped(local_root, *_token_args(local_root, "revoke", "good"))
        assert revoked.returncode == 1, revoked.stdout + revoked.stderr
        assert json.loads(revoked.stdout)["error"] == "store_unavailable", (
            revoked.stdout
        )

        revoked_all = _piped(local_root, *_token_args(local_root, "revoke", "--all"))
        assert revoked_all.returncode == 1, revoked_all.stdout + revoked_all.stderr
        assert json.loads(revoked_all.stdout)["error"] == "store_unavailable", (
            revoked_all.stdout
        )

        if moved_record is not None:
            assert moved_record.is_file()
            assert not (moved_record.parent / "second.json").exists()
        if fault == "open_tokens":
            assert stat.S_IMODE(tokens_dir.lstat().st_mode) == 0o750
    finally:
        if state_dir.is_dir() and not state_dir.is_symlink():
            state_dir.chmod(0o700)
            if tokens_dir.is_dir() and not tokens_dir.is_symlink():
                tokens_dir.chmod(0o700)


def _host_secrets_root(tmp_path: Path) -> Path:
    root = _host_root(tmp_path)
    current = root
    for part in ("etc", "romper", "secrets"):
        current = _mkdir(current / part, 0o755)
    current.chmod(0o700)
    return root


def test_host_token_store_creates_only_runs_tokens_and_handles_absent_dir(
    tmp_path: Path,
) -> None:
    root = _host_secrets_root(tmp_path)
    layout = _host_layout(root)
    try:
        tokens = RunsTokens(layout)
        assert tokens.grants() == []
        assert tokens.authenticate("absent-bearer-" + "x" * 32) is None
        assert tokens.read("missing") is None
        assert tokens.revoke("missing") is False
        assert tokens.revoke_all() == 0
        assert not layout.tokens_dir.exists()

        bearer = tokens.add("host-client", scopes=["runs:read"], repos=["scratch"])
        assert stat.S_IMODE(layout.tokens_dir.lstat().st_mode) == 0o700
        assert _name(tokens.authenticate(bearer)) == "host-client"
        assert _name(tokens.read("host-client")) == "host-client"
    finally:
        layout.close()


def test_host_token_store_never_creates_missing_secrets_parent(tmp_path: Path) -> None:
    root = _host_root(tmp_path)
    layout = _host_layout(root)
    try:
        tokens = RunsTokens(layout)
        assert tokens.authenticate("any-bearer-" + "x" * 32) is None
        assert tokens.read("any") is None
        for call in (
            tokens.grants,
            lambda: tokens.add("first", scopes=["runs:read"], repos=["scratch"]),
            lambda: tokens.revoke("first"),
            tokens.revoke_all,
        ):
            with pytest.raises(RunError) as refusal:
                call()
            assert refusal.value.code == "store_unavailable"
        assert not (root / "etc" / "romper" / "secrets").exists()
    finally:
        layout.close()


@pytest.mark.parametrize(
    "fault",
    [
        "linked_tokens",
        "open_tokens",
        "open_secrets",
        "linked_secrets",
        "writable_etc_romper",
    ],
)
def test_host_token_store_refuses_linked_or_open_directory_chain(
    tmp_path: Path, fault: str
) -> None:
    root = _host_secrets_root(tmp_path)
    layout = _host_layout(root)
    secrets_dir = root / "etc" / "romper" / "secrets"
    tokens_dir = layout.tokens_dir
    elsewhere = tmp_path / "elsewhere"
    try:
        tokens = RunsTokens(layout)
        bearer = tokens.add("good", scopes=["runs:read"], repos=["scratch"])
        assert _name(tokens.authenticate(bearer)) == "good"

        if fault == "linked_tokens":
            shutil.move(str(tokens_dir), str(elsewhere))
            elsewhere.chmod(0o700)
            tokens_dir.symlink_to(elsewhere)
        elif fault == "open_tokens":
            tokens_dir.chmod(0o750)
        elif fault == "open_secrets":
            secrets_dir.chmod(0o750)
        elif fault == "linked_secrets":
            shutil.move(str(secrets_dir), str(elsewhere))
            elsewhere.chmod(0o700)
            secrets_dir.symlink_to(elsewhere)
        else:
            (root / "etc" / "romper").chmod(0o775)

        assert tokens.authenticate(bearer) is None
        assert tokens.read("good") is None
        for call in (
            tokens.grants,
            lambda: tokens.add("second", scopes=["runs:read"], repos=["scratch"]),
            lambda: tokens.revoke("good"),
            tokens.revoke_all,
        ):
            with pytest.raises(RunError) as refusal:
                call()
            assert refusal.value.code == "store_unavailable"
    finally:
        etc_romper = root / "etc" / "romper"
        if etc_romper.is_dir():
            etc_romper.chmod(0o755)
        if secrets_dir.is_dir() and not secrets_dir.is_symlink():
            secrets_dir.chmod(0o700)
        if tokens_dir.is_dir() and not tokens_dir.is_symlink():
            tokens_dir.chmod(0o700)
        layout.close()


@pytest.mark.parametrize("defect", ["symlink", "open_mode", "hardlink"])
def test_token_store_refuses_tampered_lock_file(
    local_root: Path, tmp_path: Path, defect: str
) -> None:
    with _local_tokens(local_root) as tokens:
        bearer = tokens.add("good", scopes=["runs:read"], repos=["scratch"])
        lock = tokens.directory / ".lock"
        outside = tmp_path / "outside.lock"
        outside.write_text("", encoding="utf-8")
        outside.chmod(0o600)
        if defect == "symlink":
            lock.unlink()
            lock.symlink_to(outside)
        elif defect == "open_mode":
            lock.chmod(0o644)
        else:
            lock.unlink()
            os.link(outside, lock)

        for call in (
            lambda: tokens.add("second", scopes=["runs:read"], repos=["scratch"]),
            lambda: tokens.revoke("good"),
            tokens.revoke_all,
        ):
            with pytest.raises(RunError) as refusal:
                call()
            assert refusal.value.code == "store_unavailable"

        assert _name(tokens.authenticate(bearer)) == "good"
        assert not (tokens.directory / "second.json").exists()


def test_token_write_refuses_directory_swapped_after_lock_open(
    local_root: Path, tmp_path: Path, monkeypatch
) -> None:
    from romper import token_files as token_module

    with _local_tokens(local_root) as tokens:
        bearer = tokens.add("good", scopes=["runs:read"], repos=["scratch"])
        tokens_dir = tokens.directory
        elsewhere = tmp_path / "swapped"
        real_flock = token_module.fcntl.flock
        swapped = False

        def swap_during_lock(fd: int, operation: int) -> None:
            nonlocal swapped
            real_flock(fd, operation)
            if not swapped:
                swapped = True
                os.rename(tokens_dir, elsewhere)
                tokens_dir.mkdir(mode=0o700)

        monkeypatch.setattr(token_module.fcntl, "flock", swap_during_lock)
        with pytest.raises(RunError) as refusal:
            tokens.add("second", scopes=["runs:read"], repos=["scratch"])
        assert refusal.value.code == "store_unavailable"
        assert not (elsewhere / "second.json").exists()
        assert not (tokens_dir / "second.json").exists()
        assert (elsewhere / "good.json").is_file()
        assert tokens.authenticate(bearer) is None


@pytest.mark.parametrize("tamper", ["replace", "widen"])
def test_token_write_refuses_lock_file_tampered_during_flock(
    local_root: Path, monkeypatch, tamper: str
) -> None:
    from romper import token_files as token_module

    with _local_tokens(local_root) as tokens:
        tokens.add("good", scopes=["runs:read"], repos=["scratch"])
        lock = tokens.directory / ".lock"
        real_flock = token_module.fcntl.flock
        tampered = False

        def tamper_during_lock(fd: int, operation: int) -> None:
            nonlocal tampered
            real_flock(fd, operation)
            if not tampered:
                tampered = True
                if tamper == "replace":
                    lock.unlink()
                    lock.write_text("", encoding="utf-8")
                    lock.chmod(0o600)
                else:
                    lock.chmod(0o644)

        monkeypatch.setattr(token_module.fcntl, "flock", tamper_during_lock)
        with pytest.raises(RunError) as refusal:
            tokens.add("second", scopes=["runs:read"], repos=["scratch"])
        assert refusal.value.code == "store_unavailable"
        assert not (tokens.directory / "second.json").exists()


def test_grants_scandir_oserror_fails_closed_without_crashing_authenticate(
    local_root: Path, monkeypatch
) -> None:
    import romper.runs.tokens as tokens_module

    with _local_tokens(local_root) as tokens:
        bearer = tokens.add("good", scopes=["runs:read"], repos=["scratch"])

        def fail_scandir(fd: int):
            raise OSError("too many open files")

        monkeypatch.setattr(tokens_module.os, "scandir", fail_scandir)
        with pytest.raises(RunError) as refusal:
            tokens.grants()
        assert refusal.value.code == "store_unavailable"
        assert tokens.authenticate(bearer) is None

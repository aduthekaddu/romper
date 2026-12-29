import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest


def store(tmp_path):
    from romper.mcp.tokens import Tokens

    return Tokens(tmp_path / "tokens")


def test_tokens_store_only_hash_and_revoke_on_next_read(tmp_path):
    from romper.mcp.tokens import Tokens

    tokens = store(tmp_path)
    bearer = tokens.add("proof-client")
    assert len(bearer) >= 43
    assert tokens.authenticate(bearer) == "proof-client"
    saved = b"".join(p.read_bytes() for p in tokens.directory.iterdir() if p.is_file())
    assert bearer.encode() not in saved
    assert hashlib.sha256(bearer.encode()).hexdigest().encode() in saved
    assert tokens.directory.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in tokens.directory.iterdir())
    assert Tokens(tokens.directory).revoke("proof-client")
    assert tokens.authenticate(bearer) is None
    assert not tokens.revoke("proof-client")


def test_token_names_cannot_replace_existing_clients_or_escape_directory(tmp_path):
    tokens = store(tmp_path)
    bearer = tokens.add("proof")
    with pytest.raises(ValueError):
        tokens.add("proof")
    for name in ("../escape", "", "-option", "a/b", "bad\nname"):
        with pytest.raises(ValueError):
            tokens.add(name)
    assert tokens.authenticate(bearer) == "proof"
    assert not (tmp_path / "escape").exists()


def test_parallel_token_additions_and_revoke_all_preserve_clients(tmp_path):
    from romper.mcp.tokens import Tokens

    tokens = store(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        bearers = list(
            pool.map(lambda n: Tokens(tokens.directory).add(f"client-{n}"), range(12))
        )
    assert {tokens.authenticate(b) for b in bearers} == {
        f"client-{n}" for n in range(12)
    }
    assert tokens.revoke_all() == 12
    assert all(tokens.authenticate(b) is None for b in bearers)


def test_token_cli_bulk_revoke_preserves_usage_sync(tmp_path, monkeypatch, capsys):
    from romper.cli import main
    from romper.commands import mcp

    tokens = store(tmp_path)
    desktop = tokens.add("desktop")
    usage = tokens.add("mac", scope="usage-sync")
    monkeypatch.setattr(mcp.services, "become_root", lambda: None)
    monkeypatch.setattr(mcp, "Tokens", lambda: tokens)

    assert main(["token", "revoke", "--all"]) == 0
    assert tokens.authenticate(desktop) is None
    assert tokens.authenticate(usage, scope="usage-sync") == "mac"
    assert "Revoked 1 clients." in capsys.readouterr().out
    assert main(["token", "revoke", "mac"]) == 0
    assert tokens.authenticate(usage, scope="usage-sync") is None


def test_symlink_token_files_are_not_followed(tmp_path):
    tokens = store(tmp_path)
    tokens.add("first")
    outside = tmp_path / "outside"
    outside.write_text(hashlib.sha256(b"forged").hexdigest())
    (tokens.directory / "symlink.sha256").symlink_to(outside)
    assert tokens.authenticate("forged") is None


def test_token_cli_refuses_redirected_output_before_creating_token(
    tmp_path, monkeypatch, capsys
):
    from romper.cli import main
    from romper.commands import mcp

    monkeypatch.setattr(mcp.services, "become_root", lambda: None)
    monkeypatch.setattr(mcp, "Tokens", lambda: store(tmp_path))
    assert main(["token", "add", "proof"]) == 1
    assert not (tmp_path / "tokens").exists()
    assert "private terminal" in capsys.readouterr().err


def test_token_hash_with_public_permissions_is_rejected(tmp_path):
    tokens = store(tmp_path)
    bearer = tokens.add("proof")
    (tokens.directory / "proof.sha256").chmod(0o644)
    assert tokens.authenticate(bearer) is None


@pytest.mark.parametrize("stage", ["write", "flush", "fsync"])
def test_failed_token_creation_leaves_name_available_for_retry(
    tmp_path, monkeypatch, stage
):
    from romper import token_files as token_module

    tokens = store(tmp_path)
    real_fdopen = token_module.os.fdopen

    class FaultingFile:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, data):
            if stage == "write":
                self.handle.write(data[:7])
                self.handle.flush()
                raise OSError("synthetic write failure")
            return self.handle.write(data)

        def flush(self):
            if stage == "flush":
                raise OSError("synthetic flush failure")
            return self.handle.flush()

        def fileno(self):
            return self.handle.fileno()

    with monkeypatch.context() as fault:
        if stage == "fsync":

            def fail_fsync(fd):
                raise OSError("synthetic sync failure")

            fault.setattr(token_module.os, "fsync", fail_fsync)
        else:
            fault.setattr(
                token_module.os,
                "fdopen",
                lambda fd, mode: FaultingFile(real_fdopen(fd, mode)),
            )
        with pytest.raises(OSError):
            tokens.add("retry-client")

    assert tokens.names() == []
    assert not (tokens.directory / "retry-client.sha256").exists()
    bearer = tokens.add("retry-client")
    assert tokens.authenticate(bearer) == "retry-client"


def test_dir_fd_create_failure_unlinks_inside_dir_fd_not_cwd(
    tmp_path, monkeypatch
) -> None:
    import os

    from romper import token_files as token_module

    target = tmp_path / "tokens"
    target.mkdir(mode=0o700)
    cwd_file = tmp_path / "cwd"
    cwd_file.mkdir(mode=0o700)
    decoy = cwd_file / "retry.json"
    decoy.write_text("keep\n", encoding="utf-8")
    monkeypatch.chdir(cwd_file)

    def fail_fsync(fd: int) -> None:
        raise OSError("synthetic sync failure")

    dir_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(token_module.os, "fsync", fail_fsync)
            with pytest.raises(OSError):
                token_module.create("retry.json", "payload\n", dir_fd=dir_fd)
        assert not (target / "retry.json").exists()
        assert decoy.read_text(encoding="utf-8") == "keep\n"
        token_module.create("retry.json", "payload\n", dir_fd=dir_fd)
        read = token_module.read_private("retry.json", 64, dir_fd=dir_fd)
        assert read is not None and read[1] == b"payload\n"
    finally:
        os.close(dir_fd)

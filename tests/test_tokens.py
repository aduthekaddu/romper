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

import subprocess
import tomllib
from pathlib import Path

import pytest
from personal_values import (
    personal_emails,
    public_ips,
    repo_files,
    scan_files,
    scan_history,
)

ROOT = Path(__file__).resolve().parent.parent

# Sample values are split with + so this file never holds them whole.
PUBLIC_V4 = "34.120.1" + ".2"
PUBLIC_V6 = "2606:4700" + ":4700::1111"
PERSONAL_EMAIL = "someone@gmail" + ".com"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"The host is {PUBLIC_V4}.", [PUBLIC_V4]),
        (f"ssh root@{PUBLIC_V4} now", [PUBLIC_V4]),
        (f"resolver {PUBLIC_V6}", [PUBLIC_V6]),
    ],
)
def test_public_ips_are_found(text, expected):
    assert public_ips(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "listen on 127.0.0.1:8780",
        "docs use 192.0.2.10, 198.51.100.7 and 2001:db8::1",
        "private 10.0.0.5, tailnet 100.72.1.2, link-local fe80::1",
        "versions 2.7032.0 and 130.0.6723.91",
        "time 10:30:00, hardware 02:42:ac:11:00:02, slice x[1::2]",
    ],
)
def test_placeholder_and_private_addresses_pass(text):
    assert public_ips(text) == []


@pytest.mark.parametrize(
    "text",
    [
        PERSONAL_EMAIL,
        "first.last+tag@company" + ".io",
        "alice@company" + ".service",
    ],
)
def test_personal_emails_are_found(text):
    assert personal_emails(text) == [text]


@pytest.mark.parametrize(
    "text",
    [
        "you@example.com",
        "git@github.com:owner/repo.git",
        "noreply@github.com",
        "123+name@users.noreply.github.com",
        "getty@<tty>.service",
        "npx @ccusage/codex daily",
        "+@pytest.fixture",
    ],
)
def test_placeholder_and_service_emails_pass(text):
    assert personal_emails(text) == []


def test_repository_files_hold_no_personal_values():
    assert ROOT / "config" / "romper.example.toml" in repo_files(ROOT)
    assert scan_files(ROOT) == []


@pytest.fixture
def scratch_repo(tmp_path):
    def git(*args):
        identity = ["-c", "user.name=dev", "-c", "user.email=dev@example.org"]
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True)

    git("init", "--quiet")
    return tmp_path, git


def found_values(findings):
    return [finding.split(": ", 1)[1] for finding in findings]


def test_history_scan_finds_a_value_that_was_later_removed(scratch_repo):
    root, git = scratch_repo
    notes = root / "notes.txt"
    notes.write_text(f"server {PUBLIC_V4}\n")
    git("add", "notes.txt")
    git("commit", "--quiet", "-m", "Add notes")
    notes.write_text("server HOST\n")
    git("commit", "--quiet", "-am", "Use a placeholder")

    assert scan_files(root) == []
    assert found_values(scan_history(root)) == [PUBLIC_V4]


def test_text_files_with_invalid_utf8_are_still_scanned(scratch_repo):
    root, _ = scratch_repo
    (root / "latin1.txt").write_bytes(b"caf\xe9 server " + PUBLIC_V4.encode() + b"\n")
    (root / "image.bin").write_bytes(b"\x89PNG\0\0 " + PUBLIC_V4.encode())

    assert found_values(scan_files(root)) == [PUBLIC_V4]


def test_history_scan_reads_added_lines_that_start_with_plus(scratch_repo):
    root, git = scratch_repo
    (root / "notes.txt").write_text(f"++{PERSONAL_EMAIL}\n")
    git("add", "notes.txt")
    git("commit", "--quiet", "-m", "Add notes")

    assert found_values(scan_history(root)) == [PERSONAL_EMAIL]


def test_toml_files_parse():
    for path in repo_files(ROOT):
        if path.suffix == ".toml":
            tomllib.loads(path.read_text(encoding="utf-8"))

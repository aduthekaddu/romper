"""Find public IP addresses and personal emails in the repository.

With no arguments, scan the files git would commit. With --history, scan every
commit message and every added line on every ref instead.
"""

import argparse
import ipaddress
import re
import subprocess
import sys
from pathlib import Path

IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
GLOBAL_UNICAST_V6 = ipaddress.IPv6Network((0x2000 << 112, 3))
EMAIL = re.compile(r"\w[\w.%+-]*@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
PLACEHOLDER_EMAIL_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "users.noreply.github.com",
)
ALLOWED_EMAILS = {"git@github.com", "noreply@github.com"}


def public_ips(text: str) -> list[str]:
    found = []
    for candidate in IPV4.findall(text) + IPV6.findall(text):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.version == 6 and address not in GLOBAL_UNICAST_V6:
            continue
        if address.is_global:
            found.append(candidate)
    return found


def personal_emails(text: str) -> list[str]:
    found = []
    for candidate in EMAIL.findall(text):
        domain = candidate.rsplit("@", 1)[1].lower()
        if candidate in ALLOWED_EMAILS:
            continue
        if not any(
            domain == allowed or domain.endswith(f".{allowed}")
            for allowed in PLACEHOLDER_EMAIL_DOMAINS
        ):
            found.append(candidate)
    return found


def personal_values(text: str) -> list[str]:
    return public_ips(text) + personal_emails(text)


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)
    return result.stdout.decode("utf-8", errors="replace")


def repo_files(root: Path) -> list[Path]:
    listing = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    files = []
    for name in listing.split("\0"):
        path = root / name
        if not name or not path.is_file():
            continue
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        files.append(path)
    return files


def scan_files(root: Path) -> list[str]:
    findings = []
    for path in repo_files(root):
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, start=1):
            where = f"{path.relative_to(root)}:{number}"
            findings += [f"{where}: {value}" for value in personal_values(line)]
    return findings


def scan_history(root: Path) -> list[str]:
    findings = set()
    messages = git(root, "log", "--all", "--format=%h%x00%B%x00").split("\0")
    for sha, message in zip(messages[0::2], messages[1::2], strict=False):
        findings.update(f"{sha.strip()} message: {v}" for v in personal_values(message))
    patches = git(
        root,
        "log",
        "--all",
        "--patch",
        "--no-color",
        "--diff-merges=first-parent",
        "--format=%x00%h",
    )
    sha = ""
    in_hunk = False
    for line in patches.splitlines():
        if line.startswith("\0"):
            sha, in_hunk = line[1:], False
        elif line.startswith("diff "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            findings.update(f"{sha} added: {v}" for v in personal_values(line[1:]))
    return sorted(findings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--history",
        action="store_true",
        help="scan every commit on every ref instead of the files",
    )
    args = parser.parse_args(argv)
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    findings = scan_history(root) if args.history else scan_files(root)
    where = "history" if args.history else "files"
    if findings:
        print(f"Personal values in the {where}; use placeholders:", file=sys.stderr)
        print("\n".join(findings), file=sys.stderr)
        return 1
    print(f"No public IP addresses or personal emails in the {where}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REMOTE = Path(__file__).resolve().parent.parent / "remote"


def dependency_readback(
    tmp_path,
    *,
    metadata_available=True,
    roots="desktop:amd64\n",
    dependency="virtual-cairo",
    required_relation=">= 1",
    provider_provides="virtual-cairo (= 1)",
    statuses=None,
    multi_arch=None,
):
    directory = tmp_path / "bin"
    directory.mkdir()
    requirement = f" ({required_relation})" if required_relation else ""
    metadata = (
        f"desktop:amd64\tii \tpre-required\t{dependency}{requirement}, direct-dep | absent-alternative\t\n"
        "direct-dep:amd64\tii \t\t\t\n"
        "pre-required:amd64\tii \t\t\t\n"
        f"provider:amd64\tii \t\tprovider-leaf:amd64\t{provider_provides}\n"
        "provider-leaf:amd64\tii \t\tsecond-virtual\t\n"
        "second-provider:amd64\tii \t\t\tsecond-virtual\n"
        "unrelated:amd64\tii \t\t\tunused-virtual\n"
        "uninstalled-provider:amd64\tun \t\t\tvirtual-cairo\n"
        "foreign-provider:i386\tii \t\t\tvirtual-cairo (= 1)\n"
    )
    for package, status in (statuses or {}).items():
        metadata = metadata.replace(f"{package}\tii \t", f"{package}\t{status}\t")
    commands = {
        "dpkg": """
import sys
arguments = tuple(sys.argv[1:])
if arguments == ('--print-architecture',):
    print('amd64')
else:
    results = {
        ('--compare-versions', '1', '>=', '1'): True,
        ('--compare-versions', '1', '>=', '2'): False,
        ('--compare-versions', '1', 'ge', '1'): True,
        ('--compare-versions', '1', 'ge', '2'): False,
    }
    if arguments not in results:
        print(f'unexpected dpkg arguments: {arguments!r}', file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(0 if results[arguments] else 1)
""",
        "dpkg-query": (
            "import sys\n"
            f"metadata = {metadata!r}\n"
            f"multi_arch = {multi_arch or {}!r}\n"
            "for row in metadata.splitlines():\n"
            "    if any('${Multi-Arch}' in argument for argument in sys.argv[1:]):\n"
            "        row += '\\t' + multi_arch.get(row.split('\\t')[0], 'no')\n"
            "    print(row)\n"
            if metadata_available
            else "raise SystemExit(1)\n"
        ),
        "apt-cache": """
import sys
closures = {
    'desktop': ['desktop:amd64', 'direct-dep:amd64', 'pre-required:amd64'],
    'provider': ['provider:amd64', 'provider-leaf:amd64'],
    'second-provider': ['second-provider:amd64'],
    'foreign-provider:i386': ['foreign-provider:i386'],
}
for name in sys.argv[1:]:
    for dependency in closures.get(name.removesuffix(':amd64'), []):
        print(dependency)
""",
    }
    for name, body in commands.items():
        path = directory / name
        path.write_text(f"#!{sys.executable}\n" + body)
        path.chmod(0o755)
    requested = tmp_path / "packages"
    requested.write_text(roots)
    homebrew_bash = Path("/opt/homebrew/bin/bash")
    shell = str(homebrew_bash) if homebrew_bash.exists() else shutil.which("bash")
    return subprocess.run(
        [shell, str(REMOTE / "host-diff.sh"), "deps", str(requested)],
        env=os.environ | {"PATH": f"{directory}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_deps_includes_only_required_installed_virtual_providers(tmp_path):
    result = dependency_readback(tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "desktop",
        "direct-dep",
        "pre-required",
        "provider",
        "provider-leaf",
        "second-provider",
    ]


@pytest.mark.parametrize(
    ("required_relation", "provider_provides", "included"),
    [
        (">= 2", "virtual-cairo (= 1)", False),
        (">= 1", "virtual-cairo", False),
        (">= 1", "virtual-cairo (= 1)", True),
        ("", "virtual-cairo", True),
    ],
)
def test_deps_matches_virtual_provider_versions(
    tmp_path, required_relation, provider_provides, included
):
    result = dependency_readback(
        tmp_path,
        required_relation=required_relation,
        provider_provides=provider_provides,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "desktop",
        "direct-dep",
        "pre-required",
    ] + (["provider", "provider-leaf", "second-provider"] if included else [])


@pytest.mark.parametrize(
    "held_package", ["desktop:amd64", "direct-dep:amd64", "provider:amd64"]
)
def test_deps_includes_held_installed_packages(tmp_path, held_package):
    result = dependency_readback(tmp_path, statuses={held_package: "hi "})

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "desktop",
        "direct-dep",
        "pre-required",
        "provider",
        "provider-leaf",
        "second-provider",
    ]


def test_deps_refuses_an_unavailable_installed_metadata_readback(tmp_path):
    result = dependency_readback(tmp_path, metadata_available=False)

    assert result.returncode != 0
    assert result.stdout == ""


def test_deps_preserves_an_explicit_foreign_architecture(tmp_path):
    result = dependency_readback(tmp_path, dependency="virtual-cairo:i386")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "desktop",
        "direct-dep",
        "foreign-provider:i386",
        "pre-required",
    ]


@pytest.mark.parametrize(
    ("allowed_provider", "expected"),
    [
        (
            "provider:amd64",
            [
                "desktop",
                "direct-dep",
                "pre-required",
                "provider",
                "provider-leaf",
                "second-provider",
            ],
        ),
        (
            "foreign-provider:i386",
            ["desktop", "direct-dep", "foreign-provider:i386", "pre-required"],
        ),
    ],
)
@pytest.mark.parametrize("ineligible_multi_arch", ["no", "same", "foreign"])
def test_deps_any_includes_only_allowed_virtual_providers(
    tmp_path, allowed_provider, expected, ineligible_multi_arch
):
    multi_arch = {
        "provider:amd64": ineligible_multi_arch,
        "foreign-provider:i386": ineligible_multi_arch,
        "uninstalled-provider:amd64": "allowed",
        "unrelated:amd64": "allowed",
        allowed_provider: "allowed",
    }
    result = dependency_readback(
        tmp_path, dependency="virtual-cairo:any", multi_arch=multi_arch
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected


def test_deps_with_no_owned_packages_stays_empty(tmp_path):
    result = dependency_readback(tmp_path, roots="")

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("status", "included"),
    [
        ("ii ", True),
        ("hi ", True),
        ("ri ", True),
        ("rc ", False),
        ("iU ", False),
        ("iiR", False),
    ],
)
def test_package_snapshot_uses_installed_state(tmp_path, status, included):
    directory = tmp_path / "bin"
    directory.mkdir()
    commands = {
        "dpkg": "print('amd64')\n",
        "dpkg-query": f"print({(status + ' proof-package:amd64 1.0')!r})\n",
        "apt-mark": "pass\n",
    }
    for name, body in commands.items():
        path = directory / name
        path.write_text(f"#!{sys.executable}\n" + body)
        path.chmod(0o755)
    homebrew_bash = Path("/opt/homebrew/bin/bash")
    shell = str(homebrew_bash) if homebrew_bash.exists() else shutil.which("bash")
    result = subprocess.run(
        [
            shell,
            "-c",
            'source "$1" --help >/dev/null; packages',
            "proof",
            str(REMOTE / "host-diff.sh"),
        ],
        env=os.environ | {"PATH": f"{directory}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == (
        ["package proof-package 1.0 manual"] if included else []
    )


BEFORE = """\
account ubuntu 1001
nft-table ip filter 1111
package curl 8.5.0 manual
package libfoo 1.0 auto
socket tcp 0.0.0.0:22 ssh.service sshd
tailscale-serve {}
unit-file ssh.service enabled
unit-running ssh.service
"""


def compare(
    tmp_path, after: str, packages: str = "xvfb\nlibxfoo\n"
) -> subprocess.CompletedProcess:
    (tmp_path / "before").write_text(BEFORE)
    (tmp_path / "after").write_text(after)
    (tmp_path / "packages").write_text(packages)
    return subprocess.run(
        ["bash", str(REMOTE / "host-diff.sh"), "compare"]
        + [str(tmp_path / n) for n in ("before", "after", "packages")],
        capture_output=True,
        text=True,
        check=False,
    )


def test_compare_accepts_changes_that_belong_to_romper(tmp_path):
    after = BEFORE + (
        "account romper 1002\n"
        "account romper-tunnel 994\n"
        "nft-table inet romper 2222\n"
        "package xvfb 2:21 manual\n"
        "package libxfoo 1.0 auto\n"
        "socket tcp 127.0.0.1:8780 romper-stream.service python3\n"
        "unit-file romper-stream.service enabled\n"
        "unit-running romper-stream.service\n"
    )
    result = compare(tmp_path, after)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("ok  ") == 8
    assert "Every change belongs to romper." in result.stdout


@pytest.mark.parametrize(
    "change",
    [
        ("package curl 8.5.0 manual", "package curl 8.6.0 manual"),
        ("nft-table ip filter 1111", "nft-table ip filter 9999"),
        ("tailscale-serve {}", 'tailscale-serve {"TCP":{}}'),
        ("unit-running ssh.service\n", ""),
        (
            "socket tcp 0.0.0.0:22 ssh.service sshd",
            "socket tcp 0.0.0.0:2222 ssh.service sshd",
        ),
    ],
)
def test_compare_flags_changes_to_what_romper_does_not_own(tmp_path, change):
    result = compare(tmp_path, BEFORE.replace(*change))
    assert result.returncode == 1
    assert "UNEXPECTED" in result.stdout


def test_compare_flags_a_manual_package_romper_did_not_ask_for(tmp_path):
    result = compare(tmp_path, BEFORE + "package cups 2.4 manual\n")
    assert result.returncode == 1
    assert "UNEXPECTED  + package cups" in result.stdout


def test_compare_flags_a_dependency_romper_did_not_pull_in(tmp_path):
    result = compare(tmp_path, BEFORE + "package libunrelated 1.0 auto\n")
    assert result.returncode == 1
    assert "UNEXPECTED  + package libunrelated" in result.stdout


def test_compare_accepts_profiles_and_keyrings_an_allow_file_lists(tmp_path):
    (tmp_path / "expected").write_text(
        "apparmor-profile chatgpt\nkeyring /usr/share/keyrings/chatgpt.gpg\n"
    )
    after = BEFORE + (
        "apparmor-profile chatgpt unconfined\n"
        "apparmor-profile romper-hermes-desktop unconfined\n"
        "keyring /usr/share/keyrings/chatgpt.gpg 1234\n"
    )
    (tmp_path / "before").write_text(BEFORE)
    (tmp_path / "after").write_text(after)
    result = subprocess.run(
        ["bash", str(REMOTE / "host-diff.sh"), "compare"]
        + [str(tmp_path / n) for n in ("before", "after", "expected")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("ok  ") == 3


@pytest.mark.parametrize(
    "line",
    [
        "apparmor-profile cursor_sandbox unconfined",
        "apt-source /etc/apt/sources.list.d/chatgpt.sources 1234",
        "apt-conf /etc/apt/apt.conf.d/50claude-desktop 1234",
        "keyring /usr/share/keyrings/anysphere.gpg 1234",
    ],
)
def test_compare_flags_apt_and_apparmor_entries_no_allow_file_lists(tmp_path, line):
    result = compare(tmp_path, BEFORE + line + "\n")
    assert result.returncode == 1
    assert f"UNEXPECTED  + {line}" in result.stdout


def test_an_allow_file_never_covers_a_change_to_an_existing_entry(tmp_path):
    before = BEFORE + "keyring /usr/share/keyrings/chatgpt.gpg 1111\n"
    after = BEFORE + "keyring /usr/share/keyrings/chatgpt.gpg 2222\n"
    (tmp_path / "before").write_text(before)
    (tmp_path / "after").write_text(after)
    (tmp_path / "expected").write_text("keyring /usr/share/keyrings/chatgpt.gpg\n")
    result = subprocess.run(
        ["bash", str(REMOTE / "host-diff.sh"), "compare"]
        + [str(tmp_path / n) for n in ("before", "after", "expected")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "UNEXPECTED  + keyring /usr/share/keyrings/chatgpt.gpg 2222" in result.stdout


def test_a_profile_file_is_allowed_only_when_new_and_listed(tmp_path):
    (tmp_path / "expected").write_text("apparmor-file /etc/apparmor.d/chatgpt\n")
    after = BEFORE + (
        "apparmor-file /etc/apparmor.d/chatgpt 1234\n"
        "apparmor-file /etc/apparmor.d/romper-codex-bwrap 5678\n"
        "apparmor-file /etc/apparmor.d/unlisted 9999\n"
    )
    (tmp_path / "before").write_text(BEFORE)
    (tmp_path / "after").write_text(after)
    result = subprocess.run(
        ["bash", str(REMOTE / "host-diff.sh"), "compare"]
        + [str(tmp_path / n) for n in ("before", "after", "expected")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout.count("ok  ") == 2
    assert "UNEXPECTED  + apparmor-file /etc/apparmor.d/unlisted" in result.stdout

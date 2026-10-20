import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "remote" / "lib.sh"

# Stand-ins for id, useradd and stat: an account exists when its marker file does.
STUBS = """
id() {
  if [[ $1 == -u ]]; then echo 1500; else [[ -e $T/exists-$1 ]]; fi
}
useradd() { touch "$T/exists-${*: -1}"; mkdir -p "$T/home"; }
# GNU stat -c '%U %a' on any system, macOS included.
stat() {
  python3 -c 'import os, pwd, sys
s = os.stat(sys.argv[1])
print(pwd.getpwuid(s.st_uid).pw_name, format(s.st_mode & 0o777, "o"))' "${@: -1}"
}
"""


def run(tmp_path: Path, script: str) -> subprocess.CompletedProcess:
    program = (
        f"set -euo pipefail\nsource {LIB}\nT={tmp_path}\n"
        f"ACCOUNTS={tmp_path}/accounts\n{STUBS}\n{script}"
    )
    return subprocess.run(
        ["bash", "-c", program], capture_output=True, text=True, check=False
    )


def test_a_new_account_is_created_and_recorded(tmp_path):
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "exists-romper").exists()
    assert (tmp_path / "accounts").read_text() == "romper 1500\n"


def test_an_account_romper_did_not_create_stops_setup(tmp_path):
    (tmp_path / "exists-romper").touch()
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 1
    assert "romper did not create it" in result.stderr
    assert not (tmp_path / "accounts").exists()


def test_romper_reuses_an_account_it_recorded(tmp_path):
    (tmp_path / "exists-romper").touch()
    (tmp_path / "accounts").write_text("romper 1500\n")
    result = run(tmp_path, 'account romper "$T/home" --create-home && echo reused')
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "reused"


def test_a_recorded_name_with_another_uid_is_not_trusted(tmp_path):
    (tmp_path / "exists-romper").touch()
    (tmp_path / "accounts").write_text("romper 1499\n")
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 1


def test_a_home_folder_that_already_exists_is_never_adopted(tmp_path):
    (tmp_path / "home").mkdir()
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 1
    assert "will not reuse a home folder" in result.stderr
    assert not (tmp_path / "exists-romper").exists()


def test_a_home_others_can_write_to_stops_setup(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o750)
    owner = home.owner()
    assert run(tmp_path, f'private_home {owner} "$T/home"').returncode == 0
    home.chmod(0o770)
    result = run(tmp_path, f'private_home {owner} "$T/home"')
    assert result.returncode == 1
    assert "only" in result.stderr

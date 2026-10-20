import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "remote" / "lib.sh"

# Stand-ins for id and useradd: an account exists when its marker file does.
STUBS = """
id() {
  if [[ $1 == -u ]]; then echo 1500; else [[ -e $T/exists-$1 ]]; fi
}
useradd() { touch "$T/exists-${*: -1}"; }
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
    result = run(tmp_path, "account romper --create-home")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "exists-romper").exists()
    assert (tmp_path / "accounts").read_text() == "romper 1500\n"


def test_an_account_romper_did_not_create_stops_setup(tmp_path):
    (tmp_path / "exists-romper").touch()
    result = run(tmp_path, "account romper --create-home")
    assert result.returncode == 1
    assert "romper did not create it" in result.stderr
    assert not (tmp_path / "accounts").exists()


def test_romper_reuses_an_account_it_recorded(tmp_path):
    (tmp_path / "exists-romper").touch()
    (tmp_path / "accounts").write_text("romper 1500\n")
    result = run(tmp_path, "account romper --create-home && echo reused")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "reused"


def test_a_recorded_name_with_another_uid_is_not_trusted(tmp_path):
    (tmp_path / "exists-romper").touch()
    (tmp_path / "accounts").write_text("romper 1499\n")
    result = run(tmp_path, "account romper --create-home")
    assert result.returncode == 1

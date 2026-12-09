from pathlib import Path

import pytest
from test_install_lib import run

REMOTE = Path(__file__).resolve().parent.parent / "remote"


@pytest.mark.parametrize("usergroups_enab", ["yes", "no"])
def test_base_creates_romper_run_in_its_own_group_only(tmp_path, usergroups_enab):
    remote = tmp_path / "remote"
    remote.mkdir()
    # run() has already sourced lib.sh with the test paths.
    (remote / "lib.sh").write_text("")
    (remote / "versions.env").write_text((REMOTE / "versions.env").read_text())
    for name in ("romper", "romper-tunnel"):
        (tmp_path / f"exists-{name}").touch()
    (tmp_path / "accounts").write_text("romper 1500\nromper-tunnel 1500\n")
    (tmp_path / f"usergroups-enab-{usergroups_enab}").touch()
    base = run(
        tmp_path,
        f"""
ROMPER_REMOTE="$T/remote" ROMPER_AGENT_ROOT=false
apt_install() {{ :; }}
passwd() {{ :; }}
private_home() {{ :; }}
/opt/romper/bin/romper() {{ :; }}
source "{REMOTE}/install.d/10-base.sh"
""",
    )
    assert base.returncode == 0, base.stderr
    passwd = run(tmp_path, "getent passwd romper-run")
    assert passwd.returncode == 0, passwd.stderr
    _, _, uid, _, _, home, shell = passwd.stdout.rstrip("\n").split(":")
    assert (home, shell) == ("/nonexistent", "/usr/sbin/nologin")
    # Ubuntu's SYS_UID_MIN to SYS_UID_MAX.
    assert 100 <= int(uid) <= 999
    assert run(tmp_path, "id -nG romper-run").stdout == "romper-run\n"
    assert not (tmp_path / "root").exists(), "useradd created a home folder"
    assert (tmp_path / "accounts").read_text().splitlines() == [
        "romper 1500",
        "romper-tunnel 1500",
        f"romper-run {uid}",
    ]


def test_preflight_refuses_a_romper_run_account_romper_did_not_create(tmp_path):
    (tmp_path / "exists-romper-run").touch()
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "an account named romper-run already exists" in result.stderr
    (tmp_path / "accounts").write_text("romper-run 1500\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "groups", ["romper-run romper", "romper", "romper-run sudo", "romper-run docker"]
)
def test_preflight_refuses_romper_run_in_any_group_but_its_own(tmp_path, groups):
    (tmp_path / "exists-romper-run").touch()
    (tmp_path / "accounts").write_text("romper-run 1500\n")
    (tmp_path / "groups-romper-run").write_text(f"{groups}\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert f"its groups are {groups}." in result.stderr
    (tmp_path / "groups-romper-run").write_text("romper-run\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 0, result.stderr

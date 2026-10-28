"""Regressions at the real backup CLI/restic and desktop-reader boundaries."""

import configparser
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("case", ["guard", "restore", "machines"])
def test_real_backup_review_regression(tmp_path, case):
    restic = shutil.which("restic")
    if restic is None or sys.platform != "linux":
        pytest.skip("the real backup regressions require Linux and restic")
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    if prefix and (
        shutil.which("sudo") is None
        or subprocess.run(
            [*prefix, "true"], capture_output=True, check=False
        ).returncode
    ):
        pytest.skip(
            "the permission regression needs noninteractive root for synthetic data"
        )
    out = tmp_path / case
    result = subprocess.run(
        [
            *prefix,
            sys.executable,
            str(ROOT / "tests/backup_regression.py"),
            "--checkout",
            str(ROOT),
            "--out",
            str(out),
            "--case",
            case,
            "--restic",
            restic,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((out / "result.json").read_text())["verdict"] == "VERIFIED"


def test_long_backups_have_no_timeout_but_sample_checks_remain_bounded():
    analyze = shutil.which("systemd-analyze")
    if analyze is None:
        pytest.skip("systemd unit semantics require systemd-analyze")
    observed = {}
    for name in ("romper-backup", "romper-restore-check"):
        unit = configparser.ConfigParser(interpolation=None, strict=False)
        unit.read(ROOT / "remote/units" / (name + ".service"))
        result = subprocess.run(
            [analyze, "timespan", unit["Service"]["TimeoutStartSec"]],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        observed[name] = result.stdout.split("Human:", 1)[1].strip()
    assert observed == {"romper-backup": "infinity", "romper-restore-check": "6h"}

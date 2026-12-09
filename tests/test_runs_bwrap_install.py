from test_runs_service_install import calls, run_installer


def test_runs_install_copies_bwrap_for_romper_run_only(tmp_path):
    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    copy = tmp_path / "libexec" / "romper-run-bwrap"
    assert copy.read_bytes() == (tmp_path / "bwrap").read_bytes()
    # Only root and romper-run may run the copy that carries the profile.
    assert oct(copy.stat().st_mode & 0o777) == "0o750"
    recorded = calls(tmp_path)
    assert "apt_install bubblewrap" in recorded
    assert f"install root:romper-run -D -m 0750 {tmp_path}/bwrap {copy}" in recorded


def test_runs_install_refuses_bwrap_without_bind_fd(tmp_path):
    result = run_installer(tmp_path, bind_fd=False)

    assert result.returncode == 1
    assert "--bind-fd" in result.stderr
    assert not (tmp_path / "libexec").exists()
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))


def test_runs_install_loads_the_owned_profile(tmp_path):
    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    profile = tmp_path / "apparmor.d" / "romper-run-bwrap"
    shipped = tmp_path / "remote" / "apparmor" / "romper-run-bwrap"
    assert profile.read_text() == shipped.read_text()
    assert oct(profile.stat().st_mode & 0o777) == "0o644"
    assert str(profile) in (tmp_path / "owned").read_text().splitlines()
    recorded = calls(tmp_path)
    # The profile is in place and recorded as romper's before it is loaded, so
    # a later uninstall unloads and removes exactly what this step put there.
    assert (
        recorded.index(f"put romper-run-bwrap {profile} 0644")
        < recorded.index(f"own {profile}")
        < recorded.index(f"apparmor_parser -r -W {profile}")
    )


def test_runs_install_refuses_an_unowned_profile(tmp_path):
    profile = tmp_path / "apparmor.d" / "romper-run-bwrap"
    profile.parent.mkdir()
    profile.write_text("profile romper-run-bwrap { }\n")

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(profile) in result.stderr
    assert profile.read_text() == "profile romper-run-bwrap { }\n"
    recorded = calls(tmp_path)
    assert not any(line.startswith("apparmor_parser ") for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)

import pytest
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


def test_runs_install_refuses_a_linked_sandbox_directory(tmp_path):
    # Writing through the link would put the copy, and the user namespace grant
    # the profile gives its path, outside romper's own tree.
    libexec = tmp_path / "libexec"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    libexec.symlink_to(elsewhere, target_is_directory=True)

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(libexec) in result.stderr
    assert list(elsewhere.iterdir()) == []
    recorded = calls(tmp_path)
    assert not any(line.startswith("apparmor_parser ") for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


@pytest.mark.parametrize("kind", ["link", "directory"])
def test_runs_install_refuses_a_foreign_path_at_the_sandbox_binary(tmp_path, kind):
    copy = tmp_path / "libexec" / "romper-run-bwrap"
    copy.parent.mkdir()
    elsewhere = tmp_path / "elsewhere.bin"
    elsewhere.write_text("someone else's program\n")
    if kind == "link":
        copy.symlink_to(elsewhere)
    else:
        copy.mkdir()

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(copy) in result.stderr
    assert elsewhere.read_text() == "someone else's program\n"
    assert copy.is_symlink() if kind == "link" else copy.is_dir()
    assert not any(line.startswith(("unit ", "systemctl ")) for line in calls(tmp_path))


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


def test_runs_install_refuses_a_linked_profile(tmp_path):
    # The record names the path, so a link at that path passes it while the
    # policy setup would load belongs to whoever owns the target.
    profile = tmp_path / "apparmor.d" / "romper-run-bwrap"
    profile.parent.mkdir()
    elsewhere = tmp_path / "elsewhere-profile"
    elsewhere.write_text("profile romper-run-bwrap { someone else's policy }\n")
    profile.symlink_to(elsewhere)
    (tmp_path / "owned").write_text(f"{profile}\n")

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(profile) in result.stderr
    assert profile.is_symlink()
    assert (
        elsewhere.read_text() == "profile romper-run-bwrap { someone else's policy }\n"
    )
    recorded = calls(tmp_path)
    assert not any(line.startswith("apparmor_parser ") for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


def test_runs_install_refuses_a_profile_someone_else_loaded(tmp_path):
    # A profile is loaded by name. With no file of romper's own at the
    # destination, a loaded profile of that name came from another file, and
    # reloading would replace that policy.
    result = run_installer(tmp_path, loaded_profile=True)

    assert result.returncode == 1
    assert "romper-run-bwrap" in result.stderr
    recorded = calls(tmp_path)
    assert not any(line.startswith(("put ", "apparmor_parser ")) for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


def test_runs_install_reloads_the_profile_it_installed_before(tmp_path):
    first = run_installer(tmp_path)
    assert first.returncode == 0, first.stderr
    profile = tmp_path / "apparmor.d" / "romper-run-bwrap"

    # The second setup finds its own file and the profile it loaded last time.
    second = run_installer(tmp_path, loaded_profile=True)

    assert second.returncode == 0, second.stderr
    assert f"apparmor_parser -r -W {profile}" in calls(tmp_path)


def test_runs_install_refuses_when_the_loaded_profiles_cannot_be_read(tmp_path):
    result = run_installer(tmp_path, profiles_readable=False)

    assert result.returncode == 1
    assert "romper-run-bwrap" in result.stderr
    recorded = calls(tmp_path)
    assert not any(line.startswith("apparmor_parser ") for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)

import os
from pathlib import Path

import pytest
from test_runs_service_install import calls, run_installer


def recorded_profile(tmp_path: Path) -> Path:
    """romper's own profile file and ownership record, as a setup left them."""
    profile = tmp_path / "apparmor.d" / "romper-run-bwrap"
    profile.parent.mkdir(exist_ok=True)
    profile.write_text("profile romper-run-bwrap /usr/bin/bwrap {\n}\n")
    (tmp_path / "owned").write_text(f"{profile}\n")
    return profile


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


def test_runs_install_replaces_the_policy_its_own_file_compiles_to(tmp_path):
    # The policy the kernel holds under romper's name is the one romper's own
    # recorded file compiles to, so setup is replacing its own policy.
    profile = recorded_profile(tmp_path)

    result = run_installer(tmp_path, loaded_profile=True)

    assert result.returncode == 0, result.stderr
    recorded = calls(tmp_path)
    assert f"apparmor_parser -Q -S {profile}" in recorded
    # The file is compiled as it stands, before put replaces its bytes.
    assert (
        recorded.index(f"apparmor_parser -Q -S {profile}")
        < recorded.index(f"put romper-run-bwrap {profile} 0644")
        < recorded.index(f"apparmor_parser -r -W {profile}")
    )


def test_runs_install_refuses_a_policy_its_own_file_does_not_compile_to(tmp_path):
    # Someone loaded a policy of their own under romper's profile name, from a
    # file outside the profile directory. The kernel keeps the name, not the
    # file, so the sha256 of the policy it holds is what tells setup that the
    # loaded policy is not the one romper's file compiles to.
    profile = recorded_profile(tmp_path)
    before = profile.read_text()

    result = run_installer(tmp_path, loaded_profile=True, loaded_hash="a" * 64)

    assert result.returncode == 1
    assert "romper-run-bwrap" in result.stderr
    assert profile.read_text() == before
    recorded = calls(tmp_path)
    assert not any(line.startswith(("put ", "apparmor_parser -r")) for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


def test_runs_install_refuses_a_policy_loaded_while_it_compiles(tmp_path):
    # The compile takes time, and someone may load a policy of their own under
    # romper's name meanwhile. Setup reads the loaded policy after the compile,
    # as late as it can before it writes anything, so it sees that policy and
    # refuses to replace it.
    profile = recorded_profile(tmp_path)
    before = profile.read_text()
    (tmp_path / "loads-meanwhile").write_text("b" * 64 + "\n")

    result = run_installer(tmp_path, loaded_profile=True)

    assert result.returncode == 1, result.stderr
    assert "romper-run-bwrap" in result.stderr
    assert profile.read_text() == before
    recorded = calls(tmp_path)
    assert not any(line.startswith(("put ", "apparmor_parser -r")) for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


def test_runs_install_refuses_a_loaded_policy_with_no_recorded_sha256(tmp_path):
    # Without that sha256 setup cannot tell whose policy is loaded, and a guess
    # either replaces someone else's policy or leaves romper's own unloaded.
    profile = recorded_profile(tmp_path)
    before = profile.read_text()

    result = run_installer(tmp_path, loaded_profile=True, loaded_hash="")

    assert result.returncode == 1
    assert str(tmp_path / "policy") in result.stderr
    assert profile.read_text() == before
    recorded = calls(tmp_path)
    assert not any(line.startswith(("put ", "apparmor_parser -r")) for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


@pytest.mark.parametrize(
    "installed", [True, False], ids=["with romper's own file", "on a first install"]
)
def test_runs_install_refuses_another_file_that_names_its_profile(tmp_path, installed):
    """AppArmor keeps one policy per profile name, whatever file carries it,
    and the kernel's list never says which file loaded one. So the files are
    where setup asks: another file in the profile directory that names
    romper-run-bwrap may be where the loaded policy came from, and romper
    replaces no policy that may be someone else's, whether or not its own file
    is already in place."""
    profiles = tmp_path / "apparmor.d"
    before = 0
    if installed:
        first = run_installer(tmp_path)
        assert first.returncode == 0, first.stderr
        before = len(calls(tmp_path))
    profiles.mkdir(exist_ok=True)
    squatter = profiles / "local-sandbox"
    squatter.write_text(
        "profile romper-run-bwrap /usr/bin/bwrap flags=(unconfined) {\n}\n"
    )

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(squatter) in result.stderr
    assert squatter.read_text().startswith("profile romper-run-bwrap")
    recorded = calls(tmp_path)[before:]
    assert not any(line.startswith("apparmor_parser ") for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a file whatever its mode says"
)
def test_runs_install_refuses_a_profile_file_it_cannot_read(tmp_path):
    # A file setup cannot read may name romper's profile too, and an unreadable
    # file is no answer to that question.
    profiles = tmp_path / "apparmor.d"
    profiles.mkdir()
    closed = profiles / "local-sandbox"
    closed.write_text("profile somebody-else { }\n")
    closed.chmod(0o000)

    result = run_installer(tmp_path)

    assert result.returncode == 1
    assert str(closed) in result.stderr
    recorded = calls(tmp_path)
    assert not any(line.startswith("apparmor_parser ") for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)


def test_runs_install_loads_its_profile_beside_another_profile_file(tmp_path):
    # The control: another file in the directory that names no profile of
    # romper's is no reason to refuse.
    profiles = tmp_path / "apparmor.d"
    profiles.mkdir()
    (profiles / "local-sandbox").write_text("profile somebody-else /usr/bin/x { }\n")

    result = run_installer(tmp_path)

    assert result.returncode == 0, result.stderr
    profile = profiles / "romper-run-bwrap"
    assert f"apparmor_parser -r -W {profile}" in calls(tmp_path)


def test_runs_install_refuses_when_the_loaded_profiles_cannot_be_read(tmp_path):
    result = run_installer(tmp_path, profiles_readable=False)

    assert result.returncode == 1
    assert "romper-run-bwrap" in result.stderr
    recorded = calls(tmp_path)
    assert not any(line.startswith("apparmor_parser ") for line in recorded)
    assert not any(line.startswith(("unit ", "systemctl ")) for line in recorded)

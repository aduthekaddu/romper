import hashlib
import io
import os
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
BINARIES = ("agent-desktop", "agent-desktop-linux-clipboard-owner")


@pytest.fixture
def desktop_install(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    opt = tmp_path / "opt"
    (opt / "bin").mkdir(parents=True)
    dest = opt / "libexec" / "agent-desktop"
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as release:
        for binary in BINARIES:
            data = b"#!/bin/sh\nprintf 'fixture release\\n'\n"
            info = tarfile.TarInfo(f"release/{binary}")
            info.size = len(data)
            info.mode = 0o755
            release.addfile(info, io.BytesIO(data))
    pin = f"1.2.0 {hashlib.sha256(archive.read_bytes()).hexdigest()}"
    version, digest = pin.split()
    (remote / "versions.env").write_text(
        f"AGENT_DESKTOP_VERSION={version}\nAGENT_DESKTOP_SHA256={digest}\n"
    )
    requests = tmp_path / "requests"
    (remote / "lib.sh").write_text(
        f'source "{ROOT / "remote/lib.sh"}"\n'
        r"""
apt_install() { :; }
fetch() {
  printf '%s\n' "$1" >>"$REQUESTS"
  [[ ${FAIL_FETCH:-0} == 0 ]] || die 'download unavailable'
  cp "$RELEASE" "$3"
}
put() {
  [[ ${FAIL_INSTALL:-} != "${2##*/}" ]] || die 'install failed'
  if [[ -f $2 && ( $3 != 0755 || -x $2 ) ]] && cmp -s "$1" "$2"; then return 1; fi
  mkdir -p "${2%/*}"
  cp "$1" "$2" || die 'copy failed'
  chmod "$3" "$2"
}
"""
    )
    script = (ROOT / "remote/install.d/20-desktop.sh").read_text()
    script = script.split("for directory in /run/romper-displays", 1)[0]
    script = script.replace("/opt/romper", str(opt))
    installer = tmp_path / "install.sh"
    installer.write_text(script + "printf 'continued\\n'\n")

    def run(**env):
        return subprocess.run(
            ["bash", str(installer)],
            env={
                **os.environ,
                "ROMPER_REMOTE": str(remote),
                "ROMPER_RUN": str(run_dir),
                "RELEASE": str(archive),
                "REQUESTS": str(requests),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    return SimpleNamespace(
        run=run,
        dest=dest,
        marker=dest / "version",
        link=opt / "bin/agent-desktop",
        requests=requests,
        pin=pin,
    )


def test_installed_desktop_needs_no_network_and_repairs_link(desktop_install):
    desktop = desktop_install
    desktop.dest.mkdir(parents=True)
    for binary in BINARIES:
        target = desktop.dest / binary
        target.write_text("#!/bin/sh\nexit 0\n")
        target.chmod(0o755)
    desktop.marker.write_text(desktop.pin + "\n")

    result = desktop.run(FAIL_FETCH="1")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "continued\n"
    assert not desktop.requests.exists()
    assert desktop.link.resolve() == desktop.dest / "agent-desktop"


def test_fresh_desktop_install_is_reused(desktop_install):
    desktop = desktop_install
    result = desktop.run()
    assert result.returncode == 0, result.stderr
    assert desktop.marker.read_text() == desktop.pin + "\n"
    assert desktop.marker.stat().st_mode & 0o777 == 0o644
    for binary in BINARIES:
        result = subprocess.run(
            [str(desktop.dest / binary)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0
        assert result.stdout == "fixture release\n"

    result = desktop.run(FAIL_FETCH="1")

    assert result.returncode == 0, result.stderr
    assert len(desktop.requests.read_text().splitlines()) == 1


@pytest.mark.parametrize(
    "missing",
    [*BINARIES, "version", "stale-version", "stale-sha", "main-mode", "helper-mode"],
)
def test_incomplete_or_old_desktop_is_installed_again(desktop_install, missing):
    desktop = desktop_install
    assert desktop.run().returncode == 0
    if missing == "stale-version":
        desktop.marker.write_text(desktop.pin.replace("1.2.0", "1.1.0") + "\n")
    elif missing == "stale-sha":
        desktop.marker.write_text("1.2.0 outdated\n")
    elif missing in {"main-mode", "helper-mode"}:
        binary = BINARIES[missing == "helper-mode"]
        (desktop.dest / binary).chmod(0o644)
    else:
        (desktop.dest / missing).unlink()

    result = desktop.run()

    assert result.returncode == 0, result.stderr
    assert len(desktop.requests.read_text().splitlines()) == 2
    assert desktop.marker.read_text() == desktop.pin + "\n"
    assert all(os.access(desktop.dest / binary, os.X_OK) for binary in BINARIES)


@pytest.mark.parametrize("failure", ["fetch", *BINARIES])
@pytest.mark.parametrize("repair", [False, True])
def test_failed_desktop_install_has_no_completed_marker(
    desktop_install, failure, repair
):
    desktop = desktop_install
    if repair:
        assert desktop.run().returncode == 0
        (desktop.dest / BINARIES[1]).unlink()
    env = {"FAIL_FETCH": "1"} if failure == "fetch" else {"FAIL_INSTALL": failure}

    result = desktop.run(**env)

    assert result.returncode != 0
    assert not desktop.marker.exists()

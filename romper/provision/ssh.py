"""Copy romper to the host over SSH and run its installer there.

Runs on the owner's Mac. The installer itself runs on the host as root.
"""

import io
import re
import shlex
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from romper import config

HOST = re.compile(r"[A-Za-z0-9_\[][A-Za-z0-9_.@:%\[\]-]*")
STAGE = re.compile(r"/tmp/romper-[a-z]+\.[A-Za-z0-9]{8}")
SKIP = {"__pycache__", ".DS_Store"}

Runner = Callable[..., subprocess.CompletedProcess]
# A connection that dies quietly, as when the Mac sleeps or changes network,
# ends setup after about three minutes instead of leaving it waiting forever.
OPTIONS = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ServerAliveInterval=30",
    "-o",
    "ServerAliveCountMax=6",
)


class RemoteError(RuntimeError):
    pass


class Remote:
    """One SSH destination, such as ubuntu@host or an alias from ~/.ssh/config."""

    def __init__(self, host: str, runner: Runner = subprocess.run):
        if not HOST.fullmatch(host):
            raise RemoteError(f"{host!r} is not an SSH destination such as user@host")
        self.host = host
        self.runner = runner

    def argv(self, command: Sequence[str], *, tty: bool = False) -> list[str]:
        mode = "-t" if tty else "-T"
        return ["ssh", mode, *OPTIONS, self.host, shlex.join(command)]

    def output(self, command: Sequence[str], *, data: bytes | None = None) -> str:
        """Run a command, fail on a non-zero exit, and return its stdout."""
        result = self.runner(self.argv(command), input=data, capture_output=True)
        if result.returncode:
            message = result.stderr.decode(errors="replace").strip()
            raise RemoteError(f"{shlex.join(command)} failed on {self.host}: {message}")
        return result.stdout.decode()

    def call(self, command: Sequence[str], *, tty: bool = False) -> int:
        """Run a command with the terminal attached and return its exit code."""
        return self.runner(self.argv(command, tty=tty)).returncode


def build_wheel(repo: Path, out_dir: Path, runner: Runner = subprocess.run) -> Path:
    result = runner(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir)],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RemoteError(f"uv build failed:\n{result.stderr.strip()}")
    wheels = sorted(out_dir.glob("romper-*.whl"))
    if len(wheels) != 1:
        raise RemoteError(f"uv build made {len(wheels)} wheels, expected one")
    return wheels[0]


def _clean(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if SKIP.intersection(Path(info.name).parts):
        return None
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def bundle(remote_dir: Path, files: dict[str, Path] | None = None) -> bytes:
    """A tar archive of the remote/ folder plus files, keyed by their name in it."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        tar.add(remote_dir, arcname="remote", filter=_clean)
        for name, path in (files or {}).items():
            tar.add(path, arcname=name, filter=_clean)
    return archive.getvalue()


def stage(remote: Remote, data: bytes, kind: str) -> str:
    """Unpack data into a new private folder under /tmp on the host."""
    path = remote.output(["mktemp", "-d", f"/tmp/romper-{kind}.XXXXXXXX"]).strip()
    if not STAGE.fullmatch(path):
        raise RemoteError(f"unexpected staging folder {path!r}")
    remote.output(["tar", "-x", "--no-same-owner", "-C", path], data=data)
    return path


def run_staged(remote: Remote, data: bytes, kind: str, script: str, *args, tty: bool):
    """Stage data on the host, run one of its scripts with sudo, then clean up."""
    path = stage(remote, data, kind)
    try:
        return remote.call(
            ["sudo", "bash", f"{path}/remote/{script}", path, *args], tty=tty
        )
    finally:
        remote.runner(remote.argv(["rm", "-rf", "--", path]), capture_output=True)


def install(remote: Remote, repo: Path, settings: Path, *, tty: bool) -> int:
    config.load(settings)
    remote.output(["true"])
    with tempfile.TemporaryDirectory(prefix="romper-wheel-") as out:
        wheel = build_wheel(repo, Path(out))
        files = {
            wheel.name: wheel,
            "romper.toml": settings,
            "catalog": repo / "catalog",
        }
        data = bundle(repo / "remote", files)
    return run_staged(remote, data, "setup", "install.sh", tty=tty)


def uninstall(remote: Remote, repo: Path, *, cloudflare: bool, tty: bool) -> int:
    remote.output(["true"])
    if not cloudflare:
        data = bundle(repo / "remote")
        return run_staged(remote, data, "remove", "uninstall.sh", tty=tty)
    # An earlier plain uninstall may have removed /opt/romper, so send the
    # wheel that deletes the Cloudflare resources along with the script.
    with tempfile.TemporaryDirectory(prefix="romper-wheel-") as out:
        wheel = build_wheel(repo, Path(out))
        data = bundle(repo / "remote", {wheel.name: wheel})
    return run_staged(remote, data, "remove", "uninstall.sh", "--cloudflare", tty=tty)

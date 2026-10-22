"""Real CLI/restic regressions using only synthetic Linux data.

Run as root with --checkout pointing to the revision under test. No installed
configuration or account data is used. The only injected seam is backup.Paths.
"""

import argparse
import hashlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BOOTSTRAP = """
import json, os, pathlib, sys
sys.path.insert(0, sys.argv.pop(1))
from romper import backup
from romper.cli import main
spec = json.loads(sys.argv.pop(1))
paths = backup.Paths(**{k: pathlib.Path(v) if k not in {'restic', 'local'} else v for k, v in spec.items()})
backup.Paths = lambda: paths
os.umask(0o077)
raise SystemExit(main())
"""


class Lab:
    def __init__(self, root: Path, checkout: Path, restic: str):
        self.root, self.checkout, self.restic = root, checkout, restic
        self.commands = []
        self.home = root / "home"
        self.home.mkdir(mode=0o700)
        reader = pwd.getpwnam("nobody")
        self.reader_uid, self.reader_gid = reader.pw_uid, reader.pw_gid
        os.chown(self.home, self.reader_uid, self.reader_gid)
        self.projects = self.home / "projects"
        self.projects.mkdir()
        self.marker = self.projects / "marker"
        self.marker.write_bytes(os.urandom(512))
        self.config = root / "settings.toml"
        self.repository = root / "repository"
        self.config.write_text(
            f'[backup]\nrepository = "{self.repository}"\nincludes = ["projects"]\n'
            "[backup.retention]\nhourly = 1\ndaily = 0\nweekly = 0\nmonthly = 0\n"
        )
        self.paths = {
            "home": str(self.home),
            "state": str(root / "state"),
            "secrets": str(root / "secrets"),
            "lock": str(root / "runtime" / "lock"),
            "restic": restic,
            "local": False,
        }
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("RESTIC_", "AWS_", "B2_", "AZURE_", "OS_"))
        }
        self.env.update(PYTHONDONTWRITEBYTECODE="1", HOME=str(root))
        self.require("configure")

    def cli(self, action: str, *args: str, paths: dict | None = None):
        spec = paths or self.paths
        argv = [
            sys.executable,
            "-c",
            BOOTSTRAP,
            str(self.checkout),
            json.dumps(spec),
            "backup",
            action,
            "--config",
            str(self.config),
            "--json",
            *args,
        ]
        result = subprocess.run(
            argv,
            env=self.env,
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.commands.append(
            {
                "action": action,
                "args": list(args),
                "exit": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        )
        return result

    def require(self, action: str, *args: str, paths: dict | None = None):
        result = self.cli(action, *args, paths=paths)
        if result.returncode:
            raise RuntimeError(
                f"synthetic CLI {action} failed with exit {result.returncode}: {result.stderr.strip()}"
            )
        return json.loads(result.stdout)

    def direct(self, repository: Path, *args: str):
        env = {
            **self.env,
            "RESTIC_REPOSITORY": str(repository),
            "RESTIC_PASSWORD_FILE": str(self.root / "secrets" / "backup-password"),
            "RESTIC_CACHE_DIR": str(self.root / "direct-cache"),
        }
        result = subprocess.run(
            [self.restic, *args],
            env=env,
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(
                f"synthetic direct restic {args[0]} failed with exit {result.returncode}"
            )
        return result.stdout

    def rows(self, repository: Path):
        return json.loads(self.direct(repository, "snapshots", "--json"))

    def seed(self, repository: Path, machine: str):
        self.direct(repository, "init")
        for date in ("2026-01-01", "2026-01-02"):
            self.direct(
                repository,
                "backup",
                "--quiet",
                "--host",
                machine,
                "--tag",
                "romper",
                "--time",
                date + " 12:00:00",
                str(self.marker),
            )


def repository_digest(repository: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(repository.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(repository)).encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def guard(lab: Lab) -> dict:
    lab.require("now")
    machine = lab.rows(lab.repository)[0]["hostname"]
    inside = lab.home / "repository"
    lab.seed(inside, machine)
    before = lab.rows(inside)
    before_digest = repository_digest(inside)
    result = lab.cli("prune", "--repo", "local:" + str(inside))
    after_digest = repository_digest(inside)
    after = lab.rows(inside)
    external = lab.root / "alternate"
    lab.seed(external, machine)
    external_before = lab.rows(external)
    allowed = lab.cli("prune", "--repo", "local:" + str(external))
    external_after = lab.rows(external)
    newest = max(external_before, key=lambda row: row["time"])["id"]
    checks = {
        "in_home_alias_rejected": result.returncode != 0,
        "in_home_repository_unchanged": before == after
        and before_digest == after_digest,
        "external_alias_allowed": allowed.returncode == 0,
        "external_policy_applied": [row["id"] for row in external_after] == [newest],
    }
    return {
        "checks": checks,
        "before_count": len(before),
        "after_count": len(after),
        "external_before": len(external_before),
        "external_after": len(external_after),
    }


def read_as_desktop_user(lab: Lab, path: Path):
    return subprocess.run(
        [
            os.path.realpath(sys.executable),
            "-c",
            "import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())",
            str(path),
        ],
        user=lab.reader_uid,
        group=lab.reader_gid,
        extra_groups=[],
        cwd="/",
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )


def restore(lab: Lab) -> dict:
    expected = hashlib.sha256(lab.marker.read_bytes()).hexdigest()
    lab.require("now")
    lab.marker.unlink()
    observations = {}
    checks = {}
    parent = lab.home / "restored"
    for scenario in ("fresh", "existing_private"):
        if scenario == "existing_private":
            parent.chmod(0o700)
        result = lab.require("restore", "latest", "projects")
        reader = read_as_desktop_user(lab, Path(result["destination"]) / "marker")
        info = parent.stat()
        observations[scenario] = {
            "reader_exit": reader.returncode,
            "reader_sha256": reader.stdout.strip() or None,
            "root_mode": format(info.st_mode & 0o777, "04o"),
            "root_uid": info.st_uid,
        }
        checks[scenario + "_readable"] = (
            reader.returncode == 0 and reader.stdout.strip() == expected
        )
        checks[scenario + "_root_protected"] = (
            info.st_uid == 0 and info.st_mode & 0o022 == 0
        )
    checks["source_not_overwritten"] = not lab.marker.exists()
    return {"checks": checks, "expected_sha256": expected, "observations": observations}


def drive(checkout: Path, out: Path, case: str, restic: str) -> int:
    if sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("this synthetic permission proof requires Linux root")
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="romper-review-regression-") as directory:
        root = Path(directory)
        root.chmod(0o711)
        lab = Lab(root, checkout.resolve(), restic)
        selected = {"guard": guard, "restore": restore}
        report = {
            name: operation(lab)
            for name, operation in selected.items()
            if case in {name, "all"}
        }
        passed = all(all(value["checks"].values()) for value in report.values())
        report.update(
            verdict="VERIFIED" if passed else "NOT VERIFIED",
            case=case,
            reader_uid=lab.reader_uid,
            synthetic_only=True,
        )
        (out / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        (out / "commands.json").write_text(json.dumps(lab.commands, indent=2) + "\n")
        for artifact in out.iterdir():
            artifact.chmod(0o644)
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", choices=["guard", "restore", "all"], default="all")
    parser.add_argument("--restic", default=shutil.which("restic"))
    args = parser.parse_args()
    if not args.restic:
        parser.error("restic must be on PATH or supplied with --restic")
    raise SystemExit(drive(args.checkout, args.out, args.case, args.restic))

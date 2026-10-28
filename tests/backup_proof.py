"""Drive the backup CLI against synthetic data, without touching the host install."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path


def drive(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=False)
    restic = shutil.which("restic")
    if restic is None:
        raise RuntimeError("restic must be on PATH")
    with tempfile.TemporaryDirectory(prefix="romper-backup-proof-") as temp:
        root = Path(temp)
        home = root / "home"
        source = home / "projects"
        source.mkdir(parents=True)
        config = root / "settings.toml"
        config.write_text(
            f'[backup]\nrepository = "{root / "repo"}"\nincludes = ["projects"]\n'
        )
        transcript = []

        def cli(action, *args):
            argv = [
                sys.executable,
                "-c",
                "from romper.cli import main; raise SystemExit(main())",
                "backup",
                action,
                "--config",
                str(config),
                "--local-root",
                str(root),
                "--json",
                *args,
            ]
            result = subprocess.run(argv, capture_output=True, text=True, check=False)
            transcript.append(
                {
                    "action": action,
                    "exit": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                }
            )
            if result.returncode:
                raise RuntimeError(
                    f"backup {action} failed with exit {result.returncode}"
                )
            return json.loads(result.stdout)

        cli("configure")
        env = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
        env.update(
            RESTIC_REPOSITORY=str(root / "repo"),
            RESTIC_PASSWORD_FILE=str(root / "secrets" / "backup-password"),
            RESTIC_CACHE_DIR=str(root / "direct-cache"),
        )

        def direct(*args):
            result = subprocess.run(
                [restic, *args], env=env, capture_output=True, text=True, check=False
            )
            if result.returncode:
                raise RuntimeError(
                    f"direct restic {args[0]} failed with exit {result.returncode}"
                )
            return result.stdout

        marker = source / "marker"
        marker.write_bytes(os.urandom(1024))
        expected_digest = hashlib.sha256(marker.read_bytes()).hexdigest()
        created = cli("now")
        shutil.rmtree(source)
        restored = cli("restore", "latest", "~/projects")
        actual_digest = hashlib.sha256(
            (Path(restored["destination"]) / "marker").read_bytes()
        ).hexdigest()
        assert actual_digest == expected_digest
        snapshots = json.loads(direct("snapshots", "--json"))
        assert snapshots[0]["id"].startswith(created["snapshot"])
        assert snapshots[0]["id"] == restored["snapshot"]
        (out / "snapshots.json").write_text(json.dumps(snapshots, indent=2) + "\n")
        cli("restore-check")
        assert cli("status")["restore_check"]["ok"] is True
        assert cli("pause")["paused"] is True
        assert cli("now") == {"paused": True, "created": False}
        assert cli("prune") == {"paused": True, "pruned": False}
        cli("configure")
        assert cli("status")["paused"] is True
        assert cli("resume")["paused"] is False

        env["RESTIC_REPOSITORY"] = str(root / "retention-repo")
        direct("init")
        source.mkdir()
        marker.write_text("retention sample")
        machine = cli("status")["machine_id"]
        for offset in range(40):
            time = datetime(2026, 1, 1, 12) + timedelta(days=offset)
            direct(
                "backup",
                "--quiet",
                "--host",
                machine,
                "--tag",
                "romper",
                "--time",
                time.strftime("%Y-%m-%d %H:%M:%S"),
                str(marker),
            )
        before = json.loads(direct("snapshots", "--json"))
        assert len(before) == 40
        expected_ids = set()
        for count, key in (
            (24, lambda t: t[:13]),
            (7, lambda t: t[:10]),
            (4, lambda t: datetime.fromisoformat(t).isocalendar()[:2]),
            (6, lambda t: t[:7]),
        ):
            buckets = {}
            for row in sorted(before, key=lambda row: row["time"]):
                buckets[key(row["time"])] = row["id"]
            expected_ids.update(list(buckets.values())[-count:])
            if len(buckets) < count:
                expected_ids.add(min(before, key=lambda row: row["time"])["id"])
        cli("prune", "--repo", env["RESTIC_REPOSITORY"])
        after = json.loads(direct("snapshots", "--json"))
        actual_ids = {row["id"] for row in after}
        (out / "retention.json").write_text(
            json.dumps(
                {
                    "seeded": len(before),
                    "policy": {"hourly": 24, "daily": 7, "weekly": 4, "monthly": 6},
                    "expected_ids": sorted(expected_ids),
                    "observed_ids": sorted(actual_ids),
                    "surviving": len(after),
                    "dates": sorted(row["time"] for row in after),
                },
                indent=2,
            )
            + "\n"
        )
        assert actual_ids == expected_ids
        (out / "cli.json").write_text(json.dumps(transcript, indent=2) + "\n")
        (out / "result.json").write_text(
            json.dumps(
                {
                    "local_verdict": "VERIFIED",
                    "full_slice_verdict": "INCONCLUSIVE",
                    "expected_sha256": expected_digest,
                    "restored_sha256": actual_digest,
                    "independent_snapshot_readback": True,
                    "retention_seeded": 40,
                    "retention_survivors": len(after),
                    "temporary_source_repository_and_key_removed_on_exit": True,
                    "deferred": [
                        "R2",
                        "installed timers",
                        "host journal",
                        "host diff",
                        "owner key saving",
                    ],
                },
                indent=2,
            )
            + "\n"
        )
    print(
        "VERIFIED local CLI: restored digest matches, independent snapshots agree, 40-snapshot retention matches calendar buckets."
    )
    print(
        "INCONCLUSIVE full slice: R2, installed timers, journal, host diff and owner key saving remain deferred."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    drive(parser.parse_args().out)

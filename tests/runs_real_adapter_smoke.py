"""Run one opt-in smoke turn against the installed worker on a test host."""

import argparse
import json
import os
import subprocess


def run_cli(*args: str, timeout: float = 60) -> tuple[int, dict]:
    result = subprocess.run(
        ["romper", "run", *args, "--json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    return result.returncode, json.loads(result.stdout)


def verdict(status: str, worker: str, **detail: object) -> int:
    print(json.dumps({"status": status, "worker": worker, **detail}))
    return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[status]


def main() -> int:
    worker = os.environ.get("ROMPER_RUNS_REAL_ADAPTER")
    if not worker or worker in ("fixture", "fixture-sigint"):
        return verdict(
            "BLOCKED",
            worker or "",
            reason="choose a real adapter in ROMPER_RUNS_REAL_ADAPTER",
        )

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="configured scratch repository")
    parser.add_argument("--agent", default=worker, help="configured agent name")
    args = parser.parse_args()

    try:
        code, discovery = run_cli("agents")
        if code != 0:
            return verdict(
                "BLOCKED", worker, reason=discovery.get("error", "discovery_failed")
            )
        row = next(
            (row for row in discovery["agents"] if row["agent"] == args.agent), None
        )
        if row is None or row["worker"] != worker:
            return verdict("BLOCKED", worker, reason="adapter_not_configured")
        if row["status"] != "ready":
            return verdict("BLOCKED", worker, reasons=row["reasons"])
        code, run = run_cli(
            "create",
            "--agent",
            args.agent,
            "--repo",
            args.repo,
            "--wait",
            "--prompt",
            "Reply with the single word READY. Leave the repository untouched.",
            timeout=180,
        )
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        return verdict("FAIL", worker, reason=type(error).__name__)

    if (
        code != 0
        or run.get("worker") != worker
        or run.get("state") != "completed"
        or run.get("snapshot_status") != "verified"
    ):
        return verdict("FAIL", worker, reason=run.get("error", "unverified_turn"))
    return verdict("PASS", worker, run_id=run["run_id"])


if __name__ == "__main__":
    raise SystemExit(main())

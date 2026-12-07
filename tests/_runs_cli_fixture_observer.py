"""Test-only child bootstrap for observing romper CLI codex fixture launches."""

import argparse
import inspect
import json
import os
import runpy
import sys
from pathlib import Path


def _install_fixture_observer() -> list[dict[str, object]]:
    from romper.runs import codex as codex_mod

    original_run_codex_fixture = codex_mod.run_codex_fixture
    signature = inspect.signature(original_run_codex_fixture)
    launches: list[dict[str, object]] = []

    def wrapped_run_codex_fixture(*args: object, **kwargs: object) -> object:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        worktree = bound.arguments.get("worktree")
        prompt_digest = bound.arguments.get("prompt_digest")
        launches.append(
            {
                "worktree": str(worktree) if worktree is not None else None,
                "prompt_digest": (
                    prompt_digest if isinstance(prompt_digest, dict) else None
                ),
            }
        )
        return original_run_codex_fixture(*args, **kwargs)

    codex_mod.run_codex_fixture = wrapped_run_codex_fixture
    manager_mod = sys.modules.get("romper.runs.manager")
    if manager_mod is not None and hasattr(manager_mod, "run_codex_fixture"):
        manager_mod.run_codex_fixture = wrapped_run_codex_fixture
    return launches


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw_argv:
        raise SystemExit("fixture observer requires '--' before romper CLI arguments")
    split_index = raw_argv.index("--")
    driver_argv = raw_argv[:split_index]
    cli_argv = raw_argv[split_index + 1 :]

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--observer", type=Path, required=True)
    parser.add_argument("--romper-bin", type=Path, required=True)
    parsed = parser.parse_args(driver_argv)

    if not parsed.romper_bin.is_file() or not os.access(parsed.romper_bin, os.X_OK):
        raise SystemExit(
            f"installed romper console script not found: {parsed.romper_bin}"
        )

    launches = _install_fixture_observer()
    try:
        sys.argv = [str(parsed.romper_bin), *cli_argv]
        runpy.run_path(str(parsed.romper_bin), run_name="__main__")
        return 0
    finally:
        parsed.observer.write_text(
            json.dumps({"calls": len(launches), "launches": launches}, sort_keys=True),
            encoding="utf-8",
        )


if __name__ == "__main__":
    raise SystemExit(main())

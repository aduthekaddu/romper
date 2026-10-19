import argparse
import importlib
import pkgutil
import sys
from collections.abc import Sequence
from types import ModuleType

from romper import __version__, commands


def build_parser(package: ModuleType = commands) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="romper",
        description="Set up and run a romper desktop.",
    )
    parser.add_argument("--version", action="version", version=f"romper {__version__}")
    subparsers = parser.add_subparsers(title="commands", metavar="COMMAND")
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        register = getattr(module, "register", None)
        if not callable(register):
            raise TypeError(f"{module.__name__} must define register(subparsers)")
        register(subparsers)
    return parser


def main(argv: Sequence[str] | None = None, package: ModuleType = commands) -> int:
    parser = build_parser(package)
    args = parser.parse_args(argv)
    run = getattr(args, "run", None)
    if run is None:
        parser.print_help(sys.stderr)
        return 2
    return run(args)

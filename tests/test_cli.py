import importlib
import textwrap
import tomllib
import uuid
from pathlib import Path
from types import ModuleType

import pytest

from romper.cli import main

ROOT = Path(__file__).resolve().parent.parent

GREET = """
def register(subparsers):
    parser = subparsers.add_parser("greet", help="Print a greeting.")
    parser.add_argument("name")
    parser.set_defaults(run=lambda args: print(f"hello {args.name}") or 3)
"""


@pytest.fixture
def make_commands(tmp_path, monkeypatch):
    def make(modules: dict[str, str]) -> ModuleType:
        name = f"fake_commands_{uuid.uuid4().hex}"
        package_dir = tmp_path / name
        package_dir.mkdir()
        (package_dir / "__init__.py").write_text("")
        for module_name, source in modules.items():
            (package_dir / f"{module_name}.py").write_text(textwrap.dedent(source))
        monkeypatch.syspath_prepend(str(tmp_path))
        return importlib.import_module(name)

    return make


def test_version_comes_from_pyproject(capsys):
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == f"romper {pyproject['project']['version']}\n"


def test_help_prints_usage(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.startswith("usage: romper")


def test_no_command_prints_help_and_fails(capsys):
    assert main([]) == 2
    assert capsys.readouterr().err.startswith("usage: romper")


def test_command_modules_are_found_and_run(make_commands, capsys):
    package = make_commands({"greet": GREET})
    assert main(["greet", "world"], package=package) == 3
    assert capsys.readouterr().out == "hello world\n"


def test_commands_are_listed_in_name_order(make_commands, capsys):
    package = make_commands(
        {
            "zeta": GREET.replace('"greet"', '"zeta"'),
            "alpha": GREET.replace('"greet"', '"alpha"'),
        }
    )
    with pytest.raises(SystemExit):
        main(["--help"], package=package)
    help_text = capsys.readouterr().out
    assert help_text.index("alpha") < help_text.index("zeta")


def test_module_without_register_is_rejected(make_commands):
    package = make_commands({"broken": "VALUE = 1\n"})
    with pytest.raises(TypeError, match=r"\.broken must define register"):
        main(["--help"], package=package)


def test_run_create_help_says_where_its_commands_run(capsys):
    """A command that operates romper carries `[host]` or `[mac]` in help text
    (3E-NN-1)."""
    with pytest.raises(SystemExit):
        main(["run", "create", "--help"])
    shown = " ".join(capsys.readouterr().out.split())
    about = shown.partition("[--json] ")[2].partition(" options:")[0]
    assert "[host] romper run agents" in about, about
    assert "romper run" not in about.replace("[host] romper run", ""), about

"""The pages about coding runs say what the code does.

Each fact is read from the code, never typed here a second time: the commands
from the parser, the tools and their arguments from the tool table, the routes
from the route table, the scopes from the token store, and what an uninstall
leaves from the uninstall script itself, run on a tree of its own.
"""

import argparse
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from romper import cli
from romper.runs import mcp_tools
from romper.runs.tokens import SCOPES

ROOT = Path(__file__).resolve().parent.parent
HOST = ROOT / "docs" / "host.md"
RUNS = ROOT / "docs" / "runs.md"
COMMAND = re.compile(r"`(?:\[host\] )?(?:sudo )?romper (run [a-z -]+?)(?: [A-Z-].*?)?`")
CODE = re.compile(r"`([^`]+)`")


def section(text: str, heading: str) -> str:
    """One section of a page, up to the next heading as high. A shell comment
    looks like a heading, so the code blocks go first."""
    text = re.sub(r"^```.*?^```$", "", text, flags=re.DOTALL | re.MULTILINE)
    level = heading.split(" ", 1)[0]
    assert text.count(f"\n{heading}\n") == 1, heading
    body = text.split(f"\n{heading}\n", 1)[1]
    return re.split(rf"^#{{1,{len(level)}}} ", body, maxsplit=1, flags=re.MULTILINE)[0]


def rows(text: str) -> list[list[str]]:
    """The cells of the first table in `text`, without its two header lines."""
    lines = [line for line in text.splitlines() if line.startswith("|")]
    return [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in lines[2:]
    ]


def test_the_runs_page_names_every_action_on_every_door():
    """The driver's steps are held to the tools, the routes and the commands
    the code serves, so a new action fails here until the page names it."""
    import runs_smoke

    wanted = {
        (paired.commands[0], paired.tools[0], paired.routes)
        for paired in runs_smoke.STEPS
        if paired.tools
    }

    table = rows(section(RUNS.read_text(), "## Follow it, steer it, stop it"))

    named = set()
    for _, command, tool, route in table:
        [leaf] = COMMAND.findall(command)
        named.add((leaf, tool.strip("`"), tuple(CODE.findall(route))))
    assert named == wanted
    assert len(table) == len(mcp_tools.TOOLS)


def test_the_host_page_lists_every_run_tool_with_its_arguments():
    listed = {
        tool.strip("`"): set(CODE.findall(arguments))
        for tool, arguments, _ in rows(
            section(HOST.read_text(), "### Tools a run client gets")
        )
    }

    assert listed == {
        name: set(tool.arguments.model_fields) for name, tool in mcp_tools.TOOLS.items()
    }


def test_the_host_page_lists_every_run_scope():
    listed = [
        scope.strip("`")
        for scope, _ in rows(section(HOST.read_text(), "### Give a client a run token"))
    ]

    assert sorted(listed) == sorted(SCOPES)


def _left(path: Path) -> bool:
    """Whether anything of this path is still there."""
    return path.is_file() or any(path.glob("*"))


def test_host_document_names_both_uninstall_paths(tmp_path):
    """The table says what each uninstall leaves, and the two real ones are
    run to check each cell. They differ in what a person most needs to know:
    which of them takes the stored sign-ins."""
    from test_install_lib import run as run_lib
    from test_runs_service_install import run_uninstall

    table = rows(section(HOST.read_text(), "## What an uninstall leaves"))
    claims = {
        CODE.findall(what)[0]: (plain, cloudflare) for what, plain, cloudflare in table
    }
    places = [name for name in claims if name.startswith("/etc/romper/")]
    assert {
        "/etc/romper/romper.toml",
        "/etc/romper/secrets/runs",
        "/etc/romper/secrets/runs-tokens",
        "/etc/romper/secrets/runs-webhook.key",
        "/var/lib/romper/runs",
        "/var/log/romper/runs-audit.jsonl",
    } <= claims.keys()

    left: dict[str, list[str]] = {name: [] for name in places}
    for number, uninstall in enumerate(
        (
            run_uninstall,
            lambda home: run_lib(home, 'own "$ETC" && cleanup_etc'),
        )
    ):
        home = tmp_path / str(number)
        etc = home / "etc"
        for name in places:
            place = etc / Path(name).relative_to("/etc/romper")
            held = place if place.suffix else place / "claude.json"
            held.parent.mkdir(parents=True, exist_ok=True)
            held.write_text("romper\n")
        done = uninstall(home)
        assert done.returncode == 0, done.stderr
        for name in places:
            place = etc / Path(name).relative_to("/etc/romper")
            left[name].append("kept" if _left(place) else "removed")

    assert {name: tuple(kept) for name, kept in left.items()} == {
        name: claims[name] for name in places
    }
    # The runs and their log stay either way, as `run_uninstall`'s own tests
    # hold the script to.
    assert claims["/var/lib/romper/runs"] == ("kept", "kept")
    assert claims["/var/log/romper/runs-audit.jsonl"] == ("kept", "kept")


def _help_texts(
    parser: argparse.ArgumentParser, path: str = "romper"
) -> Iterator[tuple[str, str]]:
    yield path, parser.format_help()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from _help_texts(child, f"{path} {name}")


def test_help_calls_a_run_a_run():
    """The first runs were driven by romper's own fixture alone. Any agent's
    worker drives one now, so help that says "fixture run" is wrong."""
    said = [
        path
        for path, text in _help_texts(cli.build_parser())
        if re.search(r"fixture\s+(?:coding\s+)?runs?\b", text)
    ]

    assert said == []


@pytest.mark.parametrize(
    ("page", "link"),
    [("ARCHITECTURE.md", "](docs/runs.md)"), ("docs/README.md", "](runs.md)")],
)
def test_the_runs_page_is_reachable(page, link):
    assert link in (ROOT / page).read_text()

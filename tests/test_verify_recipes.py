import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FEATURES = ROOT / ".agents" / "skills" / "verify-romper" / "features"


def shell_blocks(path: Path) -> list[str]:
    return re.findall(
        r"^[ \t]*```(?:sh|bash)\n(.*?)^[ \t]*```",
        path.read_text(),
        re.DOTALL | re.MULTILINE,
    )


def test_stream_recipe_saves_and_restores_the_initial_screen_size():
    block = shell_blocks(FEATURES / "stream.md")[0]
    capture = re.search(r"screen_size=.*xrandr --current", block)
    smoke = block.find("tests/stream_smoke.py")
    trap = block.find("trap restore_screen EXIT")

    assert capture and smoke >= 0 and trap >= 0
    assert capture.start() < trap < smoke
    assert "xrandr --fb $screen_size" in block


def test_backup_recipe_restores_the_snapshot_created_by_this_run():
    block = shell_blocks(FEATURES / "backup.md")[0]
    created_id = block.find("created_id=$(printf")
    restore = block.find("restore_result=$(sudo")

    assert created_id >= 0 and restore >= 0
    assert created_id < restore
    assert re.search(r'backup restore ["\']?\$created_id', block[restore:])

"""Build romper's copy of the Selkies web client.

Selkies serves this copy through --web-root, so the files the Selkies package
installed stay as they are. The copy differs from them in two ways:

- A lone Mac Command key press goes out as Control, not Alt. Selkies already
  sends Command chords (Command+C) as Control chords, but a Command tap on its
  own goes out as Alt, which opens the menu of the focused application.
- The page never asks for a screen larger than the maximum. The client caps
  width and height at 4080 pixels each, which changes the shape of a large
  Retina window. romper-screen.js lowers devicePixelRatio just enough that the
  window, in device pixels, fits the maximum with its shape intact.

Each edit must match the client exactly once, or the build stops, so a new
Selkies version is never patched blindly.

Usage: python3 web.py SOURCE DEST MAX_WIDTH MAX_HEIGHT
"""

import shutil
import sys
from pathlib import Path

MAC_OLD = b"case A.XK_Super_L:e.macCmdAsCtrl&&(i=A.XK_Alt_L);break;"
MAC_NEW = b"case A.XK_Super_L:e.macCmdAsCtrl&&(i=A.XK_Control_L);break;"
HEAD = b"<head>"
SCREEN_TAG = b'<head><script src="./romper-screen.js"></script>'
SCREEN_JS = """\
// romper: never ask the desktop for more than {width}x{height} device pixels.
(() => {{
  const maxWidth = {width};
  const maxHeight = {height};
  const own = Object.getOwnPropertyDescriptor(window, "devicePixelRatio");
  const inherited = Object.getOwnPropertyDescriptor(
    Object.getPrototypeOf(window), "devicePixelRatio");
  const real = (own && own.get) || (inherited && inherited.get);
  if (!real) return;
  Object.defineProperty(window, "devicePixelRatio", {{
    configurable: true,
    get() {{
      const ratio = real.call(window);
      const body = document.body;
      const width = (body && body.offsetWidth) || window.innerWidth;
      const height = (body && body.offsetHeight) || window.innerHeight;
      if (!width || !height) return ratio;
      return Math.min(ratio, maxWidth / width, maxHeight / height);
    }},
  }});
}})();
"""


class BuildError(SystemExit):
    pass


def replace_once(data: bytes, old: bytes, new: bytes, name: str) -> bytes:
    if data.count(old) != 1:
        raise BuildError(f"{name} changed; update romper's edit of it first")
    return data.replace(old, new, 1)


def build(source: Path, dest: Path, max_width: int, max_height: int) -> None:
    """Copy the client from source into dest, a new folder, and edit the copy."""
    shutil.copytree(
        source, dest, ignore=shutil.ignore_patterns("__pycache__", "__init__.py")
    )
    cores = sorted((dest / "assets").glob("selkies-core-*.js"))
    if len(cores) != 1:
        raise BuildError(f"expected one Selkies core script, found {len(cores)}")
    core = cores[0]
    core.write_bytes(replace_once(core.read_bytes(), MAC_OLD, MAC_NEW, core.name))
    index = dest / "index.html"
    index.write_bytes(replace_once(index.read_bytes(), HEAD, SCREEN_TAG, index.name))
    screen = SCREEN_JS.format(width=max_width, height=max_height)
    (dest / "romper-screen.js").write_text(screen)


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    build(Path(argv[1]), Path(argv[2]), int(argv[3]), int(argv[4]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

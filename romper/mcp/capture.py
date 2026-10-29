"""Capture X11 only after the server changes to the desktop account."""

import sys

import mss
import mss.tools


def main() -> None:
    with mss.mss() as screen:
        frame = screen.grab(screen.monitors[0])
        sys.stdout.buffer.write(mss.tools.to_png(frame.rgb, frame.size))


if __name__ == "__main__":
    main()

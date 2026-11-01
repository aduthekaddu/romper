"""Capture a small PNG of the desktop. Runs as a child because Xlib exits on X errors."""

import argparse
import math
import sys

import mss
import mss.tools


def downscale(
    bgra: bytes, width: int, height: int, max_width: int
) -> tuple[bytes, int, int]:
    step = max(1, math.ceil(width / max_width))
    pixels = memoryview(bgra).cast("I")
    kept = bytearray()
    for y in range(0, height, step):
        kept += pixels[y * width : (y + 1) * width : step].tobytes()
    out_width = len(range(0, width, step))
    out_height = len(range(0, height, step))
    rgb = bytearray(out_width * out_height * 3)
    rgb[0::3] = kept[2::4]
    rgb[1::3] = kept[1::4]
    rgb[2::3] = kept[0::4]
    return bytes(rgb), out_width, out_height


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m romper.web.thumbnail")
    parser.add_argument("--max-width", type=int, default=640)
    args = parser.parse_args()
    with mss.mss() as screen:
        frame = screen.grab(screen.monitors[0])
        rgb, width, height = downscale(
            frame.raw, frame.width, frame.height, args.max_width
        )
    sys.stdout.buffer.write(mss.tools.to_png(rgb, (width, height)))


if __name__ == "__main__":
    main()

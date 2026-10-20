"""Start Selkies with every screen size clamped to romper's maximum.

Xvfb cannot grow past the size it started at, so a browser window larger than
that must never ask Selkies for a bigger screen. Selkies itself caps sizes at
7680x4320. This launcher fits each requested size inside ROMPER_MAX_WIDTH x
ROMPER_MAX_HEIGHT, keeping its aspect ratio, then runs Selkies' entry point.

It runs under Selkies' own Python (/opt/selkies/bin/python3). If the Selkies
functions it wraps change, it stops with an error instead of starting
unclamped.
"""

import os
import sys


def fit(width: int, height: int, max_width: int, max_height: int) -> tuple[int, int]:
    """Scale width x height down to fit the maximum, rounded down to even."""
    if width <= max_width and height <= max_height:
        return width, height
    if width * max_height >= height * max_width:
        width, height = max_width, height * max_width // width
    else:
        width, height = width * max_height // height, max_height
    return max(2, width - width % 2), max(2, height - height % 2)


def clamp(max_width: int, max_height: int) -> None:
    from selkies import display_utils, webrtc_mode, websockets_mode

    original = display_utils.parse_resize_dims
    for module in (display_utils, webrtc_mode, websockets_mode):
        if getattr(module, "parse_resize_dims", None) is not original:
            raise SystemExit(f"{module.__name__} no longer uses parse_resize_dims")

    def parse_resize_dims(res_str):
        dims = original(res_str)
        return None if dims is None else fit(*dims, max_width, max_height)

    for module in (display_utils, webrtc_mode, websockets_mode):
        module.parse_resize_dims = parse_resize_dims

    server = websockets_mode.DataStreamingServer
    parse_settings = getattr(server, "_parse_settings_payload", None)
    if parse_settings is None:
        raise SystemExit("Selkies no longer parses settings in _parse_settings_payload")

    def parse_settings_payload(self, payload_str):
        parsed = parse_settings(self, payload_str)
        width = parsed.get("initialClientWidth")
        height = parsed.get("initialClientHeight")
        if isinstance(width, int) and isinstance(height, int) and width > 0 < height:
            width, height = fit(width, height, max_width, max_height)
            parsed["initialClientWidth"], parsed["initialClientHeight"] = width, height
        return parsed

    server._parse_settings_payload = parse_settings_payload


def main() -> None:
    max_width = int(os.environ["ROMPER_MAX_WIDTH"])
    max_height = int(os.environ["ROMPER_MAX_HEIGHT"])
    sys.argv[0] = "selkies"
    clamp(max_width, max_height)
    from selkies.__main__ import main as selkies_main

    sys.exit(selkies_main())


if __name__ == "__main__":
    main()

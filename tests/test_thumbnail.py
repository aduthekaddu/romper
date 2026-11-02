from romper.web.thumbnail import downscale


def _frame(width: int, height: int) -> bytes:
    return b"".join(
        bytes((x, y, x + 10 * y, 255)) for y in range(height) for x in range(width)
    )


def _rgb(x: int, y: int) -> bytes:
    return bytes((x + 10 * y, y, x))


def test_downscale_keeps_every_nth_pixel_of_every_nth_row():
    rgb, width, height = downscale(_frame(7, 5), 7, 5, 3)
    assert (width, height) == (3, 2)
    expected = [_rgb(x, y) for y in (0, 3) for x in (0, 3, 6)]
    assert rgb == b"".join(expected)


def test_downscale_keeps_a_narrow_frame_at_its_size():
    rgb, width, height = downscale(_frame(4, 2), 4, 2, 640)
    assert (width, height) == (4, 2)
    assert rgb == b"".join(_rgb(x, y) for y in range(2) for x in range(4))

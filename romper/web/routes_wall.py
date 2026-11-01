import secrets
from datetime import timedelta
from importlib.resources import files

import anyio
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from romper.wall import EXPECTED, MACHINES, Wall, snapshot, stamp

MAX_AGE = timedelta(seconds=2)


def render(name: str, *, images: bool = False) -> HTMLResponse:
    nonce = secrets.token_urlsafe(18)
    html = files("romper.web").joinpath(name).read_text(encoding="utf-8")
    image_source = "img-src blob:; " if images else ""
    return HTMLResponse(
        html.replace("{{NONCE}}", nonce),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                f"default-src 'none'; connect-src 'self'; {image_source}"
                f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            ),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


class Thumbnails:
    def __init__(self, wall: Wall):
        self.wall = wall
        self.lock = anyio.Lock()
        self.last: tuple[bytes, object] | None = None

    async def get(self) -> tuple[bytes, object]:
        async with self.lock:
            now = self.wall.clock()
            if self.last is None or now - self.last[1] >= MAX_AGE:
                png = await anyio.to_thread.run_sync(self.wall.capture)
                if not png.startswith(b"\x89PNG"):
                    raise ValueError("capture returned no PNG")
                self.last = (png, now)
            return self.last


def routes(wall: Wall) -> list[Route]:
    thumbnails = Thumbnails(wall)

    async def page(request):
        return render("wall.html", images=True)

    async def state(request):
        result = await anyio.to_thread.run_sync(snapshot, wall)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def thumbnail(request):
        if request.path_params["machine"] not in MACHINES:
            return JSONResponse({"error": "unknown machine"}, status_code=404)
        try:
            png, captured = await thumbnails.get()
        except EXPECTED:
            return JSONResponse({"error": "desktop unavailable"}, status_code=503)
        return Response(
            png,
            media_type="image/png",
            headers={
                "Cache-Control": "no-store",
                "X-Romper-Captured-At": stamp(captured),
                "X-Content-Type-Options": "nosniff",
            },
        )

    return [
        Route("/romper/", page),
        Route("/romper/api/wall", state),
        Route("/romper/api/wall/machines/{machine}/thumbnail", thumbnail),
    ]

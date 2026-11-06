import html
import secrets
from dataclasses import asdict

import anyio
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from romper.record import Recorder

HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def routes(recorder: Recorder):
    async def listing(request):
        records = await anyio.to_thread.run_sync(recorder.list)
        if request.url.path == "/romper/api/recordings":
            return JSONResponse([asdict(record) for record in records], headers=HEADERS)
        entries = []
        for record in records:
            label = f"{record.display} · {record.state}"
            video = (
                f'<video controls preload="metadata" src="/romper/recordings/{record.id}.mp4"></video>'
                if record.state == "complete"
                else ""
            )
            entries.append(
                f"<article><h2>{html.escape(label)}</h2>{video}<p><code>{record.id}</code></p></article>"
            )
        body = "".join(entries) or "<p>No recordings.</p>"
        nonce = secrets.token_urlsafe(18)
        document = (
            '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Recordings</title><style nonce="{nonce}">body{margin:0;background:#151515;color:#eee;font:16px system-ui}main{max-width:960px;margin:auto;padding:32px}a{color:#a7caff}h1{font-size:28px}h2{font-size:18px;font-weight:500}article{border-top:1px solid #444;padding:20px 0}video{display:block;width:100%;max-height:70vh;background:#000}code{color:#aaa;font-size:12px}</style><main><a href="/romper/">romper</a><h1>Recordings</h1>'
            + body
            + "</main></html>"
        )
        document = document.replace("{nonce}", nonce)
        return HTMLResponse(
            document,
            headers={
                **HEADERS,
                "Content-Security-Policy": f"default-src 'none'; style-src 'nonce-{nonce}'; media-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def video(request):
        try:
            path = await anyio.to_thread.run_sync(
                recorder.video, request.path_params["recording_id"]
            )
        except (OSError, ValueError, TypeError):
            return Response(status_code=404, headers=HEADERS)
        return FileResponse(path, media_type="video/mp4", headers=HEADERS)

    return [
        Route("/romper/recordings", listing),
        Route("/romper/api/recordings", listing),
        Route("/romper/recordings/{recording_id}.mp4", video),
    ]

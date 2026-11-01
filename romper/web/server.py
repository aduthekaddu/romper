import os
import secrets
import sqlite3
from importlib.resources import files
from pathlib import Path

import anyio
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from romper.provision import host
from romper.sync import MAX_BYTES, SyncError, decode_batch
from romper.usage.store import DATABASE, Ledger

REPORT_FIELDS = {"period", "start", "end", "machine", "agent", "model"}


def create_app(database: Path = DATABASE) -> Starlette:
    allowed_hosts = ["localhost", "127.0.0.1"]
    if hostname := os.environ.get("ROMPER_HOSTNAME"):
        allowed_hosts.append(hostname)

    async def page(request):
        nonce = secrets.token_urlsafe(18)
        html = files("romper.web").joinpath("usage.html").read_text(encoding="utf-8")
        return HTMLResponse(
            html.replace("{{NONCE}}", nonce),
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'none'; connect-src 'self'; "
                    f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                ),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def report(request):
        if (
            request.query_params.keys() - REPORT_FIELDS
            or len(request.query_params.multi_items()) != len(request.query_params)
            or any(len(v) > 200 for v in request.query_params.values())
        ):
            return JSONResponse({"error": "invalid usage filters"}, status_code=400)
        try:
            result = await anyio.to_thread.run_sync(
                lambda: Ledger(database, read_only=True).report(
                    **dict(request.query_params)
                )
            )
        except ValueError:
            return JSONResponse({"error": "invalid usage filters"}, status_code=400)
        except (OSError, sqlite3.Error):
            return JSONResponse({"error": "usage ledger unavailable"}, status_code=503)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def index(request):
        return RedirectResponse("/romper/usage", status_code=307)

    return Starlette(
        middleware=[
            Middleware(
                TrustedHostMiddleware,
                allowed_hosts=allowed_hosts,
                www_redirect=False,
            )
        ],
        routes=[
            Route("/romper", index),
            Route("/romper/", index),
            Route("/romper/usage", page),
            Route("/romper/api/usage", report),
        ],
    )


def private_sync_endpoint(
    ledger: Ledger | None,
    *,
    allowed_hosts: list[str],
    allowed_origins: list[str],
):
    async def endpoint(request):
        headers = request.headers
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0] not in allowed_hosts:
            return Response(status_code=421)
        origins = headers.getlist("origin")
        if len(origins) > 1 or (origins and origins[0] not in allowed_origins):
            return Response(status_code=403)
        if (
            headers.get("content-type", "").split(";", 1)[0].strip()
            != "application/json"
        ):
            return Response(status_code=415)
        lengths = headers.getlist("content-length")
        if lengths:
            if len(lengths) != 1 or not lengths[0].isdigit():
                return Response(status_code=400)
            if int(lengths[0]) > MAX_BYTES:
                return Response(status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BYTES:
                return Response(status_code=413)
            body.extend(chunk)
        try:
            batch = decode_batch(bytes(body))
        except (SyncError, TypeError, OverflowError):
            return JSONResponse({"error": "invalid usage report"}, status_code=400)
        if ledger is None and not (
            host.owned(DATABASE.parent) and host.owned(DATABASE)
        ):
            return JSONResponse({"error": "usage ledger unavailable"}, status_code=503)
        try:
            machine = "sync-" + request.scope["state"]["token_name"]

            def ingest():
                target = ledger if ledger is not None else Ledger(DATABASE)
                target.ingest(machine, batch)
                return target.report()

            report = await anyio.to_thread.run_sync(ingest)
        except (OSError, ValueError, sqlite3.Error):
            return JSONResponse({"error": "usage ledger unavailable"}, status_code=503)
        response = JSONResponse(report, headers={"Cache-Control": "no-store"})
        if len(response.body) > MAX_BYTES:
            return JSONResponse(
                {"error": "usage response exceeds server limit"}, status_code=413
            )
        return response

    return endpoint

import asyncio
import base64
import json
import logging
import os
import socket
import subprocess
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

import anyio
import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route

from romper import apps, catalog, desktop
from romper.config import Config
from romper.display import display_number
from romper.mcp.audit import Audit
from romper.mcp.tokens import Tokens
from romper.mcp.tools import TOOLS, DesktopTools
from romper.usage.store import Ledger
from romper.web.server import private_sync_endpoint

PRINCIPAL: ContextVar[str] = ContextVar("mcp_token_name")
EXEC_ALLOWED: ContextVar[bool] = ContextVar("mcp_exec_allowed", default=False)
SOCKET = Path("/run/romper-mcp/http.sock")


class BearerGate:
    def __init__(self, app, tokens: Tokens):
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = [
            value for key, value in scope["headers"] if key.lower() == b"authorization"
        ]
        name = None
        can_exec = False
        required_scope = "usage-sync" if scope["path"] == "/usage-sync" else "mcp"
        if len(headers) == 1:
            scheme, _, bearer = headers[0].decode("latin1").partition(" ")
            if scheme.lower() == "bearer" and bearer and " " not in bearer:
                name = self.tokens.authenticate(bearer, scope=required_scope)
                can_exec = (
                    self.tokens.authenticate(bearer, scope="mcp:exec") == name
                    if name
                    else False
                )
        if name is None:
            response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            return await response(scope, receive, send)
        reset = PRINCIPAL.set(name)
        exec_reset = EXEC_ALLOWED.set(can_exec)
        scope["state"] = {**scope.get("state", {}), "token_name": name}
        try:
            return await self.app(scope, receive, send)
        finally:
            PRINCIPAL.reset(reset)
            EXEC_ALLOWED.reset(exec_reset)


def create_app(
    tokens: Tokens,
    audit: Audit,
    tools: DesktopTools,
    *,
    tailnet_host: str = "TAILNET_HOST",
    mcp_port: int = 8782,
    https_port: int = 8443,
    ledger: Ledger | None = None,
):
    server = Server("romper")
    locks: dict[str, anyio.Lock] = {}

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name=name,
                description=spec.description,
                inputSchema=spec.arguments.model_json_schema(),
            )
            for name, spec in TOOLS.items()
        ]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict):
        try:
            target = arguments.get("display", ":77")
            try:
                display_number(target)
                lock_key = target
            except ValueError:
                lock_key = "invalid"
            if name == "exec":
                lock_key = "exec"
            elif name in {
                "display_create",
                "display_list",
                "display_stop",
                "record_start",
                "record_stop",
                "record_list",
            }:
                lock_key = "lifecycle"
            lock = locks.setdefault(lock_key, anyio.Lock())
            async with lock:
                await anyio.to_thread.run_sync(
                    audit.record, PRINCIPAL.get(), name, arguments
                )
                spec = TOOLS.get(name)
                if spec is None:
                    raise ValueError("unknown tool")
                if name == "exec" and not EXEC_ALLOWED.get():
                    raise ValueError("mcp:exec scope is required")
                values = spec.arguments.model_validate(arguments).model_dump(
                    exclude_unset=True
                )
                result = await anyio.to_thread.run_sync(
                    lambda: getattr(tools, name)(**values)
                )
            if name == "screenshot":
                return [
                    types.ImageContent(
                        type="image",
                        data=base64.b64encode(result).decode(),
                        mimeType="image/png",
                    )
                ]
            return [
                types.TextContent(
                    type="text",
                    text="OK"
                    if result is None
                    else (
                        json.dumps(result)
                        if isinstance(result, (dict, list))
                        else str(result)
                    ),
                )
            ]
        except (
            ValueError,
            OSError,
            subprocess.SubprocessError,
            apps.AppError,
            catalog.CatalogError,
            desktop.DesktopError,
        ) as error:
            logging.getLogger(__name__).error(
                "Desktop action failed (%s)", type(error).__name__
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text="Desktop action refused or failed."
                    )
                ],
                isError=True,
            )

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "localhost",
            f"127.0.0.1:{mcp_port}",
            f"localhost:{mcp_port}",
            f"{tailnet_host}:{https_port}",
        ],
        allowed_origins=[
            f"http://127.0.0.1:{mcp_port}",
            f"http://localhost:{mcp_port}",
            f"https://{tailnet_host}:{https_port}",
        ],
    )
    manager = StreamableHTTPSessionManager(
        server, json_response=True, stateless=True, security_settings=security
    )

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    class Endpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    app = Starlette(
        routes=[
            Route("/mcp", Endpoint(), methods=["GET", "POST", "DELETE"]),
            Route(
                "/usage-sync",
                private_sync_endpoint(
                    ledger,
                    allowed_hosts=security.allowed_hosts,
                    allowed_origins=security.allowed_origins,
                ),
                methods=["POST"],
            ),
        ],
        lifespan=lifespan,
    )
    logging.getLogger("mcp").setLevel(logging.WARNING)
    return BearerGate(app, tokens)


def serve(settings: Config, tailnet_host: str) -> None:
    os.umask(0o077)
    tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp.bind(("127.0.0.1", settings.mcp_port))
        SOCKET.unlink(missing_ok=True)
        unix.bind(str(SOCKET))
        SOCKET.chmod(0o600)
        for listener in (tcp, unix):
            listener.listen(128)
            listener.setblocking(False)
        app = create_app(
            Tokens(),
            Audit(),
            DesktopTools(),
            tailnet_host=tailnet_host,
            mcp_port=settings.mcp_port,
            https_port=settings.mcp_https_port,
        )
        config = uvicorn.Config(
            app, log_level="warning", access_log=False, server_header=False
        )
        asyncio.run(uvicorn.Server(config).serve(sockets=[tcp, unix]))
    finally:
        tcp.close()
        unix.close()
        SOCKET.unlink(missing_ok=True)

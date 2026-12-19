"""FastAPI 应用装配：同源挂载 MCP Streamable HTTP、管理 API、WebSocket 与前端面板。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ai_meeting import __version__
from ai_meeting.api.admin_routes import build_admin_router
from ai_meeting.api.chat_routes import build_chat_router
from ai_meeting.api.ws import WsHub, build_ws_router
from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.application.security import load_or_create_admin_token
from ai_meeting.application.service import MeetingService
from ai_meeting.clock import Clock, SystemClock
from ai_meeting.config import AppConfig
from ai_meeting.mcp.server import build_mcp_server

ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}


def _default_frontend_dist() -> Path:
    return Path(__file__).resolve().parents[3] / "frontend" / "dist"


def create_app(
    config: AppConfig | None = None,
    clock: Clock | None = None,
    service: Any | None = None,
    frontend_dist: Path | None = None,
) -> FastAPI:
    """创建完整 FastAPI ASGI 应用。"""
    cfg = config or AppConfig()
    cfg.ensure_dirs()
    clk = clock or SystemClock()
    svc = service or MeetingService(config=cfg, clock=clk)
    admin_token = load_or_create_admin_token(cfg.admin_token_path)

    hub = WsHub()
    svc.register_ws_listener(hub.publish_sync)

    chat_svc = ChatRoomService(db=svc.db, config=cfg, clock=clk, notifier=svc.notifier)
    chat_svc.register_ws_listener(hub.publish_chat_sync)

    mcp = build_mcp_server(svc, chat_service=chat_svc)
    mcp_http_app = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await svc.recover_on_startup()
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="AI Meeting", version=__version__, lifespan=lifespan)
    app.state.config = cfg
    app.state.clock = clk
    app.state.service = svc
    app.state.chat_service = chat_svc
    app.state.mcp = mcp
    app.state.admin_token = admin_token
    app.state.ws_hub = hub

    @app.middleware("http")
    async def loopback_host_and_origin_guard(request: Request, call_next):
        """限制 Host 与 Origin 为本机回环地址，防止 DNS Rebinding 与跨站请求。"""
        host_hdr = (request.headers.get("host") or "").split(":")[0].strip("[]").lower()
        if host_hdr and host_hdr not in ALLOWED_LOOPBACK_HOSTS:
            return JSONResponse(status_code=403, content={"detail": "禁止非本机 Host 访问。"})
        origin = request.headers.get("origin")
        if origin:
            parsed = urlparse(origin)
            orig_host = (parsed.hostname or "").lower()
            if orig_host not in ALLOWED_LOOPBACK_HOSTS:
                return JSONResponse(status_code=403, content={"detail": "禁止跨站 Origin 访问。"})
        return await call_next(request)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "ai-meeting",
            "version": __version__,
            "host": cfg.host,
            "port": cfg.port,
            "server_time": clk.now().isoformat(),
        }

    app.include_router(build_admin_router())
    app.include_router(build_chat_router())
    app.include_router(build_ws_router(hub))

    dist_dir = frontend_dist or _default_frontend_dist()
    if dist_dir.exists() and (dist_dir / "index.html").exists():
        assets_dir = dist_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(dist_dir / "index.html")

        @app.get("/rooms/{full_path:path}", include_in_schema=False)
        async def serve_spa_routes(full_path: str) -> FileResponse:
            return FileResponse(dist_dir / "index.html")

    # 挂载 MCP Streamable HTTP 到 /mcp
    app.mount("/", mcp_http_app)
    return app

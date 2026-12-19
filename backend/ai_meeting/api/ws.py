"""同源 WebSocket 实时事件指示推送（只推送 room_id 与 latest_seq，不推送敏感或未揭晓正文）。"""

from __future__ import annotations

import asyncio
import hmac
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ai_meeting.api.admin_routes import ADMIN_COOKIE_NAME


class WsHub:
    """管理面板 WebSocket 广播中心。"""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    def publish_sync(self, room_id: str, latest_seq: int) -> None:
        if not self._clients or self._loop is None:
            return
        msg = {"type": "seq_update", "room_id": room_id, "latest_seq": latest_seq}
        asyncio.run_coroutine_threadsafe(self._broadcast(msg), self._loop)

    def publish_chat_sync(self, channel_id: str, latest_seq: int) -> None:
        if not self._clients or self._loop is None:
            return
        msg = {"type": "chat_update", "channel_id": channel_id, "latest_seq": latest_seq}
        asyncio.run_coroutine_threadsafe(self._broadcast(msg), self._loop)

    async def _broadcast(self, msg: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for ws in list(self._clients):
            try:
                await ws.send_json(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)


def build_ws_router(hub: WsHub) -> APIRouter:
    router = APIRouter()

    @router.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket) -> None:
        expected = websocket.app.state.admin_token
        cookie_tok = websocket.cookies.get(ADMIN_COOKIE_NAME, "")
        query_tok = websocket.query_params.get("token", "")
        candidate = cookie_tok or query_tok
        if not candidate or not hmac.compare_digest(candidate, expected):
            await websocket.close(code=4401)
            return
        hub.bind_loop(asyncio.get_running_loop())
        await hub.connect(websocket)
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            hub.disconnect(websocket)
        except Exception:
            hub.disconnect(websocket)

    return router

"""管理面板 REST API (/api/v1)。"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from ai_meeting.domain.errors import MeetingError

ADMIN_COOKIE_NAME = "ai_meeting_admin"


def _verify_admin(
    request: Request,
    authorization: str | None = Header(default=None),
    admin_cookie: str | None = Cookie(default=None, alias=ADMIN_COOKIE_NAME),
) -> str:
    expected = request.app.state.admin_token
    candidate = ""
    if authorization and authorization.lower().startswith("bearer "):
        candidate = authorization[7:].strip()
    elif admin_cookie:
        candidate = admin_cookie.strip()
    if not candidate or not hmac.compare_digest(candidate, expected):
        raise HTTPException(status_code=401, detail="需要本机管理令牌认证。")
    return "ADMIN"


class LoginBody(BaseModel):
    token: str


class CreateRoomBody(BaseModel):
    code: str
    topic: str
    mode: str = "discuss"
    template: str = "general"
    seats: list[dict[str, Any]] | None = None
    start_policy: str = "all_ready"
    work_policy_ref: str | None = None


class ActionBody(BaseModel):
    request_id: str
    action: str
    expected_version: int | None = None
    payload: dict[str, Any] = {}


class PolicyBody(BaseModel):
    policy_id: str
    config: dict[str, Any]


def build_admin_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.post("/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        expected = request.app.state.admin_token
        if not hmac.compare_digest(body.token.strip(), expected):
            raise HTTPException(status_code=401, detail="管理令牌无效。")
        response.set_cookie(
            key=ADMIN_COOKIE_NAME,
            value=expected,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return {"ok": True}

    @router.post("/auth/logout")
    async def logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(key=ADMIN_COOKIE_NAME, path="/")
        return {"ok": True}

    @router.get("/auth/me", dependencies=[Depends(_verify_admin)])
    async def auth_me() -> dict[str, Any]:
        return {"ok": True, "role": "ADMIN"}

    @router.get("/rooms", dependencies=[Depends(_verify_admin)])
    async def list_rooms(request: Request) -> dict[str, Any]:
        svc = request.app.state.service
        return {"ok": True, "rooms": svc.admin_list_rooms()}

    @router.post("/rooms", dependencies=[Depends(_verify_admin)])
    async def create_room(body: CreateRoomBody, request: Request) -> dict[str, Any]:
        svc = request.app.state.service
        try:
            data = await svc.admin_create_room_wizard(
                code=body.code,
                topic=body.topic,
                mode=body.mode,
                template=body.template,
                seats=body.seats,
                start_policy=body.start_policy,
                work_policy_ref=body.work_policy_ref,
            )
            return {"ok": True, **data}
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.get("/rooms/{room_id}", dependencies=[Depends(_verify_admin)])
    async def get_room(room_id: str, request: Request) -> dict[str, Any]:
        svc = request.app.state.service
        try:
            return {"ok": True, "room": svc.admin_get_room_detail(room_id)}
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.get("/rooms/{room_id}/events", dependencies=[Depends(_verify_admin)])
    async def get_room_events(
        room_id: str, request: Request, after_seq: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        svc = request.app.state.service
        try:
            events = svc.admin_get_events(room_id, after_seq=after_seq, limit=limit)
            return {"ok": True, "events": events}
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.get("/rooms/{room_id}/report.md", dependencies=[Depends(_verify_admin)])
    async def get_room_report_md(room_id: str, request: Request) -> Response:
        svc = request.app.state.service
        try:
            md = svc.admin_get_report_md(room_id)
            return PlainTextResponse(
                content=md,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="meeting-{room_id[:8]}.md"'},
            )
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.post("/rooms/{room_id}/actions", dependencies=[Depends(_verify_admin)])
    async def room_action(room_id: str, body: ActionBody, request: Request) -> dict[str, Any]:
        svc = request.app.state.service
        try:
            res = await svc.admin_action(
                room_id=room_id,
                action=body.action,
                request_id=body.request_id,
                expected_version=body.expected_version,
                payload=body.payload,
            )
            return {"ok": True, "result": res}
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.delete("/rooms/{room_id}", dependencies=[Depends(_verify_admin)])
    async def delete_room(room_id: str, request: Request) -> dict[str, Any]:
        svc = request.app.state.service
        try:
            return {"ok": True, **svc.admin_delete_room(room_id)}
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.get("/policies", dependencies=[Depends(_verify_admin)])
    async def list_policies(request: Request) -> dict[str, Any]:
        return {"ok": True, "policies": request.app.state.service.list_policies()}

    @router.post("/policies", dependencies=[Depends(_verify_admin)])
    async def upsert_policy(body: PolicyBody, request: Request) -> dict[str, Any]:
        try:
            return {"ok": True, "policy": request.app.state.service.upsert_policy(body.policy_id, body.config)}
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.delete("/policies/{policy_id}", dependencies=[Depends(_verify_admin)])
    async def delete_policy(policy_id: str, request: Request) -> dict[str, Any]:
        try:
            return {"ok": True, **request.app.state.service.delete_policy(policy_id)}
        except MeetingError as exc:
            raise HTTPException(status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}) from exc

    @router.get("/doctor", dependencies=[Depends(_verify_admin)])
    async def doctor(request: Request) -> dict[str, Any]:
        return request.app.state.service.doctor_report()

    return router

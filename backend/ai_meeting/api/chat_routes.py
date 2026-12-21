"""常驻聊天室 REST API (/api/v1/chat)。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ai_meeting.api.admin_routes import _verify_admin
from ai_meeting.application.chatroom import MAX_SEAT_TAGS, MAX_SEAT_TAG_LENGTH, SEAT_TAG_GROUPS
from ai_meeting.domain.errors import MeetingError


class CreateChannelBody(BaseModel):
    topic: str = ""


class ChatSendBody(BaseModel):
    text: str
    cross_review: bool = True
    mode: str = "chat"  # chat | qa | discuss | review | blind
    host_seat: str | None = None
    target_seats: list[str] | None = None
    target_path: str = ""


class ThreadFollowupBody(BaseModel):
    text: str
    target_seats: list[str] | None = None


class SeatTagsBody(BaseModel):
    tags: list[str]


class ChannelHostBody(BaseModel):
    seat: str = ""


class DissolveBody(BaseModel):
    text: str = ""


class FreeDiscussionBody(BaseModel):
    enabled: bool | None = None
    limit: Any = None


def build_chat_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1/chat")

    @router.get("/channels", dependencies=[Depends(_verify_admin)])
    async def list_channels(request: Request) -> dict[str, Any]:
        return {"ok": True, "channels": request.app.state.chat_service.list_channels()}

    @router.post("/channels", dependencies=[Depends(_verify_admin)])
    async def create_channel(body: CreateChannelBody, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.create_channel(topic=body.topic)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.delete("/channels/{channel_id}", dependencies=[Depends(_verify_admin)])
    async def delete_channel(channel_id: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.delete_channel(channel_id=channel_id)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.get("/channels/{channel_id}/state", dependencies=[Depends(_verify_admin)])
    async def get_state(
        channel_id: str, request: Request, after_seq: int = 0, limit: int = 200
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            data = chat_svc.get_channel_state(channel_id=channel_id, after_seq=after_seq, limit=limit)
            return {"ok": True, **data}
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/channels/{channel_id}/send", dependencies=[Depends(_verify_admin)])
    async def send_message(channel_id: str, body: ChatSendBody, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            res = await chat_svc.user_send(
                channel_id=channel_id,
                text=body.text,
                mode=body.mode,
                cross_review=body.cross_review,
                host_seat=body.host_seat,
                target_seats=body.target_seats,
                target_path=body.target_path,
            )
            return res
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.put("/channels/{channel_id}/host", dependencies=[Depends(_verify_admin)])
    async def update_channel_host(
        channel_id: str, body: ChannelHostBody, request: Request
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.set_channel_host(channel_id=channel_id, seat=body.seat)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/channels/{channel_id}/archive", dependencies=[Depends(_verify_admin)])
    async def archive_channel(channel_id: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.archive_and_clear_channel(channel_id=channel_id)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/channels/{channel_id}/dissolve", dependencies=[Depends(_verify_admin)])
    async def dissolve_channel(
        channel_id: str, request: Request, body: DissolveBody | None = None
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.dissolve_channel(
                channel_id=channel_id, text=body.text if body else ""
            )
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.get("/channels/{channel_id}/archives", dependencies=[Depends(_verify_admin)])
    async def list_channel_archives(
        channel_id: str, request: Request, limit: int = 20, offset: int = 0
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return chat_svc.list_channel_archives(
                channel_id=channel_id, limit=limit, offset=offset
            )
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.get("/archives/{archive_id}", dependencies=[Depends(_verify_admin)])
    async def get_archive(archive_id: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return chat_svc.get_archive(archive_id=archive_id)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.put("/channels/{channel_id}/seats/{seat}/tags", dependencies=[Depends(_verify_admin)])
    async def update_seat_tags(
        channel_id: str, seat: str, body: SeatTagsBody, request: Request
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.set_seat_tags(channel_id=channel_id, seat=seat, tags=body.tags)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.put("/channels/{channel_id}/free-discussion", dependencies=[Depends(_verify_admin)])
    async def update_free_discussion(
        channel_id: str, body: FreeDiscussionBody, request: Request
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.set_free_discussion(
                channel_id=channel_id, enabled=body.enabled, limit=body.limit
            )
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/threads/{thread_id}/followup", dependencies=[Depends(_verify_admin)])
    async def followup_thread(
        thread_id: str, body: ThreadFollowupBody, request: Request
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.thread_followup(
                thread_id=thread_id, text=body.text, target_seats=body.target_seats
            )
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/threads/{thread_id}/cancel", dependencies=[Depends(_verify_admin)])
    async def cancel_thread(thread_id: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.cancel_thread(thread_id=thread_id)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/threads/{thread_id}/reveal", dependencies=[Depends(_verify_admin)])
    async def reveal_blind_thread(thread_id: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.reveal_blind_thread(thread_id=thread_id)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.delete("/members/{member_id}", dependencies=[Depends(_verify_admin)])
    async def remove_member(member_id: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.remove_member(member_id=member_id)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/channels/{channel_id}/seats/{seat}/reinvite", dependencies=[Depends(_verify_admin)])
    async def reinvite_seat(channel_id: str, seat: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.reinvite_seat(channel_id=channel_id, seat=seat)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.post("/channels/{channel_id}/seats/{seat}/release", dependencies=[Depends(_verify_admin)])
    async def release_seat(channel_id: str, seat: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.release_removed_seat(channel_id=channel_id, seat=seat)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.get("/ide-tags", dependencies=[Depends(_verify_admin)])
    async def list_ide_tags(request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        return {
            "ok": True,
            "items": chat_svc.list_ide_default_tags(),
            "tag_groups": [{"group": g, "tags": list(ts)} for g, ts in SEAT_TAG_GROUPS],
            "max_tags": MAX_SEAT_TAGS,
            "max_tag_length": MAX_SEAT_TAG_LENGTH,
        }

    @router.put("/ide-tags/{ide_name}", dependencies=[Depends(_verify_admin)])
    async def update_ide_tags(
        ide_name: str, body: SeatTagsBody, request: Request
    ) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.set_ide_default_tags(ide_name=ide_name, tags=body.tags)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    @router.delete("/ide-tags/{ide_name}", dependencies=[Depends(_verify_admin)])
    async def remove_ide_tags(ide_name: str, request: Request) -> dict[str, Any]:
        chat_svc = request.app.state.chat_service
        try:
            return await chat_svc.delete_ide_default_tags(ide_name=ide_name)
        except MeetingError as exc:
            raise HTTPException(
                status_code=exc.http_status, detail={"code": exc.code.value, "message": exc.message}
            ) from exc

    return router

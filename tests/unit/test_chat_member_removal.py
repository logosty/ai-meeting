"""常驻聊天室移除防自动重连与手动重新邀请测试。"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ai_meeting.api.app import create_app
from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.database import Database


def _make_service(tmp_path: Path) -> tuple[ChatRoomService, Database, AppConfig, FakeClock]:
    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    clk = FakeClock()
    svc = ChatRoomService(db=db, config=cfg, clock=clk)
    return svc, db, cfg, clk


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse(res: Any) -> dict[str, Any]:
    if getattr(res, "structured_content", None) is not None:
        return dict(res.structured_content)
    for item in getattr(res, "content", []):
        if getattr(item, "text", None):
            return json.loads(item.text)
    raise AssertionError(f"无法解析 MCP 返回: {res!r}")


@pytest.mark.asyncio
async def test_removed_member_blocks_reconnect_and_signals_wait(tmp_path: Path) -> None:
    svc, db, cfg, clk = _make_service(tmp_path)
    await svc.join_channel(channel_id="c1", seat="A", display_name="Host")
    jb = await svc.join_channel(channel_id="c1", seat="B", display_name="Worker")
    bb = jb["binding"]

    # 阻塞中的 wait_next 在被移除后应立即唤醒并返回 REMOVED 终止信号
    waiter = asyncio.create_task(svc.wait_next(channel_id="c1", binding=bb, wait_seconds=10))
    await asyncio.sleep(0.05)
    rm = await svc.remove_member(member_id=jb["member_id"])
    assert rm == {"ok": True, "member_id": jb["member_id"], "channel_id": "c1", "seat": "B", "removed": True}

    sig = await asyncio.wait_for(waiter, timeout=2.0)
    assert sig["ok"] is True
    assert sig["action"] == "REMOVED"
    assert sig["channel_id"] == "c1"
    assert sig["seat"] == "B"
    assert sig["reason"] == "REMOVED_BY_USER"
    assert sig["retryable"] is False
    assert sig["do_not_reconnect"] is True
    assert "chat_join" in sig["hint"]

    # 再次使用旧 binding 调 wait_next 仍返回 REMOVED；其他写操作拒绝且明确禁止重连
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "REMOVED"
    for coro in (
        svc.submit_reply(channel_id="c1", binding=bb, content="不应成功"),
        svc.contact_seat(channel_id="c1", binding=bb, to_seat="A", content="不应成功"),
        svc.leave_channel(channel_id="c1", binding=bb),
    ):
        with pytest.raises(MeetingError) as exc:
            await coro
        assert exc.value.code == ErrorCode.FORBIDDEN
        assert exc.value.retryable is False
        assert "不要自动调用 chat_join" in exc.value.recovery_action

    # 无授权同席重连必须被服务端拦截（大小写归一化）
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="c1", seat="b")
    assert exc.value.code == ErrorCode.FORBIDDEN
    assert exc.value.retryable is False

    # 其他频道不受影响
    other = await svc.join_channel(channel_id="c2", seat="B")
    assert other["seat"] == "B"

    # 自动分配席位必须跳过被移除的 B 席
    auto = await svc.join_channel(channel_id="c1", display_name="Newcomer")
    assert auto["seat"] == "C"

    st = svc.get_channel_state(channel_id="c1")
    assert len(st["removed_seats"]) == 1
    assert st["removed_seats"][0]["seat"] == "B"
    assert st["removed_seats"][0]["invite_pending"] is False
    guide_b = next(g for g in st["join_guides"] if g["seat"] == "B")
    assert guide_b["removed"] is True and guide_b["invite_pending"] is False

    # 重启服务复用同一 SQLite 后禁连状态依然生效
    restarted = ChatRoomService(db=db, config=cfg, clock=clk)
    assert (await restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "REMOVED"
    with pytest.raises(MeetingError) as exc:
        await restarted.join_channel(channel_id="c1", seat="B")
    assert exc.value.code == ErrorCode.FORBIDDEN


@pytest.mark.asyncio
async def test_protected_seat_can_be_invited_after_leaving(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    member = await svc.join_channel(channel_id="c1", seat="Z")
    await svc.remove_member(member_id=member["member_id"])
    invitation = await svc.reinvite_seat(channel_id="c1", seat="Z")
    restored = await svc.join_channel(channel_id="c1", seat="Z", invite_code=invitation["invite_code"])
    await svc.leave_channel(channel_id="c1", binding=restored["binding"])
    state = svc.get_channel_state(channel_id="c1")
    assert [item["seat"] for item in state["removed_seats"]] == ["Z"]
    assert (await svc.reinvite_seat(channel_id="c1", seat="Z"))["invite_code"]


@pytest.mark.asyncio
async def test_reinvite_one_time_token_rotation_and_consumption(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    await svc.join_channel(channel_id="c1", seat="A")
    jb = await svc.join_channel(channel_id="c1", seat="B", display_name="Worker-B", role_hint="审查")
    await svc.remove_member(member_id=jb["member_id"])

    # 未移除席位不可发起重新邀请
    with pytest.raises(MeetingError) as exc:
        await svc.reinvite_seat(channel_id="c1", seat="A")
    assert exc.value.code == ErrorCode.REQUEST_CONFLICT

    inv1 = await svc.reinvite_seat(channel_id="c1", seat="b")
    code1 = inv1["invite_code"]
    assert inv1["seat"] == "B"
    assert code1 in inv1["join_prompt"]
    assert "seat=B" in inv1["join_prompt"]

    # 状态视图只暴露 invite_pending，绝不泄露 invite_code
    st = svc.get_channel_state(channel_id="c1")
    assert st["removed_seats"][0]["invite_pending"] is True
    assert code1 not in json.dumps(st, ensure_ascii=False)
    guide_b = next(g for g in st["join_guides"] if g["seat"] == "B")
    assert guide_b["removed"] is True and guide_b["invite_pending"] is True

    # 即使已生成邀请，无码或错码仍被拦截；缺 seat 带码报 INVALID_PAYLOAD
    for kwargs in (
        {"channel_id": "c1", "seat": "B"},
        {"channel_id": "c1", "seat": "B", "invite_code": "wrong-code"},
    ):
        with pytest.raises(MeetingError) as exc:
            await svc.join_channel(**kwargs)
        assert exc.value.code == ErrorCode.FORBIDDEN
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="c1", invite_code=code1)
    assert exc.value.code == ErrorCode.INVALID_PAYLOAD

    # 再次邀请轮换凭证，旧邀请码失效
    inv2 = await svc.reinvite_seat(channel_id="c1", seat="B")
    code2 = inv2["invite_code"]
    assert code2 != code1
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="c1", seat="B", invite_code=code1)
    assert exc.value.code == ErrorCode.FORBIDDEN

    # 使用最新一次性邀请码成功入席；消费后保留 PROTECTED 保护以防旧指令无令牌挤掉新会话
    rejoined = await svc.join_channel(channel_id="c1", seat="B", invite_code=code2)
    assert rejoined["seat"] == "B"
    st_after = svc.get_channel_state(channel_id="c1")
    assert st_after["removed_seats"] == []
    member_b = next(m for m in st_after["members"] if m["seat"] == "B")
    assert member_b["protected"] is True and member_b["invite_pending"] is False
    guide_b_after = next(g for g in st_after["join_guides"] if g["seat"] == "B")
    assert guide_b_after["removed"] is False and guide_b_after["protected"] is True and guide_b_after["invite_pending"] is False

    # 旧邀请码消费后拒绝复用；无邀请码也不能挤掉当前受保护会话
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="c1", seat="B", invite_code=code2)
    assert exc.value.code == ErrorCode.FORBIDDEN
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="c1", seat="B")
    assert exc.value.code == ErrorCode.FORBIDDEN
    assert "防挤占保护" in exc.value.message

    # 受保护席位可通过管理员重新生成邀请码进行授权换席，换席后旧码依然失效
    inv3 = await svc.reinvite_seat(channel_id="c1", seat="B")
    assert inv3["status"] == "PROTECTED" and inv3["invite_code"] != code2
    replaced = await svc.join_channel(channel_id="c1", seat="B", invite_code=inv3["invite_code"])
    assert replaced["seat"] == "B"
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="c1", seat="B", invite_code=inv3["invite_code"])
    assert exc.value.code == ErrorCode.FORBIDDEN

    # 再次移除后回到 REMOVED 状态，历史邀请码仍不可用
    await svc.remove_member(member_id=replaced["member_id"])
    st_removed_again = svc.get_channel_state(channel_id="c1")
    assert len(st_removed_again["removed_seats"]) == 1
    assert st_removed_again["removed_seats"][0]["seat"] == "B"
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="c1", seat="B", invite_code=inv3["invite_code"])
    assert exc.value.code == ErrorCode.FORBIDDEN


@pytest.mark.asyncio
async def test_remove_idempotency_and_leave_vs_replaced_reasons(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    jb1 = await svc.join_channel(channel_id="c1", seat="B", display_name="First")
    jb2 = await svc.join_channel(channel_id="c1", seat="B", display_name="Second")

    # 旧会话被新会话替换时提示停止，不鼓励重复 chat_join
    with pytest.raises(MeetingError) as exc:
        await svc.wait_next(channel_id="c1", binding=jb1["binding"], wait_seconds=1)
    assert exc.value.code == ErrorCode.BINDING_INVALID
    assert "替换" in exc.value.message
    assert "不要重复" in exc.value.recovery_action

    # 移除已失效旧 member_id 不得误封当前在线会话
    with pytest.raises(MeetingError) as exc:
        await svc.remove_member(member_id=jb1["member_id"])
    assert exc.value.code == ErrorCode.REQUEST_CONFLICT
    assert len(svc.get_channel_state(channel_id="c1")["members"]) == 1

    # 移除当前会话并生成邀请后，重复移除应幂等保留 invite_pending
    await svc.remove_member(member_id=jb2["member_id"])
    await svc.reinvite_seat(channel_id="c1", seat="B")
    dup = await svc.remove_member(member_id=jb2["member_id"])
    assert dup["already_removed"] is True
    assert svc.get_channel_state(channel_id="c1")["removed_seats"][0]["invite_pending"] is True

    # 主动退出的席位不进入禁连表，可正常重新加入
    jc = await svc.join_channel(channel_id="c1", seat="C")
    await svc.leave_channel(channel_id="c1", binding=jc["binding"])
    assert all(r["seat"] != "C" for r in svc.get_channel_state(channel_id="c1")["removed_seats"])
    re_c = await svc.join_channel(channel_id="c1", seat="C")
    assert re_c["seat"] == "C"


@pytest.mark.asyncio
async def test_prompts_include_removed_stop_guidance(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    ja = await svc.join_channel(channel_id="c1", seat="A", display_name="Alpha")
    st = svc.get_channel_state(channel_id="c1")

    assert "REMOVED" in st["default_join_prompt"]
    assert "不传 seat" in st["default_join_prompt"]
    assert "侧重" not in st["default_join_prompt"]
    assert "A 席" not in st["default_join_prompt"]
    assert "REMOVED" in st["members"][0]["wakeup_prompt"]

    await svc.remove_member(member_id=ja["member_id"])
    inv = await svc.reinvite_seat(channel_id="c1", seat="A")
    assert "REMOVED" in inv["join_prompt"]
    assert inv["invite_code"] in inv["join_prompt"]


@pytest.mark.asyncio
async def test_mcp_chat_join_invite_code_and_removed_wait(tmp_path: Path) -> None:
    port = _free_port()
    cfg = AppConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "data")
    app = create_app(config=cfg)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                if httpx.get(f"{base_url}/health", timeout=0.3).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.1)

        async with (
            streamable_http_client(f"{base_url}/mcp") as (r, w),
            ClientSession(r, w) as sess,
        ):
            await sess.initialize()
            joined = _parse(await sess.call_tool("chat_join", {"seat": "B", "channel_id": "104", "display_name": "TestB"}))
            assert joined["ok"] is True
            bb = joined["binding"]

            waiter = asyncio.create_task(
                sess.call_tool("chat_wait", {"binding": bb, "channel_id": "104", "hold_seconds": 20})
            )
            await asyncio.sleep(0.15)
            await app.state.chat_service.remove_member(member_id=joined["member_id"])

            sig = _parse(await asyncio.wait_for(waiter, timeout=3.0))
            assert sig["ok"] is True and sig["action"] == "REMOVED" and sig["do_not_reconnect"] is True

            blocked = _parse(await sess.call_tool("chat_join", {"seat": "B", "channel_id": "104"}))
            assert blocked["ok"] is False
            assert blocked["error"]["code"] == "FORBIDDEN"
            assert blocked["error"]["retryable"] is False

            inv = await app.state.chat_service.reinvite_seat(channel_id="104", seat="B")
            rejoined = _parse(
                await sess.call_tool(
                    "chat_join",
                    {"seat": "B", "channel_id": "104", "invite_code": inv["invite_code"]},
                )
            )
            assert rejoined["ok"] is True and rejoined["seat"] == "B"
    finally:
        server.should_exit = True
        thread.join(timeout=5)

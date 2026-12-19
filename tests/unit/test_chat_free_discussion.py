"""常驻聊天室自由讨论模式测试：频道开关/鉴权/隔离、公开 CHAT 互投、独立 ACK、定向与任务排除、防无限互回。"""

from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ai_meeting.api.app import create_app
from ai_meeting.application.chatroom import FREE_DISCUSSION_MAX_BROADCASTS, ChatRoomService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.storage.database import Database


def _parse_mcp(res: Any) -> dict[str, Any]:
    if getattr(res, "structured_content", None) is not None:
        return dict(res.structured_content)
    for item in getattr(res, "content", []):
        if getattr(item, "text", None):
            return json.loads(item.text)
    raise AssertionError(f"无法解析 MCP 返回: {res!r}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _running_app(tmp_path: Path) -> Iterator[tuple[str, str]]:
    port = _free_port()
    cfg = AppConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "data")
    app = create_app(config=cfg)
    admin_tok = app.state.admin_token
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
        else:
            pytest.fail("测试服务未就绪")
        yield base_url, admin_tok
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _make_service(tmp_path: Path) -> tuple[ChatRoomService, Database, AppConfig, FakeClock]:
    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    clk = FakeClock()
    svc = ChatRoomService(db=db, config=cfg, clock=clk)
    return svc, db, cfg, clk


def _put_free_discussion(
    base_url: str, channel_id: str, enabled: bool, token: str | None
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return httpx.put(
        f"{base_url}/api/v1/chat/channels/{channel_id}/free-discussion",
        headers=headers,
        json={"enabled": enabled},
        timeout=3.0,
    )


def _get_state(base_url: str, channel_id: str, token: str) -> dict:
    resp = httpx.get(
        f"{base_url}/api/v1/chat/channels/{channel_id}/state",
        headers={"Authorization": f"Bearer {token}"},
        timeout=3.0,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_free_discussion_toggle_auth_and_channel_isolation(tmp_path: Path) -> None:
    with _running_app(tmp_path) as (base_url, admin_tok):
        # 默认关闭，state 顶层返回 free_discussion=False
        st_lobby = _get_state(base_url, "lobby", admin_tok)
        assert st_lobby["free_discussion"] is False

        # 管理员鉴权：无令牌/错令牌均 401
        assert _put_free_discussion(base_url, "lobby", True, None).status_code == 401
        assert _put_free_discussion(base_url, "lobby", True, "wrong-token").status_code == 401

        # 不存在的频道返回 404
        assert _put_free_discussion(base_url, "missing-ch", True, admin_tok).status_code == 404

        # 开启 lobby 自由讨论
        res_on = _put_free_discussion(base_url, "lobby", True, admin_tok)
        assert res_on.status_code == 200
        assert res_on.json() == {"ok": True, "channel_id": "lobby", "free_discussion": True}
        assert _get_state(base_url, "lobby", admin_tok)["free_discussion"] is True

        # 新建频道默认关闭，与 lobby 相互独立
        created = httpx.post(
            f"{base_url}/api/v1/chat/channels",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"topic": "自由讨论隔离"},
            timeout=3.0,
        )
        assert created.status_code == 200
        ch_id = created.json()["channel"]["channel_id"]
        assert created.json()["channel"]["free_discussion"] is False
        assert _get_state(base_url, ch_id, admin_tok)["free_discussion"] is False

        # 关闭 lobby 自由讨论
        res_off = _put_free_discussion(base_url, "lobby", False, admin_tok)
        assert res_off.status_code == 200
        assert res_off.json()["free_discussion"] is False
        assert _get_state(base_url, "lobby", admin_tok)["free_discussion"] is False


@pytest.mark.asyncio
async def test_free_discussion_broadcast_independent_ack_and_exclusions(tmp_path: Path) -> None:
    svc, db, cfg, clk = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="SeatA")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="SeatB")
    jc = await svc.join_channel(seat="C", channel_id="c1", display_name="SeatC")
    ba, bb, bc = ja["binding"], jb["binding"], jc["binding"]

    # 默认关闭：AI 公开 CHAT 不互投
    assert svc.get_channel_state(channel_id="c1")["free_discussion"] is False
    await svc.submit_reply(channel_id="c1", binding=ba, content="关闭时发言", msg_type="CHAT")
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "WAIT"
    assert (await svc.wait_next(channel_id="c1", binding=bc, wait_seconds=1))["action"] == "WAIT"

    # 开启并验证重启后持久化
    await svc.set_free_discussion(channel_id="c1", enabled=True)
    svc_restarted = ChatRoomService(db=db, config=cfg, clock=clk)
    assert svc_restarted.get_channel_state(channel_id="c1")["free_discussion"] is True

    # 开启后 A 发公开 CHAT：排除自身，B 和 C 均收到且独立 ACK
    sent = await svc_restarted.submit_reply(channel_id="c1", binding=ba, content="大家好，聊聊方案", msg_type="CHAT")
    assert (await svc_restarted.wait_next(channel_id="c1", binding=ba, wait_seconds=1))["action"] == "WAIT"

    msg_b = await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert msg_b["action"] == "MESSAGE"
    assert msg_b["from"] == "A"
    assert msg_b["type"] == "CHAT"
    assert msg_b["thread_id"] is None
    assert msg_b["seq"] == sent["seq"]

    # B ACK 后，C 仍可独立收到同一条消息
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=sent["seq"]))["action"] == "WAIT"
    msg_c = await svc_restarted.wait_next(channel_id="c1", binding=bc, wait_seconds=1)
    assert msg_c["action"] == "MESSAGE" and msg_c["seq"] == sent["seq"] and msg_c["from"] == "A"
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bc, wait_seconds=1, ack_seq=sent["seq"]))["action"] == "WAIT"

    # 排除定向：contact_seat 仅目标席收到，第三席不收到
    direct = await svc_restarted.contact_seat(binding=ba, to_seat="B", content="仅提醒B", channel_id="c1")
    got_direct_b = await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got_direct_b["action"] == "MESSAGE" and got_direct_b["seq"] == direct["seq"]
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=direct["seq"]))["action"] == "WAIT"
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bc, wait_seconds=1))["action"] == "WAIT"

    # 排除任务：QA 线程内提交不向其他席广播 CHAT
    await svc_restarted.user_send(channel_id="c1", text="请 A 回答任务", mode="qa", target_seats=["A"])
    tk = await svc_restarted.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    assert tk["action"] == "TASK"
    await svc_restarted.submit_reply(
        channel_id="c1",
        binding=ba,
        thread_id=tk["thread_id"],
        task_id=tk["task_id"],
        content="任务答复",
        msg_type="OPINION",
    )
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "WAIT"
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bc, wait_seconds=1))["action"] == "WAIT"

    # 排除委派任务结果：DELEGATE 提交 RESULT 仅发给 host，不广播给第三席
    job = await svc_restarted.contact_seat(binding=ba, to_seat="B", content="子任务", channel_id="c1", delegate=True)
    sub_tk = await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert sub_tk["action"] == "TASK"
    await svc_restarted.submit_reply(
        channel_id="c1",
        binding=bb,
        thread_id=job["thread_id"],
        task_id=sub_tk["task_id"],
        content="子任务结果",
        msg_type="OPINION",
    )
    res_a = await svc_restarted.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    assert res_a["action"] == "MESSAGE" and res_a["type"] == "RESULT"
    assert (await svc_restarted.wait_next(channel_id="c1", binding=ba, wait_seconds=1, ack_seq=res_a["seq"]))["action"] == "WAIT"
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bc, wait_seconds=1))["action"] == "WAIT"

    # 离线/STALE 席位不被加入自由讨论广播
    clk.advance(max(120, int(2.5 * svc_restarted.max_wait_seconds)) + 10)
    await svc_restarted.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    m_after_stale = await svc_restarted.submit_reply(channel_id="c1", binding=ba, content="C已过期", msg_type="CHAT")
    got_b2 = await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got_b2["action"] == "MESSAGE" and got_b2["seq"] == m_after_stale["seq"]
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bc, wait_seconds=1))["action"] == "WAIT"


@pytest.mark.asyncio
async def test_free_discussion_rate_limit_and_reset_on_user_chat(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="SeatA")
    ba = ja["binding"]
    await svc.set_free_discussion(channel_id="c1", enabled=True)

    # 仅单席在线时发公开 CHAT 不消耗广播配额
    solo = await svc.submit_reply(channel_id="c1", binding=ba, content="独白不耗配额", msg_type="CHAT")
    assert solo["free_discussion"] is True
    assert solo["broadcasted"] is False
    assert solo["broadcast_used"] == 0
    assert solo["broadcast_limit"] == FREE_DISCUSSION_MAX_BROADCASTS

    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="SeatB")
    bb = jb["binding"]

    # 用户发一次群聊，重置配额
    u1 = await svc.user_send(channel_id="c1", text="开始自由讨论", mode="chat")
    got_u1_a = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    assert got_u1_a["seq"] == u1["seq"]
    assert got_u1_a["free_discussion"] is True
    assert got_u1_a["broadcast_left"] == FREE_DISCUSSION_MAX_BROADCASTS
    assert (await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, ack_seq=u1["seq"]))["action"] == "WAIT"
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["seq"] == u1["seq"]
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=u1["seq"]))["action"] == "WAIT"

    # 连续交替发送 12 条公开 CHAT 均应互投成功，且透出余量并在 <= 3 时提醒收口
    for idx in range(FREE_DISCUSSION_MAX_BROADCASTS):
        sender_b, receiver_b, sender_seat = (ba, bb, "A") if idx % 2 == 0 else (bb, ba, "B")
        sent = await svc.submit_reply(channel_id="c1", binding=sender_b, content=f"互投-{idx + 1}", msg_type="CHAT")
        assert sent["free_discussion"] is True
        assert sent["broadcasted"] is True
        assert sent["broadcast_used"] == idx + 1
        assert sent["broadcast_limit"] == FREE_DISCUSSION_MAX_BROADCASTS
        got = await svc.wait_next(channel_id="c1", binding=receiver_b, wait_seconds=1)
        assert got["action"] == "MESSAGE" and got["seq"] == sent["seq"] and got["from"] == sender_seat
        assert got["free_discussion"] is True
        expected_left = FREE_DISCUSSION_MAX_BROADCASTS - (idx + 1)
        if expected_left > 0:
            assert got["broadcast_left"] == expected_left
            if expected_left <= 3:
                assert "收口" in got["hint"]
        else:
            assert "broadcast_left" not in got
        assert (await svc.wait_next(channel_id="c1", binding=receiver_b, wait_seconds=1, ack_seq=sent["seq"]))["action"] == "WAIT"

    # 第 13 条公开 CHAT 触顶：返回 broadcasted=False、reason、hint，且同轮追加一条 SYSTEM 提示
    over = await svc.submit_reply(channel_id="c1", binding=ba, content="第13条不广播", msg_type="CHAT")
    assert over["ok"] is True
    assert over["free_discussion"] is True
    assert over["broadcasted"] is False
    assert over["broadcast_used"] == FREE_DISCUSSION_MAX_BROADCASTS
    assert over["broadcast_limit"] == FREE_DISCUSSION_MAX_BROADCASTS
    assert over["reason"] == "FREE_DISCUSSION_LIMIT_REACHED"
    assert "重置额度" in over["hint"]
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "WAIT"

    # 第 14 条再次触顶：不重复追加 SYSTEM 提示
    over2 = await svc.submit_reply(channel_id="c1", binding=bb, content="第14条也不广播", msg_type="CHAT")
    assert over2["broadcasted"] is False and over2["reason"] == "FREE_DISCUSSION_LIMIT_REACHED"

    # get_channel_state 透出配额、仅对受限 AI 消息透出 free_discussion_limit_reached 且不泄露 pending，且同轮仅 1 条触顶 SYSTEM 提示
    st = svc.get_channel_state(channel_id="c1", after_seq=0, limit=200)
    assert st["free_discussion_used"] == FREE_DISCUSSION_MAX_BROADCASTS
    assert st["free_discussion_limit"] == FREE_DISCUSSION_MAX_BROADCASTS
    limit_notices = [
        m for m in st["messages"]
        if m["sender_type"] == "SYSTEM" and m["meta"].get("free_discussion_limit_notice") is True
    ]
    assert len(limit_notices) == 1
    msg_by_seq = {m["seq"]: m for m in st["messages"]}
    assert msg_by_seq[over["seq"]]["meta"] == {"free_discussion_limit_reached": True}
    assert msg_by_seq[over2["seq"]]["meta"] == {"free_discussion_limit_reached": True}
    # 正常广播的 AI 消息绝不泄露 pending 或 free_discussion_broadcast
    normal_ai_msgs = [m for m in st["messages"] if m["sender_type"] == "AI" and m["content"] == "互投-1"]
    assert len(normal_ai_msgs) == 1 and normal_ai_msgs[0]["meta"] == {}

    # 定向联系不受自由讨论广播上限阻断
    direct = await svc.contact_seat(binding=ba, to_seat="B", content="定向仍可达", channel_id="c1")
    got_direct = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got_direct["action"] == "MESSAGE" and got_direct["seq"] == direct["seq"]
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=direct["seq"]))["action"] == "WAIT"

    # 用户再次群聊后，配额重置，恢复 AI 互投广播
    u2 = await svc.user_send(channel_id="c1", text="继续下一轮讨论", mode="chat")
    assert (await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1))["seq"] == u2["seq"]
    assert (await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, ack_seq=u2["seq"]))["action"] == "WAIT"
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["seq"] == u2["seq"]
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=u2["seq"]))["action"] == "WAIT"

    resumed = await svc.submit_reply(channel_id="c1", binding=ba, content="重置后恢复广播", msg_type="CHAT")
    assert resumed["broadcasted"] is True and resumed["broadcast_used"] == 1
    got_resumed = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got_resumed["action"] == "MESSAGE" and got_resumed["seq"] == resumed["seq"] and got_resumed["from"] == "A"


@pytest.mark.asyncio
async def test_free_discussion_env_limit_and_closed_message_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEETING_FREE_DISCUSSION_MAX_BROADCASTS", "2")
    svc, _, _, _ = _make_service(tmp_path)
    assert svc.free_discussion_max_broadcasts == 2

    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="SeatA")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="SeatB")
    ba, bb = ja["binding"], jb["binding"]

    # 开关关闭时：submit_reply 返回 free_discussion=False/broadcasted=False，MESSAGE 不含 broadcast_left
    closed_reply = await svc.submit_reply(channel_id="c1", binding=ba, content="关闭时发言", msg_type="CHAT")
    assert closed_reply["free_discussion"] is False and closed_reply["broadcasted"] is False
    u_msg = await svc.user_send(channel_id="c1", text="关闭时用户消息", mode="chat")
    got_closed = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    assert got_closed["seq"] == u_msg["seq"]
    assert got_closed["free_discussion"] is False
    assert "broadcast_left" not in got_closed

    # 非正数 env 钳制为 >= 1，超上限 env 钳制为 <= 200
    monkeypatch.setenv("AI_MEETING_FREE_DISCUSSION_MAX_BROADCASTS", "0")
    svc_min, _, _, _ = _make_service(tmp_path / "min_env")
    assert svc_min.free_discussion_max_broadcasts == 1

    monkeypatch.setenv("AI_MEETING_FREE_DISCUSSION_MAX_BROADCASTS", "999")
    svc_max, _, _, _ = _make_service(tmp_path / "max_env")
    assert svc_max.free_discussion_max_broadcasts == 200


@pytest.mark.asyncio
async def test_channel_free_discussion_limit_persistence_validation_and_enforcement(tmp_path: Path) -> None:
    assert FREE_DISCUSSION_MAX_BROADCASTS == 30
    with _running_app(tmp_path) as (base_url, admin_tok):
        headers = {"Authorization": f"Bearer {admin_tok}"}
        # 默认上限为 30
        st_default = _get_state(base_url, "lobby", admin_tok)
        assert st_default["free_discussion_limit"] == 30

        # 空 body / 越界 / bool / 非整数均返回 400 INVALID_PAYLOAD
        for bad_body in ({}, {"limit": 0}, {"limit": 201}, {"limit": True}, {"limit": False}, {"limit": "10"}):
            resp = httpx.put(
                f"{base_url}/api/v1/chat/channels/lobby/free-discussion",
                headers=headers,
                json=bad_body,
                timeout=3.0,
            )
            assert resp.status_code == 400, (bad_body, resp.status_code, resp.text)
            assert resp.json()["detail"]["code"] == "INVALID_PAYLOAD"

        # 仅改 limit 返回 free_discussion + free_discussion_limit，且不改变 enabled 状态
        r_lim = httpx.put(
            f"{base_url}/api/v1/chat/channels/lobby/free-discussion",
            headers=headers,
            json={"limit": 15},
            timeout=3.0,
        )
        assert r_lim.status_code == 200
        assert r_lim.json() == {
            "ok": True,
            "channel_id": "lobby",
            "free_discussion": False,
            "free_discussion_limit": 15,
        }

        # 新建频道默认仍为 30，与 lobby 跨频道隔离
        created = httpx.post(
            f"{base_url}/api/v1/chat/channels",
            headers=headers,
            json={"topic": "上限隔离"},
            timeout=3.0,
        )
        assert created.status_code == 200
        ch_id = created.json()["channel"]["channel_id"]
        assert created.json()["channel"]["free_discussion_limit"] == 30
        assert _get_state(base_url, ch_id, admin_tok)["free_discussion_limit"] == 30
        assert _get_state(base_url, "lobby", admin_tok)["free_discussion_limit"] == 15

    # 服务层验证：重启持久化 + 触顶严格按频道自定义上限（3）生效
    svc, db, cfg, clk = _make_service(tmp_path / "svc_limit")
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="SeatA")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="SeatB")
    ba, bb = ja["binding"], jb["binding"]
    await svc.set_free_discussion(channel_id="c1", enabled=True, limit=3)

    svc_restarted = ChatRoomService(db=db, config=cfg, clock=clk)
    assert svc_restarted.get_channel_state(channel_id="c1")["free_discussion_limit"] == 3
    for idx in range(3):
        sender_b, recv_b = (ba, bb) if idx % 2 == 0 else (bb, ba)
        sent = await svc_restarted.submit_reply(channel_id="c1", binding=sender_b, content=f"限3-{idx + 1}", msg_type="CHAT")
        assert sent["broadcasted"] is True and sent["broadcast_limit"] == 3 and sent["broadcast_used"] == idx + 1
        got = await svc_restarted.wait_next(channel_id="c1", binding=recv_b, wait_seconds=1)
        assert got["action"] == "MESSAGE" and got["seq"] == sent["seq"]
        await svc_restarted.wait_next(channel_id="c1", binding=recv_b, wait_seconds=1, ack_seq=sent["seq"])

    blocked = await svc_restarted.submit_reply(channel_id="c1", binding=ba, content="第4条触顶", msg_type="CHAT")
    assert blocked["broadcasted"] is False
    assert blocked["broadcast_limit"] == 3
    assert blocked["reason"] == "FREE_DISCUSSION_LIMIT_REACHED"
    assert (await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "WAIT"


@pytest.mark.asyncio
async def test_chat_history_public_only_and_pagination(tmp_path: Path) -> None:
    with _running_app(tmp_path) as (base_url, admin_tok):
        async with (
            streamable_http_client(f"{base_url}/mcp") as (r, w),
            ClientSession(r, w) as sess,
        ):
            await sess.initialize()
            ja = _parse_mcp(await sess.call_tool("chat_join", {"seat": "A", "channel_id": "lobby", "display_name": "SeatA"}))
            jb = _parse_mcp(await sess.call_tool("chat_join", {"seat": "B", "channel_id": "lobby", "display_name": "SeatB"}))
            ba, bb = ja["binding"], jb["binding"]

            assert _put_free_discussion(base_url, "lobby", True, admin_tok).status_code == 200

            # 发一条公开群聊
            s1 = _parse_mcp(await sess.call_tool("chat_send", {"binding": ba, "channel_id": "lobby", "content": "公开消息1"}))
            s2 = _parse_mcp(await sess.call_tool("chat_send", {"binding": bb, "channel_id": "lobby", "content": "公开消息2"}))

            # 发起双人独立讨论，A 先提交 PRIVATE 独立意见（B 未交，不应泄露）
            send_resp = httpx.post(
                f"{base_url}/api/v1/chat/channels/lobby/send",
                headers={"Authorization": f"Bearer {admin_tok}"},
                json={"text": "独立方案讨论", "mode": "discuss", "target_seats": ["A", "B"]},
                timeout=3.0,
            )
            assert send_resp.status_code == 200
            # A 先消耗掉可能排队的消息再领任务
            tk_a = _parse_mcp(await sess.call_tool("chat_wait", {"binding": ba, "channel_id": "lobby", "wait_seconds": 1}))
            while tk_a.get("action") == "MESSAGE":
                tk_a = _parse_mcp(
                    await sess.call_tool(
                        "chat_wait",
                        {"binding": ba, "channel_id": "lobby", "wait_seconds": 1, "ack_seq": tk_a["seq"]},
                    )
                )
            assert tk_a["action"] == "TASK"
            _parse_mcp(
                await sess.call_tool(
                    "chat_send",
                    {
                        "binding": ba,
                        "channel_id": "lobby",
                        "thread_id": tk_a["thread_id"],
                        "task_id": tk_a["task_id"],
                        "content": "绝密独立意见内容",
                        "msg_type": "OPINION",
                    },
                )
            )

            # after_seq<=0 取最新页，严格按 seq 升序，且不泄露 PRIVATE 意见与 meta
            hist_latest = _parse_mcp(await sess.call_tool("chat_history", {"channel_id": "lobby", "after_seq": 0, "limit": 50}))
            assert hist_latest["ok"] is True
            assert hist_latest["channel_id"] == "lobby"
            assert hist_latest["free_discussion"] is True
            assert hist_latest["free_discussion_used"] == 2
            assert hist_latest["free_discussion_limit"] == FREE_DISCUSSION_MAX_BROADCASTS
            seqs = [m["seq"] for m in hist_latest["messages"]]
            assert seqs == sorted(seqs)
            contents = [m["content"] for m in hist_latest["messages"]]
            assert "公开消息1" in contents and "公开消息2" in contents
            assert "绝密独立意见内容" not in contents
            for item in hist_latest["messages"]:
                assert set(item.keys()) == {"seq", "thread_id", "from", "seat", "type", "content", "created_at"}

            # after_seq<=0 + 小 limit 返回最新 N 条（升序）
            hist_tail = _parse_mcp(await sess.call_tool("chat_history", {"channel_id": "lobby", "after_seq": 0, "limit": 2}))
            assert len(hist_tail["messages"]) == 2
            assert [m["seq"] for m in hist_tail["messages"]] == seqs[-2:]

            # after_seq>0 增量升序返回
            hist_inc = _parse_mcp(
                await sess.call_tool("chat_history", {"channel_id": "lobby", "after_seq": s1["seq"], "limit": 50})
            )
            inc_seqs = [m["seq"] for m in hist_inc["messages"]]
            assert inc_seqs == sorted(inc_seqs)
            assert all(seq > s1["seq"] for seq in inc_seqs)
            assert s2["seq"] in inc_seqs
            assert "绝密独立意见内容" not in [m["content"] for m in hist_inc["messages"]]

            # 不存在的频道返回 ok=False
            missing = _parse_mcp(await sess.call_tool("chat_history", {"channel_id": "no-such-channel"}))
            assert missing["ok"] is False and missing["error"]["code"] == "ROOM_NOT_FOUND"

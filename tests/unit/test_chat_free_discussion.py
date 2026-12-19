"""常驻聊天室自由讨论模式测试：频道开关/鉴权/隔离、公开 CHAT 互投、独立 ACK、定向与任务排除、防无限互回。"""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import httpx
import pytest
import uvicorn

from ai_meeting.api.app import create_app
from ai_meeting.application.chatroom import FREE_DISCUSSION_MAX_BROADCASTS, ChatRoomService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.storage.database import Database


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
    await svc.submit_reply(channel_id="c1", binding=ba, content="独白不耗配额", msg_type="CHAT")

    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="SeatB")
    bb = jb["binding"]

    # 用户发一次群聊，重置配额
    u1 = await svc.user_send(channel_id="c1", text="开始自由讨论", mode="chat")
    assert (await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1))["seq"] == u1["seq"]
    assert (await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, ack_seq=u1["seq"]))["action"] == "WAIT"
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["seq"] == u1["seq"]
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=u1["seq"]))["action"] == "WAIT"

    # 连续交替发送 12 条公开 CHAT 均应互投成功
    for idx in range(FREE_DISCUSSION_MAX_BROADCASTS):
        sender_b, receiver_b, sender_seat = (ba, bb, "A") if idx % 2 == 0 else (bb, ba, "B")
        sent = await svc.submit_reply(channel_id="c1", binding=sender_b, content=f"互投-{idx + 1}", msg_type="CHAT")
        got = await svc.wait_next(channel_id="c1", binding=receiver_b, wait_seconds=1)
        assert got["action"] == "MESSAGE" and got["seq"] == sent["seq"] and got["from"] == sender_seat
        assert (await svc.wait_next(channel_id="c1", binding=receiver_b, wait_seconds=1, ack_seq=sent["seq"]))["action"] == "WAIT"

    # 第 13 条公开 CHAT 仍写入时间线，但不再触发广播（防无限互回）
    over = await svc.submit_reply(channel_id="c1", binding=ba, content="第13条不广播", msg_type="CHAT")
    assert over["ok"] is True
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "WAIT"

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
    got_resumed = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got_resumed["action"] == "MESSAGE" and got_resumed["seq"] == resumed["seq"] and got_resumed["from"] == "A"

"""v2.0 常驻多 AI 协作聊天室测试：意图解析、防剧透独立阶段、多任务复用待命心跳与 MCP 工具契约。"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ai_meeting.api.app import create_app
from ai_meeting.application.chatroom import ChatRoomService, parse_user_intent
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.database import Database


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


def test_parse_user_intent_rules() -> None:
    online = ["A", "B", "C"]

    r1 = parse_user_intent("你们审核一下 src/auth.py 代码", online)
    assert r1.kind == "REVIEW"
    assert r1.target_path == "src/auth.py"
    assert r1.participants == ["A", "B", "C"]

    r2 = parse_user_intent("A 席位你作为主持人商量一个缓存方案出来", online)
    assert r2.kind == "DISCUSS"
    assert r2.host_seat == "A"
    assert r2.participants == ["A", "B", "C"]

    r3 = parse_user_intent("@B 这里并发翻倍怎么改？", online)
    assert r3.kind == "QA"
    assert r3.participants == ["B"]

    r4 = parse_user_intent("随便聊聊", online, explicit_mode="discuss", explicit_host="C")
    assert r4.kind == "DISCUSS"
    assert r4.host_seat == "C"


@pytest.mark.asyncio
async def test_chatroom_full_lifecycle_privacy_and_persistent_heartbeat(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    svc = ChatRoomService(db=db, config=cfg, clock=FakeClock())

    # 3 个 AI 连入一次
    ja = await svc.join_channel(seat="A", display_name="Antigravity", role_hint="主持")
    jb = await svc.join_channel(seat="B", display_name="Trae CN", role_hint="架构")
    jc = await svc.join_channel(seat="C", display_name="Kiro", role_hint="业务")
    ba, bb, bc = ja["binding"], jb["binding"], jc["binding"]

    # 1. 无任务时心跳返回超精简 WAIT
    idle = await svc.wait_next(binding=ba, wait_seconds=1)
    assert idle["action"] == "WAIT"
    assert idle["n"] == 1
    assert idle["w"] >= 1
    assert len(json.dumps(idle, ensure_ascii=False).encode("utf-8")) < 220

    # 2. 用户派活：「你们审核一下 app/login.py 代码」-> 进入 INDEPENDENT
    s1 = await svc.user_send(text="你们审核一下 app/login.py 代码", mode="review")
    th1 = s1["thread"]["thread_id"]
    assert s1["thread"]["kind"] == "REVIEW"
    assert s1["thread"]["phase"] == "INDEPENDENT"

    # A 先提交独立审查意见（必须先为 PRIVATE，管理端只看到占位，不剧透给 B/C）
    ta = await svc.wait_next(binding=ba, wait_seconds=1)
    assert ta["action"] == "TASK" and ta["phase"] == "INDEPENDENT"
    await svc.submit_reply(binding=ba, thread_id=th1, content="A保密发现：密码未加盐", msg_type="REVIEW_FINDING")
    st_mid = svc.get_channel_state()
    assert all("A保密发现" not in m["content"] for m in st_mid["messages"])

    # B、C 交齐后自动统一揭晓并进入 DISCUSSION
    tb = await svc.wait_next(binding=bb, wait_seconds=1)
    tc = await svc.wait_next(binding=bc, wait_seconds=1)
    assert tb["phase"] == "INDEPENDENT" and tc["phase"] == "INDEPENDENT"
    await svc.submit_reply(binding=bb, thread_id=th1, content="B发现：缺少限流", msg_type="REVIEW_FINDING")
    r_reveal = await svc.submit_reply(binding=bc, thread_id=th1, content="C发现：提示语不友好", msg_type="REVIEW_FINDING")
    assert r_reveal["thread_phase"] == "DISCUSSION"
    retry = await svc.submit_reply(
        binding=bc, thread_id=th1, task_id=tc["task_id"], content="C发现：提示语不友好", msg_type="REVIEW_FINDING"
    )
    assert retry == r_reveal
    with pytest.raises(MeetingError):
        await svc.submit_reply(binding=bc, thread_id=th1, task_id=tc["task_id"], content="修改后重试")
    with pytest.raises(MeetingError):
        await svc.thread_followup(thread_id=th1, text="不能抢占当前讨论")

    st_pub = svc.get_channel_state()
    assert any("A保密发现" in m["content"] for m in st_pub["messages"])

    # 三方交叉评议
    for b, txt in ((bb, "优先修加盐"), (bc, "三项一起列清单"), (ba, "认同加盐和限流")):
        t = await svc.wait_next(binding=b, wait_seconds=1)
        assert t["phase"] == "DISCUSSION"
        discussion = await svc.submit_reply(binding=b, thread_id=th1, task_id=t["task_id"], content=txt)

    assert discussion["thread_phase"] == "SYNTHESIZING"
    assert await svc.submit_reply(binding=ba, thread_id=th1, task_id=t["task_id"], content=txt) == discussion
    with pytest.raises(MeetingError):
        await svc.submit_reply(binding=bb, thread_id=th1, msg_type="CONCLUSION", content="越权总结")

    # 主持人 A 总结最终结论 -> 线程 DONE，但所有 AI 仍在线不退出
    syn = await svc.wait_next(binding=ba, wait_seconds=1)
    assert syn["phase"] == "SYNTHESIZING"
    done_res = await svc.submit_reply(binding=ba, thread_id=th1, content="## 审查结论\n1. 密码加盐\n2. 增加限流", msg_type="CONCLUSION")
    assert done_res["thread_done"] is True

    # 3. 同一批在线 AI 直接承接第二件事：「B 席位你作为主持人商量一个缓存方案出来」
    s2 = await svc.user_send(text="B 席位你作为主持人商量一个缓存方案出来", mode="discuss")
    assert s2["thread"]["kind"] == "DISCUSS"
    assert s2["thread"]["host_seat"] == "B"
    assert set(s2["thread"]["participants"]) == {"A", "B", "C"}
    assert len(svc.get_channel_state()["members"]) == 3


@pytest.mark.asyncio
async def test_unrelated_notifications_share_wait_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    binding = (await svc.join_channel(seat="A"))["binding"]
    ticks = iter([0.0, 0.0, 1.0, 2.0])
    monkeypatch.setattr("ai_meeting.application.chatroom.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    notify = AsyncMock(side_effect=[True, True, False])
    monkeypatch.setattr(svc.notifier, "wait_for_change", notify)

    idle = await svc.wait_next(binding=binding, wait_seconds=5)
    assert [call.kwargs["timeout"] for call in notify.await_args_list] == [5, 4, 3]
    assert idle["action"] == "WAIT" and idle["n"] == 1


@pytest.mark.asyncio
async def test_chatroom_mcp_tools_end_to_end(tmp_path: Path) -> None:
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

        async with (
            streamable_http_client(f"{base_url}/mcp") as (r, w),
            ClientSession(r, w) as sess,
        ):
            await sess.initialize()
            joined = _parse(await sess.call_tool("chat_join", {"seat": "A", "display_name": "TestAI"}))
            assert joined["ok"] is True
            ba = joined["binding"]

            st = _parse(await sess.call_tool("chat_status", {}))
            assert st["online_members"][0]["seat"] == "A"

            invalid = _parse(await sess.call_tool("chat_wait", {"binding": ba, "hold_seconds": 601}))
            assert invalid["error"]["code"] == "INVALID_PAYLOAD"
            idle = _parse(await sess.call_tool("chat_wait", {"binding": ba, "wait_seconds": 1, "hold_seconds": 3}))
            assert idle["action"] == "WAIT" and idle["n"] == 2

            # 用户从管理 API 提问
            resp = httpx.post(
                f"{base_url}/api/v1/chat/channels/lobby/send",
                headers={"Authorization": f"Bearer {admin_tok}"},
                json={"text": "@A 简单问候一下", "mode": "qa"},
                timeout=3.0,
            )
            assert resp.status_code == 200
            tid = resp.json()["thread"]["thread_id"]

            # AI 通过 chat_wait 拿到任务并用 chat_send 回复
            tk = _parse(await sess.call_tool("chat_wait", {"binding": ba, "wait_seconds": 1, "hold_seconds": 60}))
            assert tk["action"] == "TASK"
            assert tk["thread_id"] == tid

            sent = _parse(await sess.call_tool("chat_send", {"binding": ba, "thread_id": tid, "task_id": tk["task_id"], "content": "你好！我在线待命。"}))
            assert sent["thread_done"] is True

            left = _parse(await sess.call_tool("chat_leave", {"binding": ba}))
            assert left["left"] is True
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_chatroom_multi_channel_numbering_neutral_seats_and_topic_prompt(tmp_path: Path) -> None:
    """支持多开聊天室自动编号 +1、主题默认「聊天室 {编号}」、上线提示词开头体现主题且席位不绑定工具名。"""

    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    svc = ChatRoomService(db=db, config=cfg, clock=FakeClock())

    # 1. 不填主题 -> 101 / 「聊天室 101」
    c1 = (await svc.create_channel())["channel"]
    assert c1["channel_id"] == "101"
    assert c1["name"] == "聊天室 101"

    # 2. 填主题 -> 102 / 自定义主题
    c2 = (await svc.create_channel(topic="登录接口重构评审"))["channel"]
    assert c2["channel_id"] == "102"
    assert c2["name"] == "登录接口重构评审"

    st2 = svc.get_channel_state(channel_id="102")
    assert st2["channel"]["name"] == "登录接口重构评审"
    guides = st2["join_guides"]
    assert len(guides) == 4
    first_prompt = guides[0]["prompt"]
    assert first_prompt.startswith("主题：登录接口重构评审（聊天室 102）。")
    assert "channel_id=102" in first_prompt
    for g in guides:
        for tool_name in ("Antigravity", "Trae", "Kiro"):
            assert tool_name not in g["display_name"]
            assert tool_name not in g["prompt"]

    # 3. 两个聊天室互不串消息、默认主聊天室不可删
    await svc.join_channel(channel_id="101", seat="A", display_name="A 席")
    await svc.join_channel(channel_id="102", seat="A", display_name="A 席")
    assert len(svc.get_channel_state(channel_id="101")["members"]) == 1
    assert len(svc.get_channel_state(channel_id="102")["members"]) == 1

    with pytest.raises(MeetingError):
        await svc.delete_channel(channel_id="lobby")
    assert (await svc.delete_channel(channel_id="101"))["deleted"] is True
    assert all(c["channel_id"] != "101" for c in svc.list_channels())

@pytest.mark.asyncio
async def test_followup_targets_replay_and_offline_seats(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    clock = FakeClock()
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=clock)
    a = await svc.join_channel(seat="A", display_name="Alice")
    b = await svc.join_channel(seat="B", display_name="Bob")
    with pytest.raises(MeetingError):
        await svc.user_send(text="审查", mode="review", host_seat="C")
    initial = await svc.user_send(text="审查", mode="review", target_seats=["a", " A "])
    tid = initial["thread"]["thread_id"]
    task = await svc.wait_next(binding=a["binding"], wait_seconds=1)
    args = dict(binding=a["binding"], thread_id=tid, task_id=task["task_id"], msg_type="REVIEW_FINDING", content="结果")
    with pytest.raises(MeetingError):
        await svc.thread_followup(thread_id=tid, text="提前追问")
    receipt = await svc.submit_reply(**args)
    assert receipt["thread_done"]
    await svc.thread_followup(thread_id=tid, text="补充", target_seats=[" b ", "B"])
    assert await svc.submit_reply(**args) == receipt
    thread = svc.get_channel_state()["threads"][0]
    assert thread["participants"] == ["B"] and thread["host_seat"] == "B"
    assert len(thread["tasks"]) == 1 and not thread["summary_md"]
    await svc.remove_member(member_id=b["member_id"])
    assert svc.get_channel_state()["threads"][0]["offline_pending"] == ["B"]
    clock.advance(hours=1)
    with pytest.raises(MeetingError):
        await svc.user_send(text="不应派给过期席位", target_seats=["A"])


@pytest.mark.asyncio
async def test_latest_chat_page_and_read_only_status(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    before = svc.list_channels()
    with pytest.raises(MeetingError):
        svc.get_public_status("missing")
    assert svc.list_channels() == before
    member = await svc.join_channel(seat="A", display_name="Alice")
    for i in range(251):
        await svc.submit_reply(binding=member["binding"], content=str(i))
    page = svc.get_channel_state(after_seq=-1, limit=250)["messages"]
    assert [m["content"] for m in page] == [str(i) for i in range(1, 251)]
    assert svc.get_channel_state(after_seq=page[-2]["seq"])["messages"] == page[-1:]


@pytest.mark.asyncio
async def test_free_chat_and_seat_delivery(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = (await svc.join_channel(seat="A"))["binding"]
    b = (await svc.join_channel(seat="B"))["binding"]
    broadcast = await svc.user_send(text="讨论交叉审核")
    assert broadcast["thread"] is None and broadcast["notified"] == ["A", "B"]
    assert (await svc.wait_next(binding=a))["seq"] == broadcast["seq"]
    assert (await svc.wait_next(binding=b))["seq"] == broadcast["seq"]
    assert (await svc.wait_next(binding=a, ack_seq=broadcast["seq"], wait_seconds=1))["action"] == "WAIT"
    offline_mention = await svc.user_send(text="@Z 单独找离线席位", mode="chat")
    assert offline_mention["thread"] is None and offline_mention["notified"] == []
    chat = await svc.user_send(text="@b 讨论审核", mode="auto")
    assert chat["notified"] == ["B"] and chat["thread"] is None
    assert not svc.get_channel_state()["threads"]
    assert (await svc.wait_next(binding=b, ack_seq=broadcast["seq"]))["seq"] == chat["seq"]
    note = await svc.contact_seat(binding=a, to_seat="B", content="补充背景")
    msg = await svc.wait_next(binding=b, ack_seq=chat["seq"])
    assert msg["seq"] == note["seq"] and msg["from"] == "A"
    with pytest.raises(MeetingError):
        await svc.contact_seat(binding=a, to_seat="A", content="循环")
    with pytest.raises(MeetingError):
        await svc.contact_seat(binding=a, to_seat="C", content="离线")
    await svc.user_send(text="@A 分析", mode="qa")
    parent = await svc.wait_next(binding=a)
    job = await svc.contact_seat(binding=a, to_seat="B", content="核查", delegate=True)
    with pytest.raises(MeetingError):
        await svc.contact_seat(binding=b, to_seat="A", content="回派", delegate=True)
    # 即使未确认刚收到的提醒，也能领取后续任务。
    task = await svc.wait_next(binding=b)
    assert task["kind"] == "DELEGATE" and task["thread_id"] == job["thread_id"]
    args = dict(binding=b, thread_id=job["thread_id"], task_id=task["task_id"], content="核查完毕")
    receipt = await svc.submit_reply(**args)
    assert receipt["thread_done"] and await svc.submit_reply(**args) == receipt
    result = await svc.wait_next(binding=a, skip_task_id=parent["task_id"])
    assert result["type"] == "RESULT" and result["content"] == "核查完毕"
    a = (await svc.join_channel(seat="A"))["binding"]
    assert await svc.wait_next(binding=a) == result
    assert (await svc.wait_next(binding=a, ack_seq=result["seq"]))["task_id"] == parent["task_id"]


@pytest.mark.asyncio
async def test_optional_cross_review(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = (await svc.join_channel(seat="A"))["binding"]
    b = (await svc.join_channel(seat="B"))["binding"]
    assert parse_user_intent("@a 审核", ["A", "B"], explicit_mode="review").participants == ["A"]
    await svc.user_send(text="方案", mode="discuss", cross_review=False, host_seat="A")
    for binding in (a, b):
        task = await svc.wait_next(binding=binding)
        await svc.submit_reply(
            binding=binding, thread_id=task["thread_id"], task_id=task["task_id"], content="建议",
        )
    assert (await svc.wait_next(binding=a))["phase"] == "SYNTHESIZING"


@pytest.mark.asyncio
async def test_redelivered_flag_and_result_delivery_once(tmp_path: Path) -> None:
    """验证 TASK 的 redelivered 标记、同参重交幂等、委派结果只投递一次及完成后不再领取。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    clk = FakeClock()
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=clk)
    a = (await svc.join_channel(seat="A"))["binding"]
    b = (await svc.join_channel(seat="B"))["binding"]

    job = await svc.contact_seat(binding=a, to_seat="B", content="核查", delegate=True)

    # 首次领取：redelivered=False
    first = await svc.wait_next(binding=b, wait_seconds=1)
    assert first["action"] == "TASK"
    assert first["redelivered"] is False

    # 租约内同一会话不重复领取
    again = await svc.wait_next(binding=b, wait_seconds=1)
    assert again["action"] == "WAIT"

    # 同席重连释放旧租约，立即恢复领取且标记重投
    b2 = (await svc.join_channel(seat="B"))["binding"]
    recovered = await svc.wait_next(binding=b2, wait_seconds=1)
    assert recovered["action"] == "TASK"
    assert recovered["task_id"] == first["task_id"]
    assert recovered["redelivered"] is True

    # 重连后租约内仍不重复领取，推进时钟超过租期后可重投
    assert (await svc.wait_next(binding=b2, wait_seconds=1))["action"] == "WAIT"
    clk.advance(seconds=svc.task_lease_seconds + 1)
    expired = await svc.wait_next(binding=b2, wait_seconds=1)
    assert expired["action"] == "TASK"
    assert expired["task_id"] == first["task_id"]
    assert expired["redelivered"] is True

    # 同参重交返回原回执
    args = dict(binding=b2, thread_id=job["thread_id"], task_id=first["task_id"], content="核查完毕")
    receipt = await svc.submit_reply(**args)
    assert receipt["thread_done"] is True
    assert await svc.submit_reply(**args) == receipt

    # 委派人只收到一次 RESULT，确认后不再投递
    result = await svc.wait_next(binding=a, wait_seconds=1)
    assert result["action"] == "MESSAGE" and result["type"] == "RESULT"
    assert result["content"] == "核查完毕"
    assert (await svc.wait_next(binding=a, ack_seq=result["seq"], wait_seconds=1))["action"] == "WAIT"
    assert (await svc.wait_next(binding=a, wait_seconds=1))["action"] == "WAIT"

    # 幂等重交不会产生第二条 RESULT
    assert await svc.submit_reply(**args) == receipt
    assert (await svc.wait_next(binding=a, wait_seconds=1))["action"] == "WAIT"

    # 完成后受委派人不再重复领取该任务
    assert (await svc.wait_next(binding=b2, wait_seconds=1))["action"] == "WAIT"


@pytest.mark.asyncio
async def test_task_payload_dedup_and_compact_hints(tmp_path: Path) -> None:
    """验证 TASK 消除 topic/prompt/context 三重重复，保留必要上下文、重投、ACK 与回执语义。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    clk = FakeClock()
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=clk)
    a = (await svc.join_channel(seat="A"))["binding"]
    b = (await svc.join_channel(seat="B"))["binding"]

    wait_resp = await svc.wait_next(binding=a, wait_seconds=1)
    assert set(("ok", "action", "w", "n", "hint")).issubset(wait_resp)
    assert f"wait_seconds={wait_resp['w']}" in wait_resp["hint"]

    await svc.contact_seat(binding=a, to_seat="B", content="轻量提醒")
    msg = await svc.wait_next(binding=b, wait_seconds=1)
    assert msg["action"] == "MESSAGE" and f"ack_seq={msg['seq']}" in msg["hint"]
    assert (await svc.wait_next(binding=b, ack_seq=msg["seq"], wait_seconds=1))["action"] == "WAIT"

    long_topic = "核查常驻聊天室多轮委派与任务负载中的冗余字段，保留重投、ACK 与幂等回执语义。" * 3
    job = await svc.contact_seat(binding=a, to_seat="B", content=long_topic, delegate=True)
    task = await svc.wait_next(binding=b, wait_seconds=1)
    assert task["action"] == "TASK" and task["topic"] == long_topic
    assert task["redelivered"] is False
    assert long_topic not in task["prompt"]
    assert all(m["text"] != long_topic and m["type"] != "TASK_DISPATCH" for m in task["context"])
    assert task["task_id"] in task["reply_instruction"] and task["thread_id"] in task["reply_instruction"]
    assert "无默认截止" in task["prompt"] and "topic" in task["prompt"]

    # 租约内不重复领取；推进 FakeClock 超过租期后重投同 task_id 且 redelivered=True
    assert (await svc.wait_next(binding=b, wait_seconds=1))["action"] == "WAIT"
    clk.advance(seconds=svc.task_lease_seconds + 1)
    retry_task = await svc.wait_next(binding=b, wait_seconds=1)
    assert retry_task["task_id"] == task["task_id"] and retry_task["redelivered"] is True

    rec = await svc.submit_reply(binding=b, thread_id=job["thread_id"], task_id=task["task_id"], content="首轮结果")
    assert rec["thread_done"] is True and "chat_wait" in rec["next_step"]
    res_msg = await svc.wait_next(binding=a, wait_seconds=1)
    assert res_msg["type"] == "RESULT" and res_msg["content"] == "首轮结果"
    await svc.wait_next(binding=a, ack_seq=res_msg["seq"], wait_seconds=1)

    # 追问：新追问正文仅出现在 context，不重复进 prompt；保留前轮结果供重连后追问
    followup = "补充核对：若连续追问两次该如何展示？"
    await svc.thread_followup(thread_id=job["thread_id"], text=followup)
    fu_task = await svc.wait_next(binding=b, wait_seconds=1)
    assert followup not in fu_task["prompt"]
    assert sum(1 for m in fu_task["context"] if m["text"] == followup) == 1
    assert any(m["type"] == "RESULT" and m["text"] == "首轮结果" for m in fu_task["context"])
    assert long_topic not in json.dumps(fu_task["context"], ensure_ascii=False)
    await svc.submit_reply(binding=b, thread_id=job["thread_id"], task_id=fu_task["task_id"], content="已补充")
    res_msg2 = await svc.wait_next(binding=a, wait_seconds=1)
    assert res_msg2["type"] == "RESULT" and res_msg2["content"] == "已补充"
    assert (await svc.wait_next(binding=a, ack_seq=res_msg2["seq"], wait_seconds=1))["action"] == "WAIT"

    # 审查三阶段：topic 均不重复进 prompt 或 context，他人意见完整保留
    review_topic = "独立审查长轮询与增量裁剪逻辑并输出清单。" * 2
    await svc.user_send(text=review_topic, mode="review", target_seats=["A", "B"])
    ra = await svc.wait_next(binding=a, wait_seconds=1)
    rb = await svc.wait_next(binding=b, wait_seconds=1)
    assert review_topic not in ra["prompt"] and all(m["text"] != review_topic for m in ra["context"])
    await svc.submit_reply(binding=a, thread_id=ra["thread_id"], task_id=ra["task_id"], msg_type="REVIEW_FINDING", content="发现A")
    await svc.submit_reply(binding=b, thread_id=rb["thread_id"], task_id=rb["task_id"], msg_type="REVIEW_FINDING", content="发现B")
    da = await svc.wait_next(binding=a, wait_seconds=1)
    assert da["phase"] == "DISCUSSION" and review_topic not in da["prompt"]
    assert any(m["text"] == "发现B" for m in da["context"])
    assert any(m["text"] == "(本人已提交)" for m in da["context"])
    assert all(m["type"] != "TASK_DISPATCH" and m["text"] != review_topic for m in da["context"])


@pytest.mark.asyncio
async def test_repeated_topic_followup_survives_context_window(tmp_path: Path) -> None:
    """原题同文追问即使在长线程中也必须可见。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    binding = (await svc.join_channel(seat="A"))["binding"]
    topic = "重新核对上次结果"
    tid = (await svc.user_send(text=topic, mode="qa"))["thread"]["thread_id"]
    for i in range(9):
        task = await svc.wait_next(binding=binding, wait_seconds=1)
        if i:
            assert task["context"][-1]["text"] == topic
        await svc.submit_reply(binding=binding, thread_id=tid, task_id=task["task_id"], content=f"核对 {i}")
        await svc.thread_followup(thread_id=tid, text=topic)


@pytest.mark.asyncio
async def test_join_channel_auto_assigns_seats_atomically(tmp_path: Path) -> None:
    """未传 seat 时按 A→Z 顺延分配空席，离席后可复用空位，并发调用不撞席，满 26 席报冲突。"""
    import asyncio
    import string
    from ai_meeting.domain.enums import ErrorCode
    from ai_meeting.domain.errors import MeetingError

    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())

    first = await svc.join_channel(channel_id="103", display_name="Client1")
    second = await svc.join_channel(channel_id="103", seat="   ", display_name="Client2")
    assert first["seat"] == "A"
    assert second["seat"] == "B"

    st = svc.get_channel_state(channel_id="103")
    assert "不传 seat" in st["default_join_prompt"]
    assert "侧重" not in st["default_join_prompt"]
    assert "A 席" not in st["default_join_prompt"]

    # A 席离开后，下次自动分配应补回 A 席；再下次顺延到 C 席
    await svc.leave_channel(channel_id="103", binding=first["binding"])
    refill = await svc.join_channel(channel_id="103")
    third = await svc.join_channel(channel_id="103")
    assert refill["seat"] == "A" and refill["display_name"] == "A席"
    assert third["seat"] == "C" and third["display_name"] == "C席"

    # 并发无 seat 加入应分配互不冲突的连续席位
    concurrent = await asyncio.gather(
        *(svc.join_channel(channel_id="103", display_name=f"P{i}") for i in range(4))
    )
    assert sorted(r["seat"] for r in concurrent) == ["D", "E", "F", "G"]

    # 填满剩余 A–Z 席位后，继续缺省加入应返回 REQUEST_CONFLICT
    for _ in range(len(string.ascii_uppercase) - 7):
        await svc.join_channel(channel_id="103")
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="103")
    assert exc.value.code == ErrorCode.REQUEST_CONFLICT


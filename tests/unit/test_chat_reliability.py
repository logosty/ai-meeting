"""常驻聊天室可靠性专项隔离测试：MESSAGE 未 ACK 重投/防越权 ACK、TASK 租约防双领与释放、重启恢复及过期派单策略。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.database import Database


def _make_service(tmp_path: Path) -> tuple[ChatRoomService, Database, AppConfig, FakeClock]:
    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    clk = FakeClock()
    svc = ChatRoomService(db=db, config=cfg, clock=clk)
    return svc, db, cfg, clk


@pytest.mark.asyncio
async def test_message_retry_same_session_and_no_starvation(tmp_path: Path) -> None:
    svc, db, cfg, clk = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="Host")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="Worker")
    ba, bb = ja["binding"], jb["binding"]

    s1 = await svc.contact_seat(binding=ba, to_seat="B", content="m1", channel_id="c1")
    s2 = await svc.contact_seat(binding=ba, to_seat="B", content="m2", channel_id="c1")

    # 首次领取 m1；冷却期内未 ACK 再调，不饿死 m2
    r1 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert r1["action"] == "MESSAGE" and r1["seq"] == s1["seq"] and r1["redelivered"] is False
    r2 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert r2["action"] == "MESSAGE" and r2["seq"] == s2["seq"] and r2["redelivered"] is False

    # 冷却期内不重复刷屏，也不阻塞后续 TASK
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "WAIT"
    job = await svc.contact_seat(binding=ba, to_seat="B", content="t1", channel_id="c1", delegate=True)
    tk = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert tk["action"] == "TASK" and tk["thread_id"] == job["thread_id"]
    await svc.submit_reply(channel_id="c1", binding=bb, thread_id=job["thread_id"], task_id=tk["task_id"], content="done")

    # 过重投窗口后未 ACK 的 m1 同会话自动重投，标记 redelivered=True
    clk.advance(svc.message_retry_seconds + 1)
    retry1 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert retry1["action"] == "MESSAGE" and retry1["seq"] == s1["seq"] and retry1["redelivered"] is True

    # ACK m1 后只剩 m2（同会话可重投），再 ACK m2 后回 WAIT
    retry2 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=s1["seq"])
    assert retry2["action"] == "MESSAGE" and retry2["seq"] == s2["seq"] and retry2["redelivered"] is True
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=s2["seq"]))["action"] == "WAIT"

    # 重启后（新服务实例复用同 DB）未 ACK 的 m3 立即可重投且不丢单
    s3 = await svc.contact_seat(binding=ba, to_seat="B", content="m3", channel_id="c1")
    first3 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert first3["seq"] == s3["seq"] and first3["redelivered"] is False
    svc_restarted = ChatRoomService(db=db, config=cfg, clock=clk)
    re3 = await svc_restarted.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert re3["action"] == "MESSAGE" and re3["seq"] == s3["seq"] and re3["redelivered"] is False


@pytest.mark.asyncio
async def test_ack_authorization_isolation(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1")
    jb = await svc.join_channel(seat="B", channel_id="c1")
    jc = await svc.join_channel(seat="C", channel_id="c2")
    ba, bb, bc = ja["binding"], jb["binding"], jc["binding"]

    msg_b = await svc.contact_seat(binding=ba, to_seat="B", content="仅给B", channel_id="c1")
    # A 越权 ACK B 的消息、布尔值/负数/其他频道 seq 均应被忽略，B 仍可收到
    for bad_ack in (msg_b["seq"], 0, -1, False, True, 99999):
        await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, ack_seq=bad_ack)  # type: ignore[arg-type]
    await svc.wait_next(channel_id="c2", binding=bc, wait_seconds=1, ack_seq=msg_b["seq"])

    got_b = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got_b["action"] == "MESSAGE" and got_b["seq"] == msg_b["seq"]


@pytest.mark.asyncio
async def test_task_lease_prevents_concurrent_double_claim_and_releases(tmp_path: Path) -> None:
    svc, db, cfg, clk = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1")
    jb = await svc.join_channel(seat="B", channel_id="c1")
    ba, bb = ja["binding"], jb["binding"]

    # 1. 同席并发仅 1 路领到任务
    job = await svc.contact_seat(binding=ba, to_seat="B", content="核查并发", delegate=True, channel_id="c1")
    r1, r2 = await asyncio.gather(
        svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1),
        svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1),
    )
    actions = sorted((r1["action"], r2["action"]))
    assert actions == ["TASK", "WAIT"]
    task = r1 if r1["action"] == "TASK" else r2
    assert task["redelivered"] is False

    # 2. 租约期内未提交不双领
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1))["action"] == "WAIT"

    # 3. 租约过期自动可重领（redelivered=True）；skip_task_id 仍生效不误重投
    clk.advance(svc.task_lease_seconds + 1)
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, skip_task_id=task["task_id"]))["action"] == "WAIT"
    reclaimed = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert reclaimed["action"] == "TASK" and reclaimed["task_id"] == task["task_id"] and reclaimed["redelivered"] is True

    # 4. 同席重连立刻释放旧会话租约，新会话无需等租约过期
    jb2 = await svc.join_channel(seat="B", channel_id="c1", display_name="Worker-2")
    bb2 = jb2["binding"]
    rejoined = await svc.wait_next(channel_id="c1", binding=bb2, wait_seconds=1)
    assert rejoined["action"] == "TASK" and rejoined["task_id"] == task["task_id"] and rejoined["redelivered"] is True

    # 5. 提交后释放租约，不再出现
    await svc.submit_reply(channel_id="c1", binding=bb2, thread_id=job["thread_id"], task_id=task["task_id"], content="完成")
    assert (await svc.wait_next(channel_id="c1", binding=bb2, wait_seconds=1))["action"] == "WAIT"

    # 6. 取消释放租约 & 重启后内存租约清空不卡死
    job2 = await svc.contact_seat(binding=ba, to_seat="B", content="将被取消", delegate=True, channel_id="c1")
    tk2 = await svc.wait_next(channel_id="c1", binding=bb2, wait_seconds=1)
    assert tk2["task_id"] in svc._task_leases
    await svc.cancel_thread(thread_id=job2["thread_id"])
    assert tk2["task_id"] not in svc._task_leases

    job3 = await svc.contact_seat(binding=ba, to_seat="B", content="模拟重启", delegate=True, channel_id="c1")
    tk3 = await svc.wait_next(channel_id="c1", binding=bb2, wait_seconds=1)
    svc_restarted = ChatRoomService(db=db, config=cfg, clock=clk)
    after_restart = await svc_restarted.wait_next(channel_id="c1", binding=bb2, wait_seconds=1)
    assert after_restart["action"] == "TASK" and after_restart["task_id"] == tk3["task_id"] and after_restart["redelivered"] is True
    await svc_restarted.submit_reply(channel_id="c1", binding=bb2, thread_id=job3["thread_id"], task_id=tk3["task_id"], content="重启后完成")


@pytest.mark.asyncio
async def test_parent_task_skip_and_recovery_with_delegate_result(tmp_path: Path) -> None:
    svc, _, _, clk = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1")
    jb = await svc.join_channel(seat="B", channel_id="c1")
    ba, bb = ja["binding"], jb["binding"]

    await svc.user_send(channel_id="c1", text="@A 父任务", mode="qa")
    parent = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    sub = await svc.contact_seat(binding=ba, to_seat="B", content="子核查", delegate=True, channel_id="c1")
    sub_tk = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    await svc.submit_reply(channel_id="c1", binding=bb, thread_id=sub["thread_id"], task_id=sub_tk["task_id"], content="子结果")

    # 等 RESULT 期间 skip_task_id 跳过父任务
    res_msg = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, skip_task_id=parent["task_id"])
    assert res_msg["action"] == "MESSAGE" and res_msg["type"] == "RESULT" and res_msg["content"] == "子结果"
    # 父任务租约过期后（未传 skip_task_id）自动恢复提醒交卷
    clk.advance(svc.task_lease_seconds + 1)
    recovered = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, ack_seq=res_msg["seq"])
    assert recovered["action"] == "TASK" and recovered["task_id"] == parent["task_id"] and recovered["redelivered"] is True
    rec = await svc.submit_reply(channel_id="c1", binding=ba, thread_id=parent["thread_id"], task_id=parent["task_id"], content="总回复")
    assert rec["thread_done"] is True


@pytest.mark.asyncio
async def test_stale_working_seat_excluded_from_dispatch(tmp_path: Path) -> None:
    svc, _, _, clk = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1")
    jb = await svc.join_channel(seat="B", channel_id="c1")
    ba, bb = ja["binding"], jb["binding"]

    await svc.contact_seat(binding=ba, to_seat="B", content="长任务", delegate=True, channel_id="c1")
    await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)

    # 工作中席位和派单路由使用相同心跳边界。
    clk.advance(svc._stale_threshold())
    member = next(m for m in svc.get_public_status("c1")["online_members"] if m["seat"] == "B")
    assert member["status"] == "WORKING" and member["reachable"]
    clk.advance(1)
    await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    st = svc.get_public_status("c1")
    by_seat = {m["seat"]: m["status"] for m in st["online_members"]}
    assert by_seat["A"] == "ONLINE"
    assert by_seat["B"] == "STALE"
    assert not next(m["reachable"] for m in st["online_members"] if m["seat"] == "B")

    with pytest.raises(MeetingError):
        await svc.contact_seat(binding=ba, to_seat="B", content="不应误派", channel_id="c1")
    await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert "B" in (await svc.user_send(channel_id="c1", text="已恢复", target_seats=["B"]))["notified"]


@pytest.mark.asyncio
async def test_seat_tags_include_unjoined_seat_and_pending_floor(tmp_path: Path) -> None:
    svc, _, _, clk = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1")
    jb = await svc.join_channel(seat="B", channel_id="c1")
    ba, bb = ja["binding"], jb["binding"]

    # 未上线席位 E 预打标，应在 get_channel_state()["seat_tags"] 完整返回
    await svc.set_seat_tags(channel_id="c1", seat="E", tags=["辅助执行", "额度近乎无限"])
    st = svc.get_channel_state(channel_id="c1")
    assert st["seat_tags"]["E"] == ["辅助执行", "额度近乎无限"]

    # 已确认消息后 _pending_floor 推进至频道 max_seq，避免后续每次扫描历史消息
    m1 = await svc.contact_seat(binding=ba, to_seat="B", content="已确认1", channel_id="c1")
    got = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got["seq"] == m1["seq"]
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=m1["seq"]))["action"] == "WAIT"
    assert svc._pending_floor[("c1", "B")] >= m1["seq"]

    # 新消息到达仍可正常被扫描到
    m2 = await svc.contact_seat(binding=ba, to_seat="B", content="新消息2", channel_id="c1")
    got2 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got2["action"] == "MESSAGE" and got2["seq"] == m2["seq"]

    # 父任务租约过期后 B 才返回 RESULT：A 优先收到 RESULT 且仍可正常提交父任务
    await svc.user_send(channel_id="c1", text="@A 父任务过期测试", mode="qa")
    parent = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    sub = await svc.contact_seat(binding=ba, to_seat="B", content="慢子任务", delegate=True, channel_id="c1")
    sub_tk = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=m2["seq"])
    clk.advance(svc.task_lease_seconds + 5)
    await svc.submit_reply(channel_id="c1", binding=bb, thread_id=sub["thread_id"], task_id=sub_tk["task_id"], content="迟到结果")
    # 无论是否传 skip_task_id，RESULT 都优先于父任务重投返回
    res = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, skip_task_id=parent["task_id"])
    assert res["action"] == "MESSAGE" and res["type"] == "RESULT" and res["content"] == "迟到结果"
    rec = await svc.submit_reply(channel_id="c1", binding=ba, thread_id=parent["thread_id"], task_id=parent["task_id"], content="收结果后提交")
    assert rec["thread_done"] is True

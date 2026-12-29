"""DELEGATE 交付前中途提醒拦截测试：旧提醒不拦截、派发后中途提醒及子委派 RESULT 拦截并清冷却、ACK 后可交卷、幂等重交不受影响。"""

from __future__ import annotations

from pathlib import Path

import pytest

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


@pytest.mark.asyncio
async def test_delegate_ignores_prior_reminders_and_blocks_midway_reminders(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="Host")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="Worker")
    ba, bb = ja["binding"], jb["binding"]

    # 1. 派发前的旧提醒（即使未 ACK）不应阻塞后续 DELEGATE 交卷
    old_msg = await svc.contact_seat(binding=ba, to_seat="B", content="派发前旧提醒", channel_id="c1")
    got_old = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert got_old["action"] == "MESSAGE" and got_old["seq"] == old_msg["seq"]
    # 故意不 ACK old_msg，旧消息进入重投冷却期

    job1 = await svc.contact_seat(binding=ba, to_seat="B", content="任务1", channel_id="c1", delegate=True)
    tk1 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert tk1["action"] == "TASK" and tk1["thread_id"] == job1["thread_id"]
    assert "中途提醒" in tk1["prompt"]

    # 直接交卷应成功（旧提醒在 anchor_seq 之前，不拦截）
    rec1 = await svc.submit_reply(
        channel_id="c1",
        binding=bb,
        thread_id=job1["thread_id"],
        task_id=tk1["task_id"],
        content="任务1完成",
    )
    assert rec1["ok"] is True and rec1["thread_done"] is True

    # 先清理 A 收到的 RESULT 与 B 的旧提醒
    res1 = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1, ack_seq=res1["seq"])
    await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, ack_seq=old_msg["seq"])

    # 2. 派发后的中途提醒（即使在冷却期内未 ACK）必须拦截交卷，并清理冷却让 chat_wait 立即可重取
    job2 = await svc.contact_seat(binding=ba, to_seat="B", content="任务2", channel_id="c1", delegate=True)
    tk2 = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert tk2["action"] == "TASK" and tk2["thread_id"] == job2["thread_id"]

    mid_msg = await svc.contact_seat(binding=ba, to_seat="B", content="中途补充要求：增加边界校验", channel_id="c1")
    # 模拟 B 已经拉取过一次该提醒但未 ACK（处于 60s 重投冷却期）
    first_pull = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, skip_task_id=tk2["task_id"])
    assert first_pull["action"] == "MESSAGE" and first_pull["seq"] == mid_msg["seq"]
    # 冷却期内直接 wait_next 拿不到
    assert (await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, skip_task_id=tk2["task_id"]))["action"] == "WAIT"

    # B 未 ACK 就直接交卷 -> 必须 409 拦截，且清理冷却
    with pytest.raises(MeetingError) as exc_info:
        await svc.submit_reply(
            channel_id="c1",
            binding=bb,
            thread_id=job2["thread_id"],
            task_id=tk2["task_id"],
            content="忽略提醒直接交卷",
        )
    err = exc_info.value
    assert err.code == ErrorCode.REMINDERS_PENDING
    assert err.http_status == 409
    assert err.retryable is True
    assert str(mid_msg["seq"]) in err.message
    assert "中途补充要求" in err.message
    assert tk2["task_id"] in err.recovery_action

    # 冷却已被清理，chat_wait 立即重新拿到该中途提醒
    re_pull = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, skip_task_id=tk2["task_id"])
    assert re_pull["action"] == "MESSAGE" and re_pull["seq"] == mid_msg["seq"]

    # ACK 清空后，B 重新交卷成功
    assert (
        await svc.wait_next(
            channel_id="c1",
            binding=bb,
            wait_seconds=1,
            ack_seq=mid_msg["seq"],
            skip_task_id=tk2["task_id"],
        )
    )["action"] == "WAIT"
    rec2 = await svc.submit_reply(
        channel_id="c1",
        binding=bb,
        thread_id=job2["thread_id"],
        task_id=tk2["task_id"],
        content="已按补充要求完成任务2",
    )
    assert rec2["ok"] is True and rec2["thread_done"] is True

    # 3. 交卷后又来了新提醒，幂等重交相同 task_id + content 仍直接返回原回执，不受新提醒拦截
    await svc.contact_seat(binding=ba, to_seat="B", content="交卷后的后续消息", channel_id="c1")
    idem = await svc.submit_reply(
        channel_id="c1",
        binding=bb,
        thread_id=job2["thread_id"],
        task_id=tk2["task_id"],
        content="已按补充要求完成任务2",
    )
    assert idem == rec2


@pytest.mark.asyncio
async def test_delegate_blocks_when_sub_delegate_result_unacked(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="Host")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="Mid")
    jc = await svc.join_channel(seat="C", channel_id="c1", display_name="Leaf")
    ba, bb, bc = ja["binding"], jb["binding"], jc["binding"]

    # A 委派 B，B 再子委派 C
    parent_job = await svc.contact_seat(binding=ba, to_seat="B", content="总任务", channel_id="c1", delegate=True)
    parent_tk = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert parent_tk["action"] == "TASK"

    sub_job = await svc.contact_seat(binding=bb, to_seat="C", content="子核查", channel_id="c1", delegate=True)
    sub_tk = await svc.wait_next(channel_id="c1", binding=bc, wait_seconds=1)
    assert sub_tk["action"] == "TASK"
    await svc.submit_reply(
        channel_id="c1",
        binding=bc,
        thread_id=sub_job["thread_id"],
        task_id=sub_tk["task_id"],
        content="子核查发现严重风险",
    )

    # C 已交付 RESULT 给 B，B 尚未读取并 ACK 子结果就交父任务 -> 必须拦截
    with pytest.raises(MeetingError) as exc_info:
        await svc.submit_reply(
            channel_id="c1",
            binding=bb,
            thread_id=parent_job["thread_id"],
            task_id=parent_tk["task_id"],
            content="未看子结果就交卷",
        )
    assert exc_info.value.http_status == 409
    assert "子核查发现严重风险" in exc_info.value.message

    # B 读取并 ACK 子 RESULT 后，正常交付父任务
    sub_res = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1, skip_task_id=parent_tk["task_id"])
    assert sub_res["action"] == "MESSAGE" and sub_res["type"] == "RESULT"
    assert (
        await svc.wait_next(
            channel_id="c1",
            binding=bb,
            wait_seconds=1,
            ack_seq=sub_res["seq"],
            skip_task_id=parent_tk["task_id"],
        )
    )["action"] == "WAIT"
    done = await svc.submit_reply(
        channel_id="c1",
        binding=bb,
        thread_id=parent_job["thread_id"],
        task_id=parent_tk["task_id"],
        content="已合并子核查风险并交付",
    )
    assert done["ok"] is True and done["thread_done"] is True

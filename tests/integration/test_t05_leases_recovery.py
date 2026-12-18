"""T05 任务租约与恢复测试（基于 FakeClock，无真实等待）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode, TaskKind, TaskState
from ai_meeting.domain.errors import MeetingError


@pytest.mark.asyncio
async def test_t05_long_poll_wakeup_lease_reclaim_and_pause_reject(tmp_path: Path) -> None:
    """等待窗口内消息唤醒、响应丢失重领有效租约、renew 续期以及暂停期迟到提交被拒。"""
    clk = FakeClock()
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=clk)

    c = await svc.create_room(request_id="c1", client_join_id="ja", code="5001", topic="租约测试")
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    j = await svc.join_room(request_id="j1", client_join_id="jb", code="5001", seat="B")
    bb = j["data"]["binding"]

    await svc.ready(room_id=rid, binding=ba, request_id="ra")

    # A 开始长轮询等待（25 秒超时），0.1 秒后 B 就绪，A 应立即被唤醒领取 DRAFT
    async def delayed_b_ready() -> None:
        await asyncio.sleep(0.08)
        await svc.ready(room_id=rid, binding=bb, request_id="rb")

    nxt_a, _ = await asyncio.gather(
        svc.next_step(room_id=rid, binding=ba, wait_seconds=10),
        delayed_b_ready(),
    )
    assert nxt_a["data"]["action"] == "TASK"
    task_id = nxt_a["data"]["task_id"]
    lease_id = nxt_a["data"]["lease_id"]

    # 模拟 next 响应丢失后同一身份重领有效租约
    reclaim_a = await svc.next_step(room_id=rid, binding=ba, wait_seconds=1)
    assert reclaim_a["data"]["action"] == "TASK"
    assert reclaim_a["data"]["task_id"] == task_id
    assert reclaim_a["data"]["lease_id"] == lease_id

    # 续期 120 秒
    clk.advance(seconds=100)
    ren = await svc.renew(
        room_id=rid, binding=ba, request_id="ren-1", task_id=task_id, lease_id=lease_id, extend_seconds=120
    )
    assert ren["ok"] is True

    # 主持人暂停会议，B 拿着暂停前的 stage_rev 迟到提交必须被拒绝
    nxt_b = await svc.next_step(room_id=rid, binding=bb, wait_seconds=1)
    db = nxt_b["data"]
    await svc.control(room_id=rid, binding=ba, request_id="pause-1", action="pause", reason="人工暂停")

    with pytest.raises(MeetingError) as exc_info:
        await svc.submit(
            room_id=rid,
            binding=bb,
            request_id="late-b",
            task_id=db["task_id"],
            lease_id=db["lease_id"],
            stage_rev=db["stage_rev"],
            kind=db["kind"],
            payload={"option": "迟到", "basis": "迟到", "tradeoffs": "", "risks": [], "unknowns": []},
        )
    assert exc_info.value.code == ErrorCode.STALE_STAGE

    # 暂停期间 next_step 应返回 HOLD
    hold_b = await svc.next_step(room_id=rid, binding=bb, wait_seconds=1)
    assert hold_b["data"]["action"] == "HOLD"


@pytest.mark.asyncio
async def test_t05_budget_pause_freeze_and_unknown_write_recovery(tmp_path: Path) -> None:
    """验证暂停冻结活动预算、45 分钟超时、24 小时绝对时限以及写任务超时置 UNKNOWN 禁止盲目重跑。"""
    clk = FakeClock()
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = MeetingService(config=cfg, clock=clk)

    c = await svc.create_room(request_id="c1", client_join_id="ja", code="5002", topic="预算与未知恢复")
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    j = await svc.join_room(request_id="j1", client_join_id="jb", code="5002", seat="B")
    bb = j["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    # 运行 20 分钟后暂停，暂停 5 小时不计入 45 分钟活动预算
    clk.advance(minutes=20)
    await svc.control(room_id=rid, binding=ba, request_id="p1", action="pause", reason="休息")
    clk.advance(hours=5)
    await svc.control(room_id=rid, binding=ba, request_id="res1", action="resume", reason="继续")
    st = await svc.status(room_id=rid, binding=ba)
    assert st["data"]["status"] == "RUNNING"
    assert 24 * 60 <= st["data"]["remaining_budget_sec"] <= 25 * 60

    # 注入一个已租约的 IMPLEMENT 任务，推进 190 秒使其租约过期，服务重启扫描后置 UNKNOWN 且进 NEEDS_USER
    with svc.db.write() as conn:
        room = conn.execute("SELECT stage_rev FROM rooms WHERE room_id = ?", (rid,)).fetchone()
        svc._create_task_row(
            conn,
            room_id=rid,
            assignee="A",
            stage_rev=room["stage_rev"],
            kind=TaskKind.IMPLEMENT,
            prompt="实施任务",
        )
        conn.execute(
            "UPDATE tasks SET state = ?, lease_id = 'lease-imp', expires_at = ? WHERE room_id = ? AND kind = 'IMPLEMENT'",
            (TaskState.LEASED.value, clk.now().isoformat(), rid),
        )

    clk.advance(seconds=190)
    svc2 = MeetingService(config=cfg, clock=clk)
    recovered = await svc2.recover_on_startup()
    assert rid in recovered

    with svc2.db.read() as conn:
        t = conn.execute("SELECT state FROM tasks WHERE room_id = ? AND kind = 'IMPLEMENT'", (rid,)).fetchone()
        assert t["state"] == TaskState.UNKNOWN.value
    st2 = await svc2.status(room_id=rid, binding=ba)
    assert st2["data"]["status"] == "NEEDS_USER"

    # NEEDS_USER 期间不消耗活动预算，推进 26 分钟仍为 HOLD
    clk.advance(minutes=26)
    hold_res = await svc2.next_step(room_id=rid, binding=ba, wait_seconds=1)
    assert hold_res["data"]["action"] == "HOLD"

    # 推进超过 24 小时绝对时限（含候场与暂停），触发 TIME_LIMIT 关闭
    clk.advance(hours=20)
    end_res = await svc2.next_step(room_id=rid, binding=ba, wait_seconds=1)
    assert end_res["data"]["action"] == "END"
    assert end_res["data"]["outcome"] == "TIME_LIMIT"

    # 另建一会直接 RUNNING 推进 46 分钟，验证 45 分钟活动预算生效
    c3 = await svc2.create_room(request_id="c3", client_join_id="ja3", code="5003", topic="45m预算")
    r3, ba3 = c3["data"]["room_id"], c3["data"]["binding"]
    j3 = await svc2.join_room(request_id="j3", client_join_id="jb3", code="5003", seat="B")
    await svc2.ready(room_id=r3, binding=ba3, request_id="ra3")
    await svc2.ready(room_id=r3, binding=j3["data"]["binding"], request_id="rb3")
    clk.advance(minutes=46)
    end_res3 = await svc2.next_step(room_id=r3, binding=ba3, wait_seconds=1)
    assert end_res3["data"]["action"] == "END"
    assert end_res3["data"]["outcome"] == "TIME_LIMIT"

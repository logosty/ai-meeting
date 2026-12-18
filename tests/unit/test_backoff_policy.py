"""渐进式长轮询退避策略与默认超时配置单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService, _compute_backoff
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig


def test_backoff_ladder_and_default_config(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    assert cfg.default_wait_seconds == 15
    assert cfg.max_wait_seconds == 45
    assert cfg.max_empty_waits == 30
    assert cfg.default_lease_seconds == 600

    assert _compute_backoff(0, 45) == (15, 500)
    assert _compute_backoff(1, 45) == (25, 1000)
    assert _compute_backoff(2, 45) == (35, 2000)
    assert _compute_backoff(3, 45) == (45, 3000)
    assert _compute_backoff(4, 45) == (45, 5000)
    assert _compute_backoff(10, 45) == (45, 5000)
    # 尊重更小的 max_wait_seconds
    assert _compute_backoff(3, 20) == (20, 3000)


@pytest.mark.asyncio
async def test_wait_returns_progressive_backoff_and_waiting_for(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data", max_empty_waits=4)
    svc = MeetingService(config=cfg, clock=FakeClock())

    c = await svc.create_room(request_id="c1", client_join_id="ja", code="9901", topic="退避测试")
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="j1", client_join_id="jb", code="9901", seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    # A 领走 DRAFT，处于 WORKING 状态
    ta = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert ta["kind"] == "DRAFT"

    # B 自己领走并提交 DRAFT，然后开始空等 A
    tb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="db",
        task_id=tb["task_id"],
        lease_id=tb["lease_id"],
        stage_rev=tb["stage_rev"],
        kind="DRAFT",
        payload={"option": "B方案", "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
    )

    w1 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert w1["action"] == "WAIT"
    assert w1["empty_waits"] == 1
    assert w1["recommended_wait_seconds"] == 25
    assert w1["retry_after_ms"] == 1000
    assert w1["waiting_for"] == ["A"]

    w2 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert w2["action"] == "WAIT"
    assert w2["empty_waits"] == 2
    assert w2["recommended_wait_seconds"] == 35
    assert w2["retry_after_ms"] == 2000

    w3 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert w3["action"] == "WAIT"
    assert w3["empty_waits"] == 3
    assert w3["recommended_wait_seconds"] == 45
    assert w3["retry_after_ms"] == 3000

    # 第 4 次达到 max_empty_waits=4，下发 HOLD
    h = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert h["action"] == "HOLD"

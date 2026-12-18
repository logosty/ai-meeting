"""T09 原会话报告与降级交付测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


async def _run_to_finalizing(svc: MeetingService, code: str, seats: list[dict[str, str]]) -> tuple[str, dict[str, str]]:
    c = await svc.create_room(request_id=f"c-{code}", client_join_id=f"ja-{code}", code=code, topic=f"报告测试 {code}", seats=seats)
    rid = c["data"]["room_id"]
    bindings = {"A": c["data"]["binding"]}
    for s in seats[1:]:
        j = await svc.join_room(request_id=f"j-{s['seat']}", client_join_id=f"j-{code}-{s['seat']}", code=code, seat=s["seat"])
        bindings[s["seat"]] = j["data"]["binding"]
    for seat, b in bindings.items():
        await svc.ready(room_id=rid, binding=b, request_id=f"r-{seat}")

    for seat, b in bindings.items():
        t = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid, binding=b, request_id=f"d-{seat}", task_id=t["task_id"], lease_id=t["lease_id"], stage_rev=t["stage_rev"], kind="DRAFT",
            payload={"option": f"{seat}方案", "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
        )
    for seat, b in bindings.items():
        t = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid, binding=b, request_id=f"cr-{seat}", task_id=t["task_id"], lease_id=t["lease_id"], stage_rev=t["stage_rev"], kind="CRITIQUE",
            payload={"assessments": [{"target_seat": t["meta"]["assigned_target"], "assessment": "认可", "blocking": False}]},
        )
    sa = (await svc.next_step(room_id=rid, binding=bindings["A"], wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=bindings["A"], request_id="syn1", task_id=sa["task_id"], lease_id=sa["lease_id"], stage_rev=sa["stage_rev"], kind="SYNTHESIZE",
        payload={"text": "最终一致方案", "alternatives": ["旧方案"], "open_items": []},
    )
    for seat, b in bindings.items():
        vt = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid, binding=b, request_id=f"v-{seat}", task_id=vt["task_id"], lease_id=vt["lease_id"], stage_rev=vt["stage_rev"], kind="VOTE",
            payload={"proposal_rev": vt["meta"]["proposal_rev"], "digest": vt["meta"]["digest"], "choice": "AGREE", "reason": "同意", "conditions": []},
        )
    return rid, bindings


@pytest.mark.asyncio
async def test_t09_three_party_report_and_ref_validation(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    seats = [{"seat": "A", "role": "host"}, {"seat": "B", "role": "architect"}, {"seat": "C", "role": "business"}]
    rid, bindings = await _run_to_finalizing(svc, "9001", seats)

    rep_task = (await svc.next_step(room_id=rid, binding=bindings["A"], wait_seconds=1))["data"]
    assert rep_task["kind"] == "REPORT"

    # 引用不存在的事件序号必须被拒绝
    with pytest.raises(MeetingError) as exc_info:
        await svc.submit(
            room_id=rid,
            binding=bindings["A"],
            request_id="bad-ref",
            task_id=rep_task["task_id"],
            lease_id=rep_task["lease_id"],
            stage_rev=rep_task["stage_rev"],
            kind="REPORT",
            payload={"summary": "总结", "event_refs": [99999]},
        )
    assert exc_info.value.code == ErrorCode.INVALID_PAYLOAD

    # 正常提交报告
    await svc.submit(
        room_id=rid,
        binding=bindings["A"],
        request_id="ok-rep",
        task_id=rep_task["task_id"],
        lease_id=rep_task["lease_id"],
        stage_rev=rep_task["stage_rev"],
        kind="REPORT",
        payload={"summary": "三方达成一致结论", "tradeoffs": ["成本可控"], "risks": ["低"], "next_steps": ["上线"], "event_refs": [1]},
    )

    end_a = (await svc.next_step(room_id=rid, binding=bindings["A"], wait_seconds=1))["data"]
    assert end_a["action"] == "END"
    assert "三方达成一致结论" in end_a["report_md"]
    assert "CONSENSUS" in end_a["report_md"]

    # 领取与回执追踪
    rpt = (await svc.get_report(room_id=rid, binding=bindings["B"]))["data"]
    assert rpt["outcome"] == "CONSENSUS"
    await svc.ack_end(room_id=rid, binding=bindings["A"], request_id="ack-a", report_id=rpt["report_id"], display_status="displayed")
    await svc.ack_end(room_id=rid, binding=bindings["B"], request_id="ack-b", report_id=rpt["report_id"], display_status="displayed")
    with svc.db.read() as conn:
        rows = conn.execute("SELECT display_status, claimed_at, ack_at FROM deliveries WHERE room_id = ?", (rid,)).fetchall()
        assert len(rows) == 3
        acked = [r for r in rows if r["ack_at"] is not None]
        assert len(acked) == 2


@pytest.mark.asyncio
async def test_t09_host_offline_timeout_and_stop_degraded_reports(tmp_path: Path) -> None:
    clk = FakeClock()
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=clk)
    seats = [{"seat": "A", "role": "host"}, {"seat": "B", "role": "architect"}]
    rid, bindings = await _run_to_finalizing(svc, "9002", seats)

    # 主持人离线 65 秒（超过 60s FINALIZING 上限）
    clk.advance(seconds=65)
    end_b = (await svc.next_step(room_id=rid, binding=bindings["B"], wait_seconds=1))["data"]
    assert end_b["action"] == "END"
    assert end_b["outcome"] == "CONSENSUS"
    assert "最终一致方案" in end_b["report_md"]

    # 主持人恢复后只能领取结束信息与报告
    end_a = (await svc.next_step(room_id=rid, binding=bindings["A"], wait_seconds=1))["data"]
    assert end_a["action"] == "END"

    # 全局停止也必须生成如实标记 STOPPED 的阶段报告
    c2 = await svc.create_room(request_id="c2", client_join_id="ja2", code="9003", topic="中途停止")
    r2, ba2 = c2["data"]["room_id"], c2["data"]["binding"]
    await svc.join_room(request_id="j2", client_join_id="jb2", code="9003", seat="B")
    stop_res = await svc.admin_stop_room(room_id=r2, reason="人工终止")
    assert stop_res["outcome"] == "STOPPED"
    rpt2 = (await svc.get_report(room_id=r2, binding=ba2))["data"]
    assert "STOPPED" in rpt2["rendered_md"]

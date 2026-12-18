"""Token 瘦身 4 项优化单元测试：增量游标、去重元数据、批量 RESOLVE 与精简 END/报告下发。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig


@pytest.mark.asyncio
async def test_token_optimizations_incremental_cursor_slim_meta_batch_resolve_and_trimmed_end(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    c = await svc.create_room(request_id="c1", client_join_id="ja", code="9910", topic="Token 优化测试")
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="j1", client_join_id="jb", code="9910", seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    # 1. 不传 cursor 时首次拿到全量事件，后续自动只拿增量
    na1 = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert na1["events"]  # 首次有建会/就绪事件
    first_max_seq = na1["next_cursor"]

    nb1 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=ba, request_id="da", task_id=na1["task_id"], lease_id=na1["lease_id"], stage_rev=na1["stage_rev"],
        kind="DRAFT", payload={"option": "A方案" * 30, "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
    )
    await svc.submit(
        room_id=rid, binding=bb, request_id="db", task_id=nb1["task_id"], lease_id=nb1["lease_id"], stage_rev=nb1["stage_rev"],
        kind="DRAFT", payload={"option": "B方案" * 30, "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
    )

    # 2. CRITIQUE 阶段：未传 cursor 时只返回 seq > first_max_seq 的增量事件，且 meta 不重复塞 drafts 正文
    ca = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert ca["kind"] == "CRITIQUE"
    assert all(e["seq"] > first_max_seq for e in ca["events"])
    assert "drafts" not in ca["meta"]
    assert "drafts_event_seq" in ca["meta"]

    cb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=ba, request_id="ca", task_id=ca["task_id"], lease_id=ca["lease_id"], stage_rev=ca["stage_rev"],
        kind="CRITIQUE", payload={"assessments": [{"target_seat": "B", "assessment": "认可", "blocking": False}]},
    )
    # B 对 A 一次性提出两条阻塞问题 D1, D2
    await svc.submit(
        room_id=rid, binding=bb, request_id="cb", task_id=cb["task_id"], lease_id=cb["lease_id"], stage_rev=cb["stage_rev"],
        kind="CRITIQUE",
        payload={
            "assessments": [
                {"target_seat": "A", "issue_id": "D1", "assessment": "问题1", "blocking": True},
                {"target_seat": "A", "issue_id": "D2", "assessment": "问题2", "blocking": True},
            ]
        },
    )

    ra = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=ba, request_id="ra-resp", task_id=ra["task_id"], lease_id=ra["lease_id"], stage_rev=ra["stage_rev"],
        kind="RESPOND",
        payload={
            "responses": [
                {"issue_id": "D1", "action": "ACCEPT", "reason": "已改1"},
                {"issue_id": "D2", "action": "ACCEPT", "reason": "已改2"},
            ]
        },
    )

    # 3. 同一提出者 B 只收到 1 个批量 RESOLVE 任务，支持 resolutions 批量关闭
    rsv_b = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert rsv_b["kind"] == "RESOLVE"
    assert rsv_b["meta"]["issue_ids"] == ["D1", "D2"]
    await svc.submit(
        room_id=rid, binding=bb, request_id="rsv-batch", task_id=rsv_b["task_id"], lease_id=rsv_b["lease_id"], stage_rev=rsv_b["stage_rev"],
        kind="RESOLVE",
        payload={
            "resolutions": [
                {"issue_id": "D1", "decision": "CLOSE", "reason": "ok1"},
                {"issue_id": "D2", "decision": "CLOSE", "reason": "ok2"},
            ]
        },
    )

    # 进入 SYNTHESIZE -> VOTE -> REPORT (>800 字)
    sa = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert sa["kind"] == "SYNTHESIZE"
    await svc.submit(
        room_id=rid, binding=ba, request_id="syn1", task_id=sa["task_id"], lease_id=sa["lease_id"], stage_rev=sa["stage_rev"],
        kind="SYNTHESIZE", payload={"text": "综合方案：" + ("要点内容。" * 80), "alternatives": [], "open_items": []},
    )
    va = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    vb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    for seat, b, vt in (("A", ba, va), ("B", bb, vb)):
        await svc.submit(
            room_id=rid, binding=b, request_id=f"v-{seat}", task_id=vt["task_id"], lease_id=vt["lease_id"], stage_rev=vt["stage_rev"],
            kind="VOTE", payload={"proposal_rev": 1, "digest": vt["meta"]["digest"], "choice": "AGREE", "reason": "同意", "conditions": []},
        )
    rep_t = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=ba, request_id="rep1", task_id=rep_t["task_id"], lease_id=rep_t["lease_id"], stage_rev=rep_t["stage_rev"],
        kind="REPORT", payload={"summary": "总结：" + ("详细结论。" * 100), "tradeoffs": [], "risks": [], "next_steps": []},
    )

    # 4. END 阶段：主持 A 拿完整报告，非主持 B 拿精简摘要；meeting_report 默认不含 facts
    end_a = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    end_b = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert end_a["report_truncated"] is False
    assert end_b["report_truncated"] is True
    assert len(end_b["report_md"]) < len(end_a["report_md"])

    rpt_default = (await svc.get_report(room_id=rid, binding=ba))["data"]
    assert "facts" not in rpt_default
    rpt_with_facts = (await svc.get_report(room_id=rid, binding=ba, include_facts=True))["data"]
    assert "facts" in rpt_with_facts

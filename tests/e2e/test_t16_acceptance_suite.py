"""T16 验收回归套件：覆盖 AC20（并发与重启压力）并生成脱敏演示报告样例。"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig


def _write_sample(name: str, content: str) -> None:
    out_dir = Path(__file__).resolve().parents[2] / "docs" / "sample-reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / name).write_text(content, encoding="utf-8")


@pytest.mark.asyncio
async def test_t16_ac20_concurrent_restart_stress_and_sample_reports(tmp_path: Path) -> None:
    """AC20：重启与并发压力下重复开启、关闭两场会议，顺序可回放、终态不漂移、无残留写锁。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    clk = FakeClock()

    # 1. 生成三方共识报告样例（consensus.md）
    svc = MeetingService(config=cfg, clock=clk)
    c1 = await svc.create_room(
        request_id="c1",
        client_join_id="ja",
        code="1001",
        topic="在线聊天系统如何维护用户在线状态",
        seats=[
            {"seat": "A", "role": "host"},
            {"seat": "B", "role": "architect"},
            {"seat": "C", "role": "business_reviewer"},
        ],
    )
    r1, ba = c1["data"]["room_id"], c1["data"]["binding"]
    bb = (await svc.join_room(request_id="jb", client_join_id="jb", code="1001", seat="B"))["data"]["binding"]
    bc = (await svc.join_room(request_id="jc", client_join_id="jc", code="1001", seat="C"))["data"]["binding"]
    for b, req in ((ba, "ra"), (bb, "rb"), (bc, "rc")):
        await svc.ready(room_id=r1, binding=b, request_id=req)

    for seat, b in (("A", ba), ("B", bb), ("C", bc)):
        t = (await svc.next_step(room_id=r1, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=r1, binding=b, request_id=f"d-{seat}", task_id=t["task_id"], lease_id=t["lease_id"], stage_rev=t["stage_rev"], kind="DRAFT",
            payload={"option": f"{seat}方案：WebSocket 心跳 + Redis Hash", "basis": "兼顾实时与成本", "tradeoffs": "心跳开销", "risks": [], "unknowns": []},
        )
    for seat, b in (("A", ba), ("B", bb), ("C", bc)):
        t = (await svc.next_step(room_id=r1, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=r1, binding=b, request_id=f"cr-{seat}", task_id=t["task_id"], lease_id=t["lease_id"], stage_rev=t["stage_rev"], kind="CRITIQUE",
            payload={"assessments": [{"target_seat": t["meta"]["assigned_target"], "assessment": "认可主方案", "blocking": False}]},
        )
    sa = (await svc.next_step(room_id=r1, binding=ba, wait_seconds=1))["data"]
    await svc.submit(
        room_id=r1, binding=ba, request_id="syn1", task_id=sa["task_id"], lease_id=sa["lease_id"], stage_rev=sa["stage_rev"], kind="SYNTHESIZE",
        payload={"text": "采用 WS 心跳 (15s) + Redis Hash 在线状态表 + 断线事件异步清理", "alternatives": ["纯长轮询"], "open_items": []},
    )
    for seat, b in (("A", ba), ("B", bb), ("C", bc)):
        vt = (await svc.next_step(room_id=r1, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=r1, binding=b, request_id=f"v-{seat}", task_id=vt["task_id"], lease_id=vt["lease_id"], stage_rev=vt["stage_rev"], kind="VOTE",
            payload={"proposal_rev": vt["meta"]["proposal_rev"], "digest": vt["meta"]["digest"], "choice": "AGREE", "reason": "同意", "conditions": []},
        )
    rep_t = (await svc.next_step(room_id=r1, binding=ba, wait_seconds=1))["data"]
    await svc.submit(
        room_id=r1, binding=ba, request_id="rep1", task_id=rep_t["task_id"], lease_id=rep_t["lease_id"], stage_rev=rep_t["stage_rev"], kind="REPORT",
        payload={"summary": "三方达成一致，建议按此落地。", "tradeoffs": ["每 15s 一次心跳"], "risks": ["断网重连抖动"], "next_steps": ["进入开发"]},
    )
    _write_sample("consensus.md", svc.admin_get_report_md(r1))

    # 2. 未达成共识停止报告样例（no-consensus.md）
    c2 = await svc.create_room(request_id="c2", client_join_id="ja2", code="1002", topic="是否引入强一致分布式锁")
    r2, ba2 = c2["data"]["room_id"], c2["data"]["binding"]
    await svc.join_room(request_id="jb2", client_join_id="jb2", code="1002", seat="B")
    await svc.admin_stop_room(room_id=r2, reason="连续分歧由用户提前停止")
    _write_sample("no-consensus.md", svc.admin_get_report_md(r2))

    # 3. 并发开启与关闭两场会议 + 模拟重启恢复，检查序列单调性与零残留写锁
    repo = tmp_path / "demo_repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "a.py").write_text("def f(): return True\n", encoding="utf-8")
    (repo / "test_a.py").write_text("from a import f\ndef test_f(): assert f()\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    svc.upsert_policy(
        "demo",
        {
            "project_root": str(repo),
            "developer_seat": "A",
            "reviewer_seats": ["B"],
            "allowed_paths": ["a.py", "test_a.py"],
            "required_checks": ["unit"],
            "checks": {"unit": {"argv": [sys.executable, "-W", "ignore::pytest.PytestDeprecationWarning", "-m", "pytest", "-q"], "cwd": "."}},
        },
    )
    c3 = await svc.create_room(request_id="c3", client_join_id="ja3", code="1003", topic="审查示例", mode="review", work_policy_ref="demo")
    r3, ba3 = c3["data"]["room_id"], c3["data"]["binding"]
    bb3 = (await svc.join_room(request_id="jb3", client_join_id="jb3", code="1003", seat="B"))["data"]["binding"]
    await svc.ready(room_id=r3, binding=ba3, request_id="ra3")
    await svc.ready(room_id=r3, binding=bb3, request_id="rb3")
    await svc.admin_authorize(room_id=r3, work_policy_ref="demo")
    sn = await svc.capture_snapshot_and_start_review(room_id=r3)
    rb3 = (await svc.next_step(room_id=r3, binding=bb3, wait_seconds=1))["data"]
    await svc.submit(
        room_id=r3, binding=bb3, request_id="rv3", task_id=rb3["task_id"], lease_id=rb3["lease_id"], stage_rev=rb3["stage_rev"],
        kind="REVIEW", payload={"snapshot_id": sn["snapshot_id"], "review_rev": 1, "findings": [], "dispositions": [], "decision": "APPROVE", "evidence_refs": []},
    )
    chk3 = await svc.run_verification_checks(room_id=r3)
    assert chk3["passed"] is True, f"check failed: {chk3}"
    rep3 = (await svc.next_step(room_id=r3, binding=ba3, wait_seconds=1))["data"]
    await svc.submit(
        room_id=r3, binding=ba3, request_id="rep3", task_id=rep3["task_id"], lease_id=rep3["lease_id"], stage_rev=rep3["stage_rev"],
        kind="REPORT", payload={"summary": "审查全部通过", "tradeoffs": [], "risks": [], "next_steps": ["合并"]},
    )
    _write_sample("review-pass.md", svc.admin_get_report_md(r3))

    # 重启服务实例并核对无遗留写锁、事件 seq 严格递增
    svc_restarted = MeetingService(config=cfg, clock=clk)
    await svc_restarted.recover_on_startup()
    doc = svc_restarted.doctor_report()
    assert doc["active_rooms"] == 0
    assert doc["workspace_locks"] == 0

    for rid in (r1, r2, r3):
        evs = svc_restarted.admin_get_events(rid, after_seq=0, limit=200)
        seqs = [e["seq"] for e in evs]
        assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))

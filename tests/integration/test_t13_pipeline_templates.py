"""T13 串行模式（pipeline）与讨论模板测试。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "calc.py").write_text("def mul(a, b):\n    return 0\n", encoding="utf-8")
    (repo / "test_calc.py").write_text("from calc import mul\ndef test_mul():\n    assert mul(2, 3) == 6\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


async def _reach_vote_consensus(svc: MeetingService, rid: str, ba: str, bb: str) -> None:
    for seat, b in (("A", ba), ("B", bb)):
        t = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid, binding=b, request_id=f"d-{seat}-{t['stage_rev']}", task_id=t["task_id"], lease_id=t["lease_id"], stage_rev=t["stage_rev"], kind="DRAFT",
            payload={"option": f"{seat}方案", "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
        )
    for seat, b in (("A", ba), ("B", bb)):
        t = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid, binding=b, request_id=f"cr-{seat}-{t['stage_rev']}", task_id=t["task_id"], lease_id=t["lease_id"], stage_rev=t["stage_rev"], kind="CRITIQUE",
            payload={"assessments": [{"target_seat": t["meta"]["assigned_target"], "assessment": "认可", "blocking": False}]},
        )
    sa = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=ba, request_id=f"syn-{sa['stage_rev']}", task_id=sa["task_id"], lease_id=sa["lease_id"], stage_rev=sa["stage_rev"], kind="SYNTHESIZE",
        payload={"text": "实现 mul(a,b)=a*b", "alternatives": [], "open_items": []},
    )
    for seat, b in (("A", ba), ("B", bb)):
        vt = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid, binding=b, request_id=f"v-{seat}-{vt['stage_rev']}", task_id=vt["task_id"], lease_id=vt["lease_id"], stage_rev=vt["stage_rev"], kind="VOTE",
            payload={"proposal_rev": vt["meta"]["proposal_rev"], "digest": vt["meta"]["digest"], "choice": "AGREE", "reason": "同意", "conditions": []},
        )


@pytest.mark.asyncio
async def test_t13_pipeline_auth_guards_and_full_flow(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    svc.upsert_policy(
        "pipe-pol",
        {
            "project_root": str(repo),
            "developer_seat": "A",
            "reviewer_seats": ["B"],
            "allowed_paths": ["calc.py", "test_calc.py"],
            "required_checks": ["unit"],
            "checks": {"unit": {"argv": [sys.executable, "-m", "pytest", "-q"], "cwd": "."}},
        },
    )

    # 1. 合法预授权下：达成共识后自动进入 IMPLEMENT -> SNAPSHOT -> REVIEW -> VERIFY -> REVIEW_PASS
    c = await svc.create_room(
        request_id="c1", client_join_id="ja", code="1301", topic="串行实现 mul", mode="pipeline", work_policy_ref="pipe-pol"
    )
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="j1", client_join_id="jb", code="1301", seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")
    await svc.admin_authorize(room_id=rid, work_policy_ref="pipe-pol")

    await _reach_vote_consensus(svc, rid, ba, bb)

    # 共识后应自动派发 IMPLEMENT 给 A
    imp = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert imp["kind"] == "IMPLEMENT"
    (repo / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    await svc.submit(
        room_id=rid, binding=ba, request_id="imp-1", task_id=imp["task_id"], lease_id=imp["lease_id"], stage_rev=imp["stage_rev"],
        kind="IMPLEMENT", payload={"summary": "完成 mul", "changed_paths": ["calc.py"], "replies": [], "claimed_checks": ["unit"]},
    )

    snap = await svc.capture_snapshot_and_start_review(room_id=rid)
    rb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=bb, request_id="rv-1", task_id=rb["task_id"], lease_id=rb["lease_id"], stage_rev=rb["stage_rev"],
        kind="REVIEW", payload={"snapshot_id": snap["snapshot_id"], "review_rev": rb["meta"]["review_rev"], "findings": [], "dispositions": [], "decision": "APPROVE", "evidence_refs": []},
    )
    chk = await svc.run_verification_checks(room_id=rid)
    assert chk["passed"] is True

    rep_t = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=ba, request_id="rep-1", task_id=rep_t["task_id"], lease_id=rep_t["lease_id"], stage_rev=rep_t["stage_rev"],
        kind="REPORT", payload={"summary": "串行讨论与审查均已通过", "tradeoffs": [], "risks": [], "next_steps": []},
    )
    rpt = (await svc.get_report(room_id=rid, binding=ba))["data"]
    assert "实现 mul(a,b)=a*b" in rpt["rendered_md"]
    assert "REVIEW_PASS" in rpt["rendered_md"]

    # 2. 缺预授权或议题变化使旧授权失效 -> 共识后停在 NEEDS_USER
    c2 = await svc.create_room(
        request_id="c2", client_join_id="ja2", code="1302", topic="无预授权串行", mode="pipeline", work_policy_ref="pipe-pol"
    )
    r2, ba2 = c2["data"]["room_id"], c2["data"]["binding"]
    bb2 = (await svc.join_room(request_id="j2", client_join_id="jb2", code="1302", seat="B"))["data"]["binding"]
    await svc.ready(room_id=r2, binding=ba2, request_id="ra2")
    await svc.ready(room_id=r2, binding=bb2, request_id="rb2")
    await svc.admin_authorize(room_id=r2, work_policy_ref="pipe-pol")
    # 修订议题使旧授权失效
    await svc.admin_revise_topic(room_id=r2, new_topic="变更后的串行议题", reason="范围改变")
    await _reach_vote_consensus(svc, r2, ba2, bb2)
    st2 = (await svc.status(room_id=r2, binding=ba2))["data"]
    assert st2["status"] == "NEEDS_USER"


@pytest.mark.asyncio
async def test_t13_troubleshooting_template_requires_facts_hypotheses_unverified(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    c = await svc.create_room(
        request_id="c1", client_join_id="ja", code="1303", topic="线上延迟飙升排查", mode="discuss", template="troubleshooting"
    )
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="j1", client_join_id="jb", code="1303", seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    na = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    with pytest.raises(MeetingError) as exc_info:
        await svc.submit(
            room_id=rid, binding=ba, request_id="d-missing", task_id=na["task_id"], lease_id=na["lease_id"], stage_rev=na["stage_rev"],
            kind="DRAFT", payload={"option": "怀疑连接池满", "basis": "日志", "tradeoffs": "", "risks": [], "unknowns": []},
        )
    assert exc_info.value.code == ErrorCode.INVALID_PAYLOAD

    await svc.submit(
        room_id=rid, binding=ba, request_id="d-ok", task_id=na["task_id"], lease_id=na["lease_id"], stage_rev=na["stage_rev"],
        kind="DRAFT",
        payload={
            "option": "优先排查连接池与慢查询",
            "basis": "P99 从 20ms 升至 800ms",
            "facts": ["14:00 起 P99 升至 800ms"],
            "hypotheses": ["数据库连接池耗尽"],
            "unverified": ["尚未查看慢查询日志"],
        },
    )

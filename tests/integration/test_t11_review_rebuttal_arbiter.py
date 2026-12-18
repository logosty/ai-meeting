"""T11 逐条审查、修复、反驳与仲裁测试。"""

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


def _init_review_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_app.py").write_text("from app import add\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


@pytest.mark.asyncio
async def test_t11_fix_rebut_withdraw_and_no_self_close(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_review_repo(repo)
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())

    svc.upsert_policy(
        "rev-pol",
        {
            "project_root": str(repo),
            "developer_seat": "A",
            "reviewer_seats": ["B"],
            "allowed_paths": ["app.py", "test_app.py"],
            "required_checks": ["unit"],
            "checks": {"unit": {"argv": [sys.executable, "-m", "pytest", "-q"], "cwd": ".", "timeout_sec": 30}},
        },
    )

    c = await svc.create_room(
        request_id="c1", client_join_id="ja", code="1101", topic="审查 add 模块", mode="review", work_policy_ref="rev-pol"
    )
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="j1", client_join_id="jb", code="1101", seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")
    await svc.admin_authorize(room_id=rid, work_policy_ref="rev-pol")

    # 采集初始快照并派发 REVIEW
    snap1 = await svc.capture_snapshot_and_start_review(room_id=rid)
    rb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert rb["kind"] == "REVIEW"

    # B 标出 F1 (P1) 和 F2 (P2)
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="rev-1",
        task_id=rb["task_id"],
        lease_id=rb["lease_id"],
        stage_rev=rb["stage_rev"],
        kind="REVIEW",
        payload={
            "snapshot_id": snap1["snapshot_id"],
            "review_rev": rb["meta"]["review_rev"],
            "findings": [
                {
                    "issue_id": "F1",
                    "priority": "P1",
                    "path": "app.py",
                    "symbol_or_line": "add:2",
                    "trigger": "调用 add(1,2)",
                    "impact": "返回 -1 而非 3",
                    "evidence": "test_app.py 断言失败",
                    "suggestion": "改为 a + b",
                },
                {
                    "issue_id": "F2",
                    "priority": "P2",
                    "path": "app.py",
                    "symbol_or_line": "add:1",
                    "trigger": "缺少类型注解",
                    "impact": "可读性略降",
                    "evidence": "函数签名无注解",
                    "suggestion": "补充 int 类型注解",
                },
            ],
            "dispositions": [],
            "decision": "REQUEST_CHANGES",
            "evidence_refs": [],
        },
    )

    # A 领 ADDRESS，B 不能领（B 不是开发者）
    ad = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert ad["kind"] == "ADDRESS"
    with pytest.raises(MeetingError) as exc_b_addr:
        await svc.submit(
            room_id=rid,
            binding=bb,
            request_id="b-try-addr",
            task_id=ad["task_id"],
            lease_id=ad["lease_id"],
            stage_rev=ad["stage_rev"],
            kind="ADDRESS",
            payload={"summary": "越权", "changed_paths": [], "replies": [], "claimed_checks": []},
        )
    assert exc_b_addr.value.code == ErrorCode.FORBIDDEN

    # A 修复 F1 代码并反驳 F2
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    await svc.submit(
        room_id=rid,
        binding=ba,
        request_id="addr-1",
        task_id=ad["task_id"],
        lease_id=ad["lease_id"],
        stage_rev=ad["stage_rev"],
        kind="ADDRESS",
        payload={
            "summary": "已修复 F1，反驳 F2",
            "changed_paths": ["app.py"],
            "replies": [
                {"issue_id": "F1", "action": "FIXED", "reason": "已改为 a + b"},
                {"issue_id": "F2", "action": "REBUT", "reason": "本模块保持动态鸭子类型以支持 float"},
            ],
            "claimed_checks": ["unit"],
        },
    )

    # 验证 A 的回复不会自动关闭 F1/F2（均为 PENDING_RECHECK）
    with svc.db.read() as conn:
        states = {
            r["issue_id"]: r["state"]
            for r in conn.execute("SELECT issue_id, state FROM issues WHERE room_id = ?", (rid,)).fetchall()
        }
        assert states == {"F1": "PENDING_RECHECK", "F2": "PENDING_RECHECK"}

    # B 复查新快照：确认 F1、撤回 F2、新增 F3
    snap2 = await svc.capture_snapshot_and_start_review(room_id=rid)
    rb2 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="rev-2",
        task_id=rb2["task_id"],
        lease_id=rb2["lease_id"],
        stage_rev=rb2["stage_rev"],
        kind="REVIEW",
        payload={
            "snapshot_id": snap2["snapshot_id"],
            "review_rev": rb2["meta"]["review_rev"],
            "findings": [
                {
                    "issue_id": "F3",
                    "priority": "P2",
                    "path": "app.py",
                    "symbol_or_line": "add:1",
                    "trigger": "未写 docstring",
                    "impact": "文档缺失",
                    "evidence": "第一行无 docstring",
                    "suggestion": "补充一行 docstring",
                }
            ],
            "dispositions": [
                {"issue_id": "F1", "action": "CONFIRMED_FIXED", "reason": "加法已正确"},
                {"issue_id": "F2", "action": "WITHDRAWN", "reason": "接受鸭子类型理由"},
            ],
            "decision": "REQUEST_CHANGES",
            "evidence_refs": [],
        },
    )

    # 零改动反驳 F3：A 不改代码直接反驳，B 基于同内容快照重审并接受延后
    ad2 = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid,
        binding=ba,
        request_id="addr-2",
        task_id=ad2["task_id"],
        lease_id=ad2["lease_id"],
        stage_rev=ad2["stage_rev"],
        kind="ADDRESS",
        payload={
            "summary": "零改动说明 F3 可延后",
            "changed_paths": [],
            "replies": [{"issue_id": "F3", "action": "DEFER", "reason": "后续统一补文档"}],
            "claimed_checks": [],
        },
    )
    snap3 = await svc.capture_snapshot_and_start_review(room_id=rid)
    assert snap3["snapshot_id"] == snap2["snapshot_id"]  # 无代码变化
    rb3 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="rev-3",
        task_id=rb3["task_id"],
        lease_id=rb3["lease_id"],
        stage_rev=rb3["stage_rev"],
        kind="REVIEW",
        payload={
            "snapshot_id": snap3["snapshot_id"],
            "review_rev": rb3["meta"]["review_rev"],
            "findings": [],
            "dispositions": [{"issue_id": "F3", "action": "ACCEPTED_DEFER", "reason": "P2 允许延后"}],
            "decision": "APPROVE",
            "evidence_refs": [],
        },
    )
    # 问题全关闭且已批准，服务端自动执行 required_checks 通过并进入 FINALIZING (REVIEW_PASS)
    st = (await svc.status(room_id=rid, binding=ba))["data"]
    assert st["phase"] == "FINALIZING"
    assert st["outcome"] == "REVIEW_PASS"
    with svc.db.read() as conn:
        chk_row = conn.execute(
            "SELECT source, status FROM checks WHERE room_id = ? ORDER BY started_at DESC LIMIT 1",
            (rid,),
        ).fetchone()
        assert chk_row is not None
        assert chk_row["source"] == "VERIFIED"
        assert chk_row["status"] == "PASS"


@pytest.mark.asyncio
async def test_t11_consecutive_dispute_triggers_arbiter_or_needs_user(tmp_path: Path) -> None:
    repo = tmp_path / "repo2"
    _init_review_repo(repo)
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    svc.upsert_policy(
        "arb-pol",
        {
            "project_root": str(repo),
            "developer_seat": "A",
            "reviewer_seats": ["B"],
            "arbiter_seat": "C",
            "required_checks": ["unit"],
            "checks": {"unit": {"argv": [sys.executable, "-m", "pytest", "-q"], "cwd": "."}},
        },
    )
    c = await svc.create_room(
        request_id="c1",
        client_join_id="ja",
        code="1102",
        topic="争议仲裁",
        mode="review",
        seats=[{"seat": "A", "role": "host"}, {"seat": "B", "role": "reviewer"}, {"seat": "C", "role": "arbiter"}],
        work_policy_ref="arb-pol",
    )
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="jb", client_join_id="jb", code="1102", seat="B"))["data"]["binding"]
    bc = (await svc.join_room(request_id="jc", client_join_id="jc", code="1102", seat="C"))["data"]["binding"]
    for b, r in ((ba, "ra"), (bb, "rb"), (bc, "rc")):
        await svc.ready(room_id=rid, binding=b, request_id=r)
    await svc.admin_authorize(room_id=rid, work_policy_ref="arb-pol")

    snap = await svc.capture_snapshot_and_start_review(room_id=rid)
    rb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="r1",
        task_id=rb["task_id"],
        lease_id=rb["lease_id"],
        stage_rev=rb["stage_rev"],
        kind="REVIEW",
        payload={
            "snapshot_id": snap["snapshot_id"],
            "review_rev": rb["meta"]["review_rev"],
            "findings": [
                {
                    "issue_id": "F1",
                    "priority": "P1",
                    "path": "app.py",
                    "symbol_or_line": "add:2",
                    "trigger": "x",
                    "impact": "y",
                    "evidence": "z",
                    "suggestion": "fix",
                }
            ],
            "dispositions": [],
            "decision": "REQUEST_CHANGES",
            "evidence_refs": [],
        },
    )

    # 连续两次：A REBUT -> B REOPEN
    for idx in (1, 2):
        ad = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid,
            binding=ba,
            request_id=f"ad-{idx}",
            task_id=ad["task_id"],
            lease_id=ad["lease_id"],
            stage_rev=ad["stage_rev"],
            kind="ADDRESS",
            payload={
                "summary": f"反驳 {idx}",
                "changed_paths": [],
                "replies": [{"issue_id": "F1", "action": "REBUT", "reason": "坚持无需改动"}],
                "claimed_checks": [],
            },
        )
        sn = await svc.capture_snapshot_and_start_review(room_id=rid)
        rv = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid,
            binding=bb,
            request_id=f"rv-{idx}",
            task_id=rv["task_id"],
            lease_id=rv["lease_id"],
            stage_rev=rv["stage_rev"],
            kind="REVIEW",
            payload={
                "snapshot_id": sn["snapshot_id"],
                "review_rev": rv["meta"]["review_rev"],
                "findings": [],
                "dispositions": [{"issue_id": "F1", "action": "REOPEN", "reason": f"驳回反驳 {idx}"}],
                "decision": "REQUEST_CHANGES",
                "evidence_refs": [],
            },
        )

    # 第 2 次驳回后，自动派发 ARBITRATE 给 C
    arb_task = (await svc.next_step(room_id=rid, binding=bc, wait_seconds=1))["data"]
    assert arb_task["kind"] == "ARBITRATE"
    await svc.submit(
        room_id=rid,
        binding=bc,
        request_id="arb-1",
        task_id=arb_task["task_id"],
        lease_id=arb_task["lease_id"],
        stage_rev=arb_task["stage_rev"],
        kind="ARBITRATE",
        payload={
            "issue_id": "F1",
            "assessment": "经核查测试确实失败，建议采纳修复",
            "evidence_refs": ["test_app.py"],
            "recommendation": "KEEP_OPEN",
        },
    )
    # 仲裁结果回流原审查者 B 复核，而非直接关闭或通过
    rb_after = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert rb_after["kind"] == "REVIEW"

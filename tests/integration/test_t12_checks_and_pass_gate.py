"""T12 验证证据与 REVIEW_PASS 严格通过判定测试（含全部负例）。"""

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


def _init_repo(repo: Path, body: str) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "mod.py").write_text(body, encoding="utf-8")
    (repo / "test_mod.py").write_text(
        "from mod import ok\ndef test_ok():\n    print('Authorization: Bearer secret_tok_123')\n    assert ok() is True\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


async def _setup_review(
    svc: MeetingService, repo: Path, code: str, pol_id: str, required_checks: list[str], checks_cfg: dict
) -> tuple[str, str, str]:
    svc.upsert_policy(
        pol_id,
        {
            "project_root": str(repo),
            "developer_seat": "A",
            "reviewer_seats": ["B"],
            "allowed_paths": ["mod.py", "test_mod.py"],
            "required_checks": required_checks,
            "checks": checks_cfg,
        },
    )
    c = await svc.create_room(
        request_id=f"c-{code}", client_join_id=f"ja-{code}", code=code, topic=f"门禁 {code}", mode="review", work_policy_ref=pol_id
    )
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id=f"j-{code}", client_join_id=f"jb-{code}", code=code, seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")
    await svc.admin_authorize(room_id=rid, work_policy_ref=pol_id)
    return rid, ba, bb


@pytest.mark.asyncio
async def test_t12_negative_gates_and_verified_pass(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())

    # 1. 空检查清单不得通过
    repo1 = tmp_path / "r1"
    _init_repo(repo1, "def ok(): return True\n")
    rid1, ba1, bb1 = await _setup_review(svc, repo1, "1201", "p1", [], {})
    sn1 = await svc.capture_snapshot_and_start_review(room_id=rid1)
    rb1 = (await svc.next_step(room_id=rid1, binding=bb1, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid1, binding=bb1, request_id="rv1", task_id=rb1["task_id"], lease_id=rb1["lease_id"], stage_rev=rb1["stage_rev"],
        kind="REVIEW", payload={"snapshot_id": sn1["snapshot_id"], "review_rev": 1, "findings": [], "dispositions": [], "decision": "APPROVE", "evidence_refs": []},
    )
    assert (await svc.status(room_id=rid1, binding=ba1))["data"]["outcome"] != "REVIEW_PASS"
    with pytest.raises(MeetingError) as exc_empty:
        await svc.run_verification_checks(room_id=rid1)
    assert exc_empty.value.code == ErrorCode.EVIDENCE_REQUIRED

    # 2. 失败测试 + 批准后改代码 + 修复后全绿通过 + 脱敏
    repo2 = tmp_path / "r2"
    _init_repo(repo2, "def ok(): return False\n")
    rid2, ba2, bb2 = await _setup_review(
        svc, repo2, "1202", "p2", ["unit"],
        {"unit": {"argv": [sys.executable, "-m", "pytest", "-s", "-q"], "cwd": ".", "timeout_sec": 30}},
    )
    sn2 = await svc.capture_snapshot_and_start_review(room_id=rid2)
    rb2 = (await svc.next_step(room_id=rid2, binding=bb2, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid2, binding=bb2, request_id="rv2", task_id=rb2["task_id"], lease_id=rb2["lease_id"], stage_rev=rb2["stage_rev"],
        kind="REVIEW", payload={"snapshot_id": sn2["snapshot_id"], "review_rev": 1, "findings": [], "dispositions": [], "decision": "APPROVE", "evidence_refs": []},
    )
    # 失败测试不得通过
    chk_fail = await svc.run_verification_checks(room_id=rid2)
    assert chk_fail["passed"] is False
    assert chk_fail["checks"][0]["status"] == "FAIL"

    # 修复代码但未重审：批准后代码变动 -> 旧批准不能用于新代码，且 run_verification_checks 判 STALE
    ad2 = (await svc.next_step(room_id=rid2, binding=ba2, wait_seconds=1))["data"]
    (repo2 / "mod.py").write_text("def ok(): return True\n", encoding="utf-8")
    await svc.submit(
        room_id=rid2, binding=ba2, request_id="ad2", task_id=ad2["task_id"], lease_id=ad2["lease_id"], stage_rev=ad2["stage_rev"],
        kind="ADDRESS", payload={"summary": "fixed", "changed_paths": ["mod.py"], "replies": [], "claimed_checks": ["unit"]},
    )
    # 用新快照重新审查批准
    sn2_new = await svc.capture_snapshot_and_start_review(room_id=rid2)
    rb2_new = (await svc.next_step(room_id=rid2, binding=bb2, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid2, binding=bb2, request_id="rv2-ok", task_id=rb2_new["task_id"], lease_id=rb2_new["lease_id"], stage_rev=rb2_new["stage_rev"],
        kind="REVIEW", payload={"snapshot_id": sn2_new["snapshot_id"], "review_rev": rb2_new["meta"]["review_rev"], "findings": [], "dispositions": [], "decision": "APPROVE", "evidence_refs": []},
    )
    chk_pass = await svc.run_verification_checks(room_id=rid2)
    assert chk_pass["passed"] is True
    assert chk_pass["checks"][0]["status"] == "PASS"

    # 主持人提交报告并检查脱敏
    rep_t = (await svc.next_step(room_id=rid2, binding=ba2, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid2, binding=ba2, request_id="rep2", task_id=rep_t["task_id"], lease_id=rep_t["lease_id"], stage_rev=rep_t["stage_rev"],
        kind="REPORT", payload={"summary": "代码审查通过", "tradeoffs": [], "risks": [], "next_steps": ["合入"]},
    )
    rpt = (await svc.get_report(room_id=rid2, binding=ba2))["data"]
    assert rpt["outcome"] == "REVIEW_PASS"
    assert "secret_tok_123" not in rpt["rendered_md"]
    assert "VERIFIED" in rpt["rendered_md"]


@pytest.mark.asyncio
async def test_t12_skipped_tests_and_8_round_limit_and_stale_during_check(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())

    # 1. pytest 无测试 (exit 5 -> SKIPPED) 与测试期间代码变化 (STALE)
    repo3 = tmp_path / "r3"
    _init_repo(repo3, "def ok(): return True\n")
    (repo3 / "test_mod.py").write_text("# empty\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo3), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo3), "commit", "-m", "empty test"], check=True, capture_output=True)

    rid3, ba3, bb3 = await _setup_review(
        svc, repo3, "1203", "p3", ["unit"],
        {"unit": {"argv": [sys.executable, "-m", "pytest", "-q"], "cwd": ".", "timeout_sec": 30}},
    )
    sn3 = await svc.capture_snapshot_and_start_review(room_id=rid3)
    rb3 = (await svc.next_step(room_id=rid3, binding=bb3, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid3, binding=bb3, request_id="rv3", task_id=rb3["task_id"], lease_id=rb3["lease_id"], stage_rev=rb3["stage_rev"],
        kind="REVIEW", payload={"snapshot_id": sn3["snapshot_id"], "review_rev": 1, "findings": [], "dispositions": [], "decision": "APPROVE", "evidence_refs": []},
    )
    chk_skip = await svc.run_verification_checks(room_id=rid3)
    assert chk_skip["passed"] is False
    assert chk_skip["checks"][0]["status"] == "SKIPPED"

    # 测试期间修改代码导致快照漂移 -> STALE
    repo_stale = tmp_path / "r_stale"
    _init_repo(repo_stale, "def ok(): return True\n")
    rid_s, ba_s, bb_s = await _setup_review(
        svc, repo_stale, "1205", "p_stale", ["mutate"],
        {
            "mutate": {
                "argv": [
                    sys.executable,
                    "-c",
                    "open('mod.py','w').write('def ok(): return False\\n')",
                ],
                "cwd": ".",
            }
        },
    )
    sn_s = await svc.capture_snapshot_and_start_review(room_id=rid_s)
    rb_s = (await svc.next_step(room_id=rid_s, binding=bb_s, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid_s, binding=bb_s, request_id="rv-s", task_id=rb_s["task_id"], lease_id=rb_s["lease_id"], stage_rev=rb_s["stage_rev"],
        kind="REVIEW", payload={"snapshot_id": sn_s["snapshot_id"], "review_rev": 1, "findings": [], "dispositions": [], "decision": "APPROVE", "evidence_refs": []},
    )
    chk_stale = await svc.run_verification_checks(room_id=rid_s)
    assert chk_stale["passed"] is False
    assert chk_stale["checks"][0]["status"] == "STALE"

    # 2. 达到 8 轮审查上限输出 UNRESOLVED
    repo4 = tmp_path / "r4"
    _init_repo(repo4, "def ok(): return True\n")
    rid4, ba4, bb4 = await _setup_review(
        svc, repo4, "1204", "p4", ["unit"],
        {"unit": {"argv": [sys.executable, "-m", "pytest", "-q"], "cwd": "."}},
    )
    for r in range(1, 9):
        sn = await svc.capture_snapshot_and_start_review(room_id=rid4)
        rv = (await svc.next_step(room_id=rid4, binding=bb4, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid4, binding=bb4, request_id=f"rv-{r}", task_id=rv["task_id"], lease_id=rv["lease_id"], stage_rev=rv["stage_rev"],
            kind="REVIEW",
            payload={
                "snapshot_id": sn["snapshot_id"],
                "review_rev": rv["meta"]["review_rev"],
                "findings": [
                    {
                        "issue_id": f"F{r}",
                        "priority": "P1",
                        "path": "mod.py",
                        "symbol_or_line": "ok:1",
                        "trigger": "t",
                        "impact": "i",
                        "evidence": "e",
                        "suggestion": "s",
                    }
                ],
                "dispositions": [],
                "decision": "REQUEST_CHANGES",
                "evidence_refs": [],
            },
        )
        if r < 8:
            ad = (await svc.next_step(room_id=rid4, binding=ba4, wait_seconds=1))["data"]
            await svc.submit(
                room_id=rid4, binding=ba4, request_id=f"ad-{r}", task_id=ad["task_id"], lease_id=ad["lease_id"], stage_rev=ad["stage_rev"],
                kind="ADDRESS", payload={"summary": "next", "changed_paths": [], "replies": [], "claimed_checks": []},
            )
    st4 = (await svc.status(room_id=rid4, binding=ba4))["data"]
    assert st4["status"] == "FINALIZING"
    assert st4["outcome"] == "UNRESOLVED"

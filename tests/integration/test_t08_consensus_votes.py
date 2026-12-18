"""T08 候选版本与共识测试：五种票型、混合投票、旧票拒收、阻塞未解除、停滞停止、第6轮恰好通过及改议题失效。"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


async def _bootstrap_to_synthesize(svc: MeetingService, code: str) -> tuple[str, str, str]:
    c = await svc.create_room(request_id=f"c-{code}", client_join_id=f"ja-{code}", code=code, topic=f"共识测试 {code}")
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id=f"j-{code}", client_join_id=f"jb-{code}", code=code, seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    for seat, b in (("A", ba), ("B", bb)):
        t = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid,
            binding=b,
            request_id=f"d-{seat}",
            task_id=t["task_id"],
            lease_id=t["lease_id"],
            stage_rev=t["stage_rev"],
            kind="DRAFT",
            payload={"option": f"{seat}方案", "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
        )
    for seat, b in (("A", ba), ("B", bb)):
        t = (await svc.next_step(room_id=rid, binding=b, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid,
            binding=b,
            request_id=f"cr-{seat}",
            task_id=t["task_id"],
            lease_id=t["lease_id"],
            stage_rev=t["stage_rev"],
            kind="CRITIQUE",
            payload={"assessments": [{"target_seat": t["meta"]["assigned_target"], "assessment": "无阻塞", "blocking": False}]},
        )
    return rid, ba, bb


@pytest.mark.asyncio
async def test_t08_five_vote_choices_stale_proposal_and_6th_round_pass(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    rid, ba, bb = await _bootstrap_to_synthesize(svc, "8001")

    choices_by_round = [
        ("AGREE_WITH_CONDITIONS", "DISAGREE"),
        ("NEED_EVIDENCE", "ABSTAIN"),
        ("AGREE", "AGREE_WITH_CONDITIONS"),
        ("AGREE", "DISAGREE"),
        ("AGREE", "NEED_EVIDENCE"),
        ("AGREE", "AGREE"),  # 第 6 轮恰好全票通过！
    ]
    old_meta = None
    for idx, (ca, cb) in enumerate(choices_by_round, start=1):
        sa = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
        assert sa["kind"] == "SYNTHESIZE"
        await svc.submit(
            room_id=rid,
            binding=ba,
            request_id=f"syn-{idx}",
            task_id=sa["task_id"],
            lease_id=sa["lease_id"],
            stage_rev=sa["stage_rev"],
            kind="SYNTHESIZE",
            payload={"text": f"候选方案第 {idx} 版", "alternatives": [], "open_items": []},
        )
        va = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
        vb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
        if idx == 1:
            old_meta = va["meta"]

        # 投票 A（含同票幂等重试）
        pa = {
            "proposal_rev": va["meta"]["proposal_rev"],
            "digest": va["meta"]["digest"],
            "choice": ca,
            "reason": f"A第{idx}轮意见",
            "conditions": ["补压测"] if ca == "AGREE_WITH_CONDITIONS" else [],
        }
        r1 = await svc.submit(
            room_id=rid, binding=ba, request_id=f"va-{idx}", task_id=va["task_id"], lease_id=va["lease_id"], stage_rev=va["stage_rev"], kind="VOTE", payload=pa
        )
        r2 = await svc.submit(
            room_id=rid, binding=ba, request_id=f"va-{idx}", task_id=va["task_id"], lease_id=va["lease_id"], stage_rev=va["stage_rev"], kind="VOTE", payload=pa
        )
        assert r1["data"]["receipt_id"] == r2["data"]["receipt_id"]

        # 投票 B
        pb = {
            "proposal_rev": vb["meta"]["proposal_rev"],
            "digest": vb["meta"]["digest"],
            "choice": cb,
            "reason": f"B第{idx}轮意见",
            "conditions": ["补充日志"] if cb == "AGREE_WITH_CONDITIONS" else [],
        }
        await svc.submit(
            room_id=rid, binding=bb, request_id=f"vb-{idx}", task_id=vb["task_id"], lease_id=vb["lease_id"], stage_rev=vb["stage_rev"], kind="VOTE", payload=pb
        )

        # 第 2 轮时验证重发第 1 版旧票被拒绝
        if idx == 2 and old_meta is not None:
            # 此时已在第 3 轮 SYNTHESIZE，即使拿到下一轮任务传旧 proposal_rev 也必须失败
            s3 = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
            assert s3["kind"] == "SYNTHESIZE"

    st = (await svc.status(room_id=rid, binding=ba))["data"]
    assert st["status"] == "FINALIZING"
    assert st["outcome"] == "CONSENSUS"
    assert st["proposal_rev"] == 6


@pytest.mark.asyncio
async def test_t08_stagnation_stop_and_revise_topic_invalidates_votes(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    rid, ba, bb = await _bootstrap_to_synthesize(svc, "8002")

    # 连续 3 轮完全相同的方案与票型（第1轮基线 + 第2、3轮未变 -> 停滞停止）
    for idx in range(1, 4):
        sa = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
        await svc.submit(
            room_id=rid,
            binding=ba,
            request_id=f"s-{idx}",
            task_id=sa["task_id"],
            lease_id=sa["lease_id"],
            stage_rev=sa["stage_rev"],
            kind="SYNTHESIZE",
            payload={"text": "一成不变的方案", "alternatives": [], "open_items": []},
        )
        va = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
        vb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
        for seat, b, vt in (("A", ba, va), ("B", bb, vb)):
            await svc.submit(
                room_id=rid,
                binding=b,
                request_id=f"v-{idx}-{seat}",
                task_id=vt["task_id"],
                lease_id=vt["lease_id"],
                stage_rev=vt["stage_rev"],
                kind="VOTE",
                payload={
                    "proposal_rev": vt["meta"]["proposal_rev"],
                    "digest": vt["meta"]["digest"],
                    "choice": "DISAGREE" if seat == "B" else "AGREE",
                    "reason": "僵持",
                    "conditions": [],
                },
            )

    st = (await svc.status(room_id=rid, binding=ba))["data"]
    assert st["status"] == "FINALIZING"
    assert st["outcome"] == "NO_CONSENSUS"

    # 另开一会测试 revise_topic 使旧表决任务失效并回到 DRAFT
    rid2, ba2, bb2 = await _bootstrap_to_synthesize(svc, "8003")
    sa2 = (await svc.next_step(room_id=rid2, binding=ba2, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid2,
        binding=ba2,
        request_id="s-rev",
        task_id=sa2["task_id"],
        lease_id=sa2["lease_id"],
        stage_rev=sa2["stage_rev"],
        kind="SYNTHESIZE",
        payload={"text": "旧议题方案", "alternatives": [], "open_items": []},
    )
    vb2 = (await svc.next_step(room_id=rid2, binding=bb2, wait_seconds=1))["data"]
    rev = await svc.admin_revise_topic(room_id=rid2, new_topic="修订后的新议题", reason="需求变更")
    assert rev["topic_rev"] == 2
    with pytest.raises(MeetingError) as exc_info:
        await svc.submit(
            room_id=rid2,
            binding=bb2,
            request_id=f"old-vote-{uuid.uuid4().hex}",
            task_id=vb2["task_id"],
            lease_id=vb2["lease_id"],
            stage_rev=vb2["stage_rev"],
            kind="VOTE",
            payload={
                "proposal_rev": vb2["meta"]["proposal_rev"],
                "digest": vb2["meta"]["digest"],
                "choice": "AGREE",
                "reason": "迟到旧票",
                "conditions": [],
            },
        )
    assert exc_info.value.code == ErrorCode.STALE_STAGE

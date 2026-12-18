"""T07 独立提案与交叉评估测试：隐私隔离、一次揭晓、轮转互评、回应与关闭闭环。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig


@pytest.mark.asyncio
async def test_t07_draft_privacy_and_critique_respond_resolve_loop(tmp_path: Path) -> None:
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    c = await svc.create_room(
        request_id="c1",
        client_join_id="ja",
        code="7001",
        topic="在线状态维护",
        seats=[
            {"seat": "A", "role": "host"},
            {"seat": "B", "role": "architect"},
            {"seat": "C", "role": "business_reviewer"},
        ],
    )
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="jb", client_join_id="jb", code="7001", seat="B"))["data"]["binding"]
    bc = (await svc.join_room(request_id="jc", client_join_id="jc", code="7001", seat="C"))["data"]["binding"]

    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")
    await svc.ready(room_id=rid, binding=bc, request_id="rc")

    # A 和 B 先提交 DRAFT，B 带有私有标记，C 暂不提交
    na = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    nb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid,
        binding=ba,
        request_id="da",
        task_id=na["task_id"],
        lease_id=na["lease_id"],
        stage_rev=na["stage_rev"],
        kind="DRAFT",
        payload={"option": "Redis TTL", "basis": "简单", "tradeoffs": "", "risks": [], "unknowns": []},
    )
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="db",
        task_id=nb["task_id"],
        lease_id=nb["lease_id"],
        stage_rev=nb["stage_rev"],
        kind="DRAFT",
        payload={
            "option": "SECRET_MARKER_B_WS_HEARTBEAT",
            "basis": "实时性强",
            "tradeoffs": "",
            "risks": [],
            "unknowns": [],
        },
    )

    # 揭晓前在 A、C 的历史以及未公开查询中均不得出现 SECRET_MARKER_B_WS_HEARTBEAT
    hist_a = json.dumps(await svc.history(room_id=rid, binding=ba), ensure_ascii=False)
    hist_c = json.dumps(await svc.history(room_id=rid, binding=bc), ensure_ascii=False)
    assert "SECRET_MARKER_B_WS_HEARTBEAT" not in hist_a
    assert "SECRET_MARKER_B_WS_HEARTBEAT" not in hist_c

    # C 的任务中也不应包含 B 的草案
    nc = (await svc.next_step(room_id=rid, binding=bc, wait_seconds=1))["data"]
    assert "SECRET_MARKER_B_WS_HEARTBEAT" not in json.dumps(nc, ensure_ascii=False)

    # C 提交后，全员一次公开并进入 CRITIQUE
    await svc.submit(
        room_id=rid,
        binding=bc,
        request_id="dc",
        task_id=nc["task_id"],
        lease_id=nc["lease_id"],
        stage_rev=nc["stage_rev"],
        kind="DRAFT",
        payload={"option": "混合心跳+事件", "basis": "平衡成本", "tradeoffs": "", "risks": [], "unknowns": []},
    )
    hist_a_after = json.dumps(await svc.history(room_id=rid, binding=ba), ensure_ascii=False)
    assert "SECRET_MARKER_B_WS_HEARTBEAT" in hist_a_after

    # 轮转互评：B 对 A 提出一个阻塞问题
    ca = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    cb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    cc = (await svc.next_step(room_id=rid, binding=bc, wait_seconds=1))["data"]
    assert ca["kind"] == cb["kind"] == cc["kind"] == "CRITIQUE"
    assert {ca["meta"]["assigned_target"], cb["meta"]["assigned_target"], cc["meta"]["assigned_target"]} == {"A", "B", "C"}

    await svc.submit(
        room_id=rid,
        binding=ba,
        request_id="ca",
        task_id=ca["task_id"],
        lease_id=ca["lease_id"],
        stage_rev=ca["stage_rev"],
        kind="CRITIQUE",
        payload={"assessments": [{"target_seat": "B", "assessment": "认可", "blocking": False}]},
    )
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="cb",
        task_id=cb["task_id"],
        lease_id=cb["lease_id"],
        stage_rev=cb["stage_rev"],
        kind="CRITIQUE",
        payload={
            "assessments": [
                {"target_seat": "A", "issue_id": "D1", "assessment": "TTL 存在 30s 假在线窗口", "blocking": True}
            ]
        },
    )
    await svc.submit(
        room_id=rid,
        binding=bc,
        request_id="cc",
        task_id=cc["task_id"],
        lease_id=cc["lease_id"],
        stage_rev=cc["stage_rev"],
        kind="CRITIQUE",
        payload={"assessments": [{"target_seat": "A", "assessment": "业务可接受 5s 窗口", "blocking": False}]},
    )

    # A 收到 RESPOND，回应 D1 后 B 收到 RESOLVE 确认关闭，随后进入 SYNTHESIZE
    ra_task = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert ra_task["kind"] == "RESPOND"
    await svc.submit(
        room_id=rid,
        binding=ba,
        request_id="respa",
        task_id=ra_task["task_id"],
        lease_id=ra_task["lease_id"],
        stage_rev=ra_task["stage_rev"],
        kind="RESPOND",
        payload={"responses": [{"issue_id": "D1", "action": "ACCEPT", "reason": "同意改为 5s 心跳+断线事件"}]},
    )

    rb_resolve = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert rb_resolve["kind"] == "RESOLVE"
    await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="resvb",
        task_id=rb_resolve["task_id"],
        lease_id=rb_resolve["lease_id"],
        stage_rev=rb_resolve["stage_rev"],
        kind="RESOLVE",
        payload={"issue_id": "D1", "decision": "CLOSE", "reason": "已采纳修改"},
    )

    synth = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert synth["kind"] == "SYNTHESIZE"

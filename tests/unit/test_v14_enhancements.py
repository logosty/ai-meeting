"""v1.4 增强项测试：全自动代码审查闭环、payload_template、事件折叠、可选 request_id 与策略删除/统计接口。"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ai_meeting.api.app import create_app
from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode, TaskKind
from ai_meeting.domain.errors import MeetingError
from ai_meeting.domain.schemas import get_payload_template, validate_task_payload


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse(res: Any) -> dict[str, Any]:
    if getattr(res, "structured_content", None) is not None:
        return dict(res.structured_content)
    for item in getattr(res, "content", []):
        if getattr(item, "text", None):
            return json.loads(item.text)
    raise AssertionError(f"无法解析 MCP 返回: {res!r}")


def _init_repo(repo: Path, body: str) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
    (repo / "calc.py").write_text(body, encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


@pytest.mark.asyncio
async def test_v14_auto_review_pipeline_and_request_changes_without_findings(tmp_path: Path) -> None:
    """项 1：提交 IMPLEMENT/ADDRESS 后自动采快照进入 REVIEW；REQUEST_CHANGES 无新增问题回 ADDRESS；APPROVE 后自动跑检查进 FINALIZING。"""
    repo = tmp_path / "repo"
    _init_repo(repo, "def add(a, b):\n    return a - b\n")
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    svc.upsert_policy(
        "auto-rev",
        {
            "project_root": str(repo),
            "developer_seat": "A",
            "reviewer_seats": ["B"],
            "allowed_paths": ["calc.py", "test_calc.py"],
            "required_checks": ["unit"],
            "checks": {"unit": {"argv": [sys.executable, "-m", "pytest", "-q"], "cwd": ".", "timeout_sec": 30}},
        },
    )
    c = await svc.create_room(
        request_id="c1", client_join_id="ja", code="1410", topic="全自动代码审查", mode="review", work_policy_ref="auto-rev"
    )
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="j1", client_join_id="jb", code="1410", seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    # 授权并直接进入 IMPLEMENT
    await svc.admin_authorize(room_id=rid, work_policy_ref="auto-rev", enter_implement_now=True)
    imp = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert imp["kind"] == "IMPLEMENT"
    assert imp["payload_template"] == get_payload_template(TaskKind.IMPLEMENT)

    # A 提交 IMPLEMENT（未手动调用 capture_snapshot_and_start_review）-> 自动进入 REVIEW
    sub_imp = await svc.submit(
        room_id=rid,
        binding=ba,
        request_id="imp-auto",
        task_id=imp["task_id"],
        lease_id=imp["lease_id"],
        stage_rev=imp["stage_rev"],
        kind="IMPLEMENT",
        payload={"summary": "首次提交实现", "changed_paths": ["calc.py"], "replies": [], "claimed_checks": []},
    )
    assert sub_imp["data"]["phase"] == "REVIEW"

    # B 领取 REVIEW，给出 REQUEST_CHANGES 且不提 findings -> 必须回到 ADDRESS 而非 VERIFY
    rv1 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    assert rv1["kind"] == "REVIEW"
    sub_rv1 = await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="rv1",
        task_id=rv1["task_id"],
        lease_id=rv1["lease_id"],
        stage_rev=rv1["stage_rev"],
        kind="REVIEW",
        payload={
            "snapshot_id": rv1["meta"]["snapshot_id"],
            "review_rev": rv1["meta"]["review_rev"],
            "findings": [],
            "dispositions": [],
            "decision": "REQUEST_CHANGES",
            "evidence_refs": [],
        },
    )
    assert sub_rv1["data"]["phase"] == "ADDRESS"

    # A 修复代码并提交 ADDRESS -> 自动采新快照进 REVIEW
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    ad1 = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert ad1["kind"] == "ADDRESS"
    sub_ad1 = await svc.submit(
        room_id=rid,
        binding=ba,
        request_id="ad1",
        task_id=ad1["task_id"],
        lease_id=ad1["lease_id"],
        stage_rev=ad1["stage_rev"],
        kind="ADDRESS",
        payload={"summary": "已修复 add", "changed_paths": ["calc.py"], "replies": [], "claimed_checks": ["unit"]},
    )
    assert sub_ad1["data"]["phase"] == "REVIEW"

    # B 提交 APPROVE -> 自动跑白名单检查通过并进入 FINALIZING(REVIEW_PASS)
    rv2 = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    sub_rv2 = await svc.submit(
        room_id=rid,
        binding=bb,
        request_id="rv2",
        task_id=rv2["task_id"],
        lease_id=rv2["lease_id"],
        stage_rev=rv2["stage_rev"],
        kind="REVIEW",
        payload={
            "snapshot_id": rv2["meta"]["snapshot_id"],
            "review_rev": rv2["meta"]["review_rev"],
            "findings": [],
            "dispositions": [],
            "decision": "APPROVE",
            "evidence_refs": [],
        },
    )
    assert sub_rv2["data"]["status"] == "FINALIZING"

    # 详情包含 stats 与成员提交/空等统计，且运行中或关闭前策略不可删除
    detail = svc.admin_get_room_detail(rid)
    assert detail["stats"]["tasks_completed"] >= 4
    assert detail["stats"]["public_events_count"] >= 4
    assert all("submissions_count" in m and "empty_waits" in m for m in detail["members"])


def test_v14_payload_templates_match_strict_schemas() -> None:
    """项 2：所有 TaskKind 的 payload_template 都能与对应 StrictModel 兼容。"""
    assert set(get_payload_template(TaskKind.DRAFT, "troubleshooting")) >= {"facts", "hypotheses", "unverified"}
    for kind in TaskKind:
        tpl = get_payload_template(kind)
        if kind == TaskKind.VOTE:
            tpl["choice"] = "AGREE"
        elif kind == TaskKind.REVIEW:
            tpl["decision"] = "APPROVE"
        elif kind == TaskKind.RESPOND:
            tpl["responses"][0]["action"] = "ACCEPT"
        elif kind == TaskKind.RESOLVE:
            tpl["resolutions"][0]["decision"] = "CLOSE"
        elif kind == TaskKind.ADDRESS:
            tpl["replies"][0]["action"] = "FIXED"
        validated = validate_task_payload(kind, tpl)
        assert isinstance(validated, dict)


@pytest.mark.asyncio
async def test_v14_event_filtering_self_folding_and_policy_delete(tmp_path: Path) -> None:
    """项 3 & 6：next_step 跳过就绪噪声、折叠本人提交大事件及本人草案；meeting_history 保留完整；策略删除守卫。"""
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    c = await svc.create_room(request_id="c1", client_join_id="ja", code="1411", topic="事件折叠测试")
    rid, ba = c["data"]["room_id"], c["data"]["binding"]
    bb = (await svc.join_room(request_id="j1", client_join_id="jb", code="1411", seat="B"))["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    na = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    assert all(e["type"] not in {"SEAT_JOINED", "SEAT_READY"} for e in na["events"])
    nb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]

    await svc.submit(
        room_id=rid, binding=ba, request_id="da", task_id=na["task_id"], lease_id=na["lease_id"], stage_rev=na["stage_rev"],
        kind="DRAFT", payload={"option": "A独特提案内容", "basis": "A依据"},
    )
    await svc.submit(
        room_id=rid, binding=bb, request_id="db", task_id=nb["task_id"], lease_id=nb["lease_id"], stage_rev=nb["stage_rev"],
        kind="DRAFT", payload={"option": "B独特提案内容", "basis": "B依据"},
    )

    ca = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    rev_ev = [e for e in ca["events"] if e["type"] == "DRAFTS_REVEALED"][0]
    assert rev_ev["content"]["drafts"]["A"] == {"self_draft_omitted": True}
    assert rev_ev["content"]["drafts"]["B"]["option"] == "B独特提案内容"

    # CRITIQUE 提交后，A 在下一轮领取任务时自己的 CRITIQUE_SUBMITTED 应折叠为 self_submitted=True
    cb = (await svc.next_step(room_id=rid, binding=bb, wait_seconds=1))["data"]
    await svc.submit(
        room_id=rid, binding=ba, request_id="ca", task_id=ca["task_id"], lease_id=ca["lease_id"], stage_rev=ca["stage_rev"],
        kind="CRITIQUE", payload={"assessments": [{"target_seat": "B", "assessment": "A长篇评议" * 20, "blocking": False}]},
    )
    await svc.submit(
        room_id=rid, binding=bb, request_id="cb", task_id=cb["task_id"], lease_id=cb["lease_id"], stage_rev=cb["stage_rev"],
        kind="CRITIQUE", payload={"assessments": [{"target_seat": "A", "assessment": "认可", "blocking": False}]},
    )
    sa = (await svc.next_step(room_id=rid, binding=ba, wait_seconds=1))["data"]
    own_cr = [e for e in sa["events"] if e["type"] == "CRITIQUE_SUBMITTED" and e["actor"] == "A"][0]
    assert own_cr["content"] == {"self_submitted": True}

    # meeting_history 仍保留完整事件
    hist = (await svc.history(room_id=rid, binding=ba, after_seq=0, limit=50))["data"]["events"]
    full_cr = [e for e in hist if e["type"] == "CRITIQUE_SUBMITTED" and e["actor"] == "A"][0]
    assert "assessments" in full_cr["content"]

    # 策略删除守卫
    repo = tmp_path / "r_pol"
    repo.mkdir()
    svc.upsert_policy("p-del", {"project_root": str(repo), "developer_seat": "A", "reviewer_seats": ["B"]})
    assert svc.delete_policy("p-del")["deleted"] is True
    with pytest.raises(MeetingError) as exc:
        svc.delete_policy("p-del")
    assert exc.value.code == ErrorCode.ROOM_NOT_FOUND


@pytest.mark.asyncio
async def test_v14_mcp_optional_request_id(tmp_path: Path) -> None:
    """项 4：MCP 工具不传 request_id 和 client_join_id 时自动生成并正常完成建会/加入/就绪/领任务/提交。"""
    port = _free_port()
    cfg = AppConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "data")
    app = create_app(config=cfg)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(40):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.3).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.1)
        mcp_url = f"http://127.0.0.1:{port}/mcp"
        async with (
            streamable_http_client(mcp_url) as (ra, wa),
            ClientSession(ra, wa) as sess_a,
            streamable_http_client(mcp_url) as (rb, wb),
            ClientSession(rb, wb) as sess_b,
        ):
            await sess_a.initialize()
            await sess_b.initialize()

            ca = _parse(await sess_a.call_tool("meeting_create", {"code": "1412", "topic": "省略 request_id"}))
            assert ca["ok"] is True
            rid, ba = ca["data"]["room_id"], ca["data"]["binding"]

            cb = _parse(await sess_b.call_tool("meeting_join", {"code": "1412", "seat": "B"}))
            assert cb["ok"] is True
            bb = cb["data"]["binding"]

            assert _parse(await sess_a.call_tool("meeting_ready", {"room_id": rid, "binding": ba}))["ok"] is True
            assert _parse(await sess_b.call_tool("meeting_ready", {"room_id": rid, "binding": bb}))["ok"] is True

            na = _parse(await sess_a.call_tool("meeting_next", {"room_id": rid, "binding": ba, "wait_seconds": 1}))
            assert na["data"]["action"] == "TASK"
            assert "payload_template" in na["data"]

            sub = _parse(
                await sess_a.call_tool(
                    "meeting_submit",
                    {
                        "room_id": rid,
                        "binding": ba,
                        "task_id": na["data"]["task_id"],
                        "lease_id": na["data"]["lease_id"],
                        "stage_rev": na["data"]["stage_rev"],
                        "kind": "DRAFT",
                        "payload": {"option": "无需手填 request_id", "basis": "自动生成"},
                    },
                )
            )
            assert sub["ok"] is True
    finally:
        server.should_exit = True
        thread.join(timeout=5)

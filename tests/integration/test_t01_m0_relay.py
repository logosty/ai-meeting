"""T01 集成测试：验证 MCP 服务连续 3 次双人自动接力无串席、无重复提交并正确退出。"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import uuid
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ai_meeting.api.app import create_app
from ai_meeting.config import AppConfig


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


def _payload_for(seat: str, kind: str, meta: dict[str, Any]) -> dict[str, Any]:
    if kind == "DRAFT":
        return {"option": f"{seat}方案", "basis": "依据", "tradeoffs": "权衡", "risks": [], "unknowns": []}
    if kind == "CRITIQUE":
        return {
            "assessments": [
                {
                    "target_seat": meta.get("assigned_target", "A" if seat == "B" else "B"),
                    "assessment": "合理",
                    "blocking": False,
                }
            ]
        }
    if kind == "SYNTHESIZE":
        return {"text": "综合结论", "alternatives": [], "open_items": []}
    if kind == "VOTE":
        return {
            "proposal_rev": meta["proposal_rev"],
            "digest": meta["digest"],
            "choice": "AGREE",
            "reason": "同意",
            "conditions": [],
        }
    if kind == "REPORT":
        return {"summary": "会议总结", "tradeoffs": [], "risks": [], "next_steps": [], "event_refs": []}
    raise AssertionError(f"未知类型: {kind}")


@pytest.mark.asyncio
async def test_t01_three_consecutive_relays(tmp_path) -> None:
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
        else:
            pytest.fail("测试服务未能在预期时间内就绪")

        mcp_url = f"http://127.0.0.1:{port}/mcp"
        for idx in range(1, 4):
            code = f"900{idx}"
            async with (
                streamable_http_client(mcp_url) as (ra, wa),
                ClientSession(ra, wa) as sa,
                streamable_http_client(mcp_url) as (rb, wb),
                ClientSession(rb, wb) as sb,
            ):
                await sa.initialize()
                await sb.initialize()

                c_res = _parse(
                    await sa.call_tool(
                        "meeting_create",
                        {
                            "request_id": f"c-{uuid.uuid4().hex}",
                            "client_join_id": f"ja-{uuid.uuid4().hex}",
                            "code": code,
                            "topic": f"测试议题 {idx}",
                            "seats": [{"seat": "A", "role": "host"}, {"seat": "B", "role": "reviewer"}],
                            "self_seat": "A",
                        },
                    )
                )
                assert c_res["ok"] is True
                room_id = c_res["data"]["room_id"]
                bind_a = c_res["data"]["binding"]

                j_res = _parse(
                    await sb.call_tool(
                        "meeting_join",
                        {
                            "request_id": f"j-{uuid.uuid4().hex}",
                            "client_join_id": f"jb-{uuid.uuid4().hex}",
                            "code": code,
                            "seat": "B",
                        },
                    )
                )
                assert j_res["ok"] is True
                bind_b = j_res["data"]["binding"]
                assert bind_a != bind_b

                assert _parse(
                    await sa.call_tool(
                        "meeting_ready",
                        {"room_id": room_id, "binding": bind_a, "request_id": f"ra-{uuid.uuid4().hex}"},
                    )
                )["ok"]
                assert _parse(
                    await sb.call_tool(
                        "meeting_ready",
                        {"room_id": room_id, "binding": bind_b, "request_id": f"rb-{uuid.uuid4().hex}"},
                    )
                )["data"]["all_ready"]

                events_order: list[tuple[str, str]] = []
                acks: set[str] = set()

                async def run_member(seat: str, sess: ClientSession, binding: str) -> None:
                    cursor = 0
                    while True:
                        nxt = _parse(
                            await sess.call_tool(
                                "meeting_next",
                                {"room_id": room_id, "binding": binding, "wait_seconds": 3, "cursor": cursor},
                            )
                        )
                        assert nxt["ok"] is True
                        d = nxt["data"]
                        if d["action"] == "WAIT":
                            await asyncio.sleep(0.05)
                            continue
                        if d["action"] == "END":
                            ack = _parse(
                                await sess.call_tool(
                                    "meeting_ack_end",
                                    {
                                        "room_id": room_id,
                                        "binding": binding,
                                        "request_id": f"ack-{uuid.uuid4().hex}",
                                    },
                                )
                            )
                            assert ack["ok"] and ack["data"]["stop_polling"] is True
                            acks.add(seat)
                            break
                        assert d["action"] == "TASK"
                        cursor = d["next_cursor"]
                        sub = _parse(
                            await sess.call_tool(
                                "meeting_submit",
                                {
                                    "room_id": room_id,
                                    "binding": binding,
                                    "request_id": f"sub-{uuid.uuid4().hex}",
                                    "task_id": d["task_id"],
                                    "lease_id": d["lease_id"],
                                    "stage_rev": d["stage_rev"],
                                    "kind": d["kind"],
                                    "payload": _payload_for(seat, d["kind"], d.get("meta", {})),
                                },
                            )
                        )
                        assert sub["ok"] is True, f"{seat} submit failed: {sub}"
                        events_order.append((seat, d["kind"]))

                await asyncio.gather(run_member("A", sa, bind_a), run_member("B", sb, bind_b))
                assert len(events_order) == 8
                assert acks == {"A", "B"}
    finally:
        server.should_exit = True
        thread.join(timeout=5)

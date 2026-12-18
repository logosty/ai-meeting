"""T02 协议级传输测试：Streamable HTTP、Stdio 转接器、单连接多身份与 WAIT/HOLD 恢复。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
import uuid
from typing import Any

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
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
async def test_t02_stdio_bridge_and_http_cross_transport_relay(tmp_path) -> None:
    """验证 Stdio 转接器与 Streamable HTTP 客户端接入同一服务完成跨传输接力，并测试单连接多身份与 HOLD 恢复。"""
    port = _free_port()
    cfg = AppConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "data", max_empty_waits=2)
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
            pytest.fail("测试服务未就绪")

        mcp_url = f"http://127.0.0.1:{port}/mcp"
        stdio_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ai_meeting.mcp.stdio_bridge"],
            env={**os.environ, "AI_MEETING_MCP_URL": mcp_url},
        )

        async with (
            streamable_http_client(mcp_url) as (ra, wa),
            ClientSession(ra, wa) as sess_a,
            stdio_client(stdio_params) as (rb, wb),
            ClientSession(rb, wb) as sess_b,
        ):
            await sess_a.initialize()
            await sess_b.initialize()

            tools_b = await sess_b.list_tools()
            tool_names = {t.name for t in tools_b.tools}
            assert {"meeting_create", "meeting_join", "meeting_next", "meeting_submit"}.issubset(tool_names)

            c_res = _parse(
                await sess_a.call_tool(
                    "meeting_create",
                    {
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "client_join_id": f"ja-{uuid.uuid4().hex}",
                        "code": "2001",
                        "topic": "跨传输接力测试",
                    },
                )
            )
            room_id = c_res["data"]["room_id"]
            bind_a = c_res["data"]["binding"]

            # 在尚未就绪时测试 WAIT -> HOLD -> meeting_ready 重置
            w1 = _parse(await sess_a.call_tool("meeting_next", {"room_id": room_id, "binding": bind_a, "wait_seconds": 1}))
            assert w1["data"]["action"] == "WAIT"
            h1 = _parse(await sess_a.call_tool("meeting_next", {"room_id": room_id, "binding": bind_a, "wait_seconds": 1}))
            assert h1["data"]["action"] == "HOLD"

            j_res = _parse(
                await sess_b.call_tool(
                    "meeting_join",
                    {
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "client_join_id": f"jb-{uuid.uuid4().hex}",
                        "code": "2001",
                        "seat": "B",
                    },
                )
            )
            bind_b = j_res["data"]["binding"]

            assert _parse(
                await sess_a.call_tool(
                    "meeting_ready", {"room_id": room_id, "binding": bind_a, "request_id": f"r-{uuid.uuid4().hex}"}
                )
            )["ok"]
            assert _parse(
                await sess_b.call_tool(
                    "meeting_ready", {"room_id": room_id, "binding": bind_b, "request_id": f"r-{uuid.uuid4().hex}"}
                )
            )["data"]["all_ready"]

            async def loop_member(sess: ClientSession, binding: str, tag: str) -> list[str]:
                done: list[str] = []
                while True:
                    nxt = _parse(
                        await sess.call_tool("meeting_next", {"room_id": room_id, "binding": binding, "wait_seconds": 2})
                    )
                    act = nxt["data"]["action"]
                    if act == "WAIT":
                        await asyncio.sleep(0.05)
                        continue
                    if act == "END":
                        await sess.call_tool(
                            "meeting_ack_end",
                            {"room_id": room_id, "binding": binding, "request_id": f"r-{uuid.uuid4().hex}"},
                        )
                        done.append(f"{tag}:END")
                        return done
                    assert act == "TASK", f"意外动作: {nxt}"
                    d = nxt["data"]
                    sub = _parse(
                        await sess.call_tool(
                            "meeting_submit",
                            {
                                "room_id": room_id,
                                "binding": binding,
                                "request_id": f"r-{uuid.uuid4().hex}",
                                "task_id": d["task_id"],
                                "lease_id": d["lease_id"],
                                "stage_rev": d["stage_rev"],
                                "kind": d["kind"],
                                "payload": _payload_for(tag, d["kind"], d.get("meta", {})),
                            },
                        )
                    )
                    assert sub["ok"]
                    done.append(f"{tag}:{d['kind']}")

            res_a, res_b = await asyncio.gather(
                loop_member(sess_a, bind_a, "A"),
                loop_member(sess_b, bind_b, "B"),
            )
            assert res_a == ["A:DRAFT", "A:CRITIQUE", "A:SYNTHESIZE", "A:VOTE", "A:REPORT", "A:END"]
            assert res_b == ["B:DRAFT", "B:CRITIQUE", "B:VOTE", "B:END"]

        # 同一连接模拟两个身份，确认完全按 binding 隔离不串席
        async with streamable_http_client(mcp_url) as (r_shared, w_shared), ClientSession(r_shared, w_shared) as shared:
            await shared.initialize()
            c2 = _parse(
                await shared.call_tool(
                    "meeting_create",
                    {
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "client_join_id": f"jsa-{uuid.uuid4().hex}",
                        "code": "2002",
                        "topic": "同连接双身份隔离",
                    },
                )
            )
            r2 = c2["data"]["room_id"]
            ba2 = c2["data"]["binding"]
            j2 = _parse(
                await shared.call_tool(
                    "meeting_join",
                    {
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "client_join_id": f"jsb-{uuid.uuid4().hex}",
                        "code": "2002",
                        "seat": "B",
                    },
                )
            )
            bb2 = j2["data"]["binding"]
            await shared.call_tool("meeting_ready", {"room_id": r2, "binding": ba2, "request_id": f"r-{uuid.uuid4().hex}"})
            await shared.call_tool("meeting_ready", {"room_id": r2, "binding": bb2, "request_id": f"r-{uuid.uuid4().hex}"})
            na = _parse(await shared.call_tool("meeting_next", {"room_id": r2, "binding": ba2, "wait_seconds": 1}))
            nb = _parse(await shared.call_tool("meeting_next", {"room_id": r2, "binding": bb2, "wait_seconds": 1}))
            assert na["data"]["action"] == "TASK" and na["data"]["kind"] == "DRAFT"
            assert nb["data"]["action"] == "TASK" and nb["data"]["kind"] == "DRAFT"
            assert na["data"]["task_id"] != nb["data"]["task_id"]
    finally:
        server.should_exit = True
        thread.join(timeout=5)

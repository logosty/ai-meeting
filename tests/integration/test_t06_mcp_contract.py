"""T06 统一工具契约与参会规则测试。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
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


@pytest.mark.asyncio
async def test_t06_13_tools_contract_shared_connection_and_cli(tmp_path) -> None:
    port = _free_port()
    data_dir = tmp_path / "data"
    cfg = AppConfig(host="127.0.0.1", port=port, data_dir=data_dir)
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
        async with (
            streamable_http_client(mcp_url) as (ra, wa),
            ClientSession(ra, wa) as sess_a,
            streamable_http_client(mcp_url) as (rb, wb),
            ClientSession(rb, wb) as sess_b,
        ):
            await sess_a.initialize()
            await sess_b.initialize()

            # 1. 验证全部 13 个工具已注册
            tools = {t.name for t in (await sess_a.list_tools()).tools}
            expected_13 = {
                "meeting_create",
                "meeting_join",
                "meeting_ready",
                "meeting_control",
                "meeting_status",
                "meeting_next",
                "meeting_renew",
                "meeting_submit",
                "meeting_message",
                "meeting_history",
                "meeting_report",
                "meeting_leave",
                "meeting_ack_end",
            }
            expected_chat_tools = {
                "chat_join",
                "chat_wait",
                "chat_send",
                "chat_contact",
                "chat_status",
                "chat_leave",
            }
            assert expected_13.issubset(tools)
            assert expected_chat_tools.issubset(tools)

            # 2. 创建与加入（独立连接）
            ca = _parse(
                await sess_a.call_tool(
                    "meeting_create",
                    {
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "client_join_id": f"ja-{uuid.uuid4().hex}",
                        "code": "6001",
                        "topic": "契约验证",
                    },
                )
            )
            rid = ca["data"]["room_id"]
            ba = ca["data"]["binding"]
            jb = _parse(
                await sess_b.call_tool(
                    "meeting_join",
                    {
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "client_join_id": f"jb-{uuid.uuid4().hex}",
                        "code": "6001",
                        "seat": "B",
                    },
                )
            )
            bb = jb["data"]["binding"]

            # 3. 用同一连接 sess_a 先操作 B 再操作 A，确认不依赖“上一个调用者”
            await sess_a.call_tool(
                "meeting_ready", {"room_id": rid, "binding": bb, "request_id": f"r-{uuid.uuid4().hex}"}
            )
            await sess_a.call_tool(
                "meeting_ready", {"room_id": rid, "binding": ba, "request_id": f"r-{uuid.uuid4().hex}"}
            )

            # DRAFT 阶段禁止自由广播消息
            msg_err = _parse(
                await sess_a.call_tool(
                    "meeting_message",
                    {"room_id": rid, "binding": bb, "request_id": f"r-{uuid.uuid4().hex}", "text": "抢跑"},
                )
            )
            assert msg_err["ok"] is False and msg_err["error"]["code"] == "FORBIDDEN"

            # 领 B 任务，尝试提交越权字段与超 32KiB 均被拒绝
            nb = _parse(await sess_a.call_tool("meeting_next", {"room_id": rid, "binding": bb, "wait_seconds": 1}))
            db = nb["data"]
            extra_err = _parse(
                await sess_a.call_tool(
                    "meeting_submit",
                    {
                        "room_id": rid,
                        "binding": bb,
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "task_id": db["task_id"],
                        "lease_id": db["lease_id"],
                        "stage_rev": db["stage_rev"],
                        "kind": "DRAFT",
                        "payload": {"option": "x", "basis": "y", "is_admin": True},
                    },
                )
            )
            assert extra_err["ok"] is False and extra_err["error"]["code"] == "INVALID_PAYLOAD"

            big_err = _parse(
                await sess_a.call_tool(
                    "meeting_submit",
                    {
                        "room_id": rid,
                        "binding": bb,
                        "request_id": f"r-{uuid.uuid4().hex}",
                        "task_id": db["task_id"],
                        "lease_id": db["lease_id"],
                        "stage_rev": db["stage_rev"],
                        "kind": "DRAFT",
                        "payload": {"option": "a" * 35000, "basis": "y"},
                    },
                )
            )
            assert big_err["ok"] is False and big_err["error"]["code"] == "INVALID_PAYLOAD"

            # CLI room-status & room-stop 验证
            env = {**os.environ, "AI_MEETING_DATA_DIR": str(data_dir)}
            st_out = subprocess.check_output(
                [sys.executable, "-m", "ai_meeting.cli", "room-status", "--code", "6001"],
                env=env,
                text=True,
            )
            assert "6001" in st_out
            assert ba not in st_out and bb not in st_out

            stop_out = subprocess.check_output(
                [sys.executable, "-m", "ai_meeting.cli", "room-stop", rid, "--reason", "CLI终止"],
                env=env,
                text=True,
            )
            assert '"status": "CLOSED"' in stop_out
    finally:
        server.should_exit = True
        thread.join(timeout=5)

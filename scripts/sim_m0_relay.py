"""M0 最小双人自动接力验证脚本（通过真实 MCP Streamable HTTP 协议连接两个独立客户端）。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client


def _parse_tool_result(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    for item in getattr(result, "content", []):
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise RuntimeError(f"无法解析工具返回: {result!r}")


async def _call(session: ClientSession, name: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await session.call_tool(name, args)
    data = _parse_tool_result(res)
    if not data.get("ok"):
        raise RuntimeError(f"工具 {name} 返回错误: {data}")
    return data["data"]


async def run_once(mcp_url: str, code: str) -> dict[str, Any]:
    """运行一次完整的 A/B 双人独立提案->互评->综合->投票->汇报并结束。"""
    async with (
        streamable_http_client(mcp_url) as (read_a, write_a),
        ClientSession(read_a, write_a) as sess_a,
        streamable_http_client(mcp_url) as (read_b, write_b),
        ClientSession(read_b, write_b) as sess_b,
    ):
        await sess_a.initialize()
        await sess_b.initialize()

        created = await _call(
            sess_a,
            "meeting_create",
            {
                "request_id": f"req-{uuid.uuid4().hex}",
                "client_join_id": f"join-a-{uuid.uuid4().hex}",
                "code": code,
                "topic": "缓存失效策略：固定 TTL 还是事件驱动",
                "mode": "discuss",
                "seats": [
                    {"seat": "A", "role": "host"},
                    {"seat": "B", "role": "architect"},
                ],
                "self_seat": "A",
                "start_policy": "all_ready",
            },
        )
        room_id = created["room_id"]
        binding_a = created["binding"]

        joined = await _call(
            sess_b,
            "meeting_join",
            {
                "request_id": f"req-{uuid.uuid4().hex}",
                "client_join_id": f"join-b-{uuid.uuid4().hex}",
                "code": code,
                "seat": "B",
                "client_label": "sim-trae-B",
            },
        )
        binding_b = joined["binding"]
        assert binding_a != binding_b

        await _call(
            sess_a,
            "meeting_ready",
            {"room_id": room_id, "binding": binding_a, "request_id": f"req-{uuid.uuid4().hex}"},
        )
        r_b = await _call(
            sess_b,
            "meeting_ready",
            {"room_id": room_id, "binding": binding_b, "request_id": f"req-{uuid.uuid4().hex}"},
        )
        assert r_b["all_ready"] is True

        transcript: list[tuple[str, str]] = []

        async def worker(name: str, session: ClientSession, binding: str) -> None:
            cursor = 0
            while True:
                step = await _call(
                    session,
                    "meeting_next",
                    {"room_id": room_id, "binding": binding, "wait_seconds": 5, "cursor": cursor},
                )
                action = step["action"]
                if action == "WAIT":
                    await asyncio.sleep(step.get("retry_after_ms", 100) / 1000)
                    continue
                if action == "END":
                    await _call(
                        session,
                        "meeting_ack_end",
                        {
                            "room_id": room_id,
                            "binding": binding,
                            "request_id": f"req-{uuid.uuid4().hex}",
                            "display_status": "displayed",
                        },
                    )
                    transcript.append((name, "ACK_END"))
                    break
                if action != "TASK":
                    raise RuntimeError(f"{name} 收到意外动作: {step}")

                cursor = step.get("next_cursor", cursor)
                kind = step["kind"]
                meta = step.get("meta", {})
                if kind == "DRAFT":
                    payload = {
                        "option": f"{name}方案：事件驱动失效+短TTL兜底",
                        "basis": "降低脏读窗口同时保留兜底",
                        "tradeoffs": "依赖 MQ 可用性",
                        "risks": ["事件乱序"],
                        "unknowns": ["峰值吞吐"],
                    }
                elif kind == "CRITIQUE":
                    target = meta.get("assigned_target", "A" if name == "B" else "B")
                    payload = {
                        "assessments": [
                            {
                                "target_seat": target,
                                "assessment": "认可主思路，需补充乱序防护",
                                "impact": "防止旧事件覆盖新缓存",
                                "basis": "分布式时序分析",
                                "blocking": False,
                            }
                        ]
                    }
                elif kind == "SYNTHESIZE":
                    payload = {
                        "text": "采用事件驱动失效 + 单调版本号校验 + 60s TTL 兜底",
                        "alternatives": ["纯固定 TTL"],
                        "open_items": [],
                    }
                elif kind == "VOTE":
                    payload = {
                        "proposal_rev": meta["proposal_rev"],
                        "digest": meta["digest"],
                        "choice": "AGREE",
                        "reason": "方案完整且已覆盖乱序与兜底",
                        "conditions": [],
                    }
                elif kind == "REPORT":
                    payload = {
                        "summary": "双方达成一致：采用事件驱动+版本校验+短TTL兜底。",
                        "tradeoffs": ["增加版本号字段"],
                        "risks": [],
                        "next_steps": ["落地实现"],
                        "event_refs": [],
                    }
                else:
                    raise RuntimeError(f"未处理的任务类型: {kind}")

                await _call(
                    session,
                    "meeting_submit",
                    {
                        "room_id": room_id,
                        "binding": binding,
                        "request_id": f"req-{uuid.uuid4().hex}",
                        "task_id": step["task_id"],
                        "lease_id": step["lease_id"],
                        "stage_rev": step["stage_rev"],
                        "kind": kind,
                        "payload": payload,
                    },
                )
                transcript.append((name, f"SUBMIT_{kind}"))

        await asyncio.gather(
            worker("A", sess_a, binding_a),
            worker("B", sess_b, binding_b),
        )
        return {"room_id": room_id, "code": code, "transcript": transcript}


async def run_three_times(mcp_url: str) -> None:
    for idx in range(1, 4):
        code = f"100{idx}"
        res = await run_once(mcp_url, code)
        submits = [item for item in res["transcript"] if item[1].startswith("SUBMIT_")]
        acks = [item for item in res["transcript"] if item[1] == "ACK_END"]
        assert len(submits) == 8, f"第 {idx} 次提交数异常: {submits}"
        assert sorted(acks) == [("A", "ACK_END"), ("B", "ACK_END")], f"第 {idx} 次未两端退出: {acks}"
        print(f"[Run {idx}/3] PASS room_id={res['room_id']} code={code} steps={len(submits)} acks={len(acks)}")


def main() -> None:
    port = 18765
    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["AI_MEETING_DATA_DIR"] = tmpdir
        proc = subprocess.Popen(
            [sys.executable, "-m", "ai_meeting.cli", "start", "--host", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            health_url = f"http://127.0.0.1:{port}/health"
            for _ in range(40):
                try:
                    r = httpx.get(health_url, timeout=0.5)
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.15)
            else:
                raise RuntimeError("服务启动超时")

            asyncio.run(run_three_times(f"http://127.0.0.1:{port}/mcp"))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()

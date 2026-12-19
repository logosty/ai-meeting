"""席位标签隔离回归测试：管理端设置/清空、同席重连继承、跨频道隔离、chat_status 可见与管理员鉴权。"""

from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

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


@contextmanager
def _running_app(tmp_path: Path) -> Iterator[tuple[str, str]]:
    port = _free_port()
    cfg = AppConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "data")
    app = create_app(config=cfg)
    admin_tok = app.state.admin_token
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                if httpx.get(f"{base_url}/health", timeout=0.3).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.1)
        else:
            pytest.fail("测试服务未就绪")
        yield base_url, admin_tok
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _put_tags(base_url: str, channel_id: str, seat: str, tags: list[str], token: str | None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return httpx.put(
        f"{base_url}/api/v1/chat/channels/{channel_id}/seats/{seat}/tags",
        headers=headers,
        json={"tags": tags},
        timeout=3.0,
    )


def _member_tags(status: dict[str, Any], seat: str) -> list[str]:
    for m in status.get("online_members", []):
        if m.get("seat") == seat:
            return list(m.get("tags", []))
    raise AssertionError(f"在线席位中未找到 {seat}: {status}")


@pytest.mark.asyncio
async def test_seat_tags_set_clear_reconnect_isolation_and_auth(tmp_path: Path) -> None:
    with _running_app(tmp_path) as (base_url, admin_tok):
        async with (
            streamable_http_client(f"{base_url}/mcp") as (r, w),
            ClientSession(r, w) as sess,
        ):
            await sess.initialize()
            ja = _parse(await sess.call_tool("chat_join", {"seat": "A", "channel_id": "lobby", "display_name": "Trae"}))
            jb = _parse(await sess.call_tool("chat_join", {"seat": "B", "channel_id": "lobby", "display_name": "Codex"}))
            assert ja["ok"] is True and jb["ok"] is True

            # 管理员鉴权：无令牌/错令牌均 401
            assert _put_tags(base_url, "lobby", "A", ["主要负责人"], None).status_code == 401
            assert _put_tags(base_url, "lobby", "A", ["主要负责人"], "wrong-token").status_code == 401

            # 预设 + 自定义标签可设置，并在 chat_status 可见
            tags_a = ["主要负责人", "额度充足", "更稳"]
            resp = _put_tags(base_url, "lobby", "A", tags_a, admin_tok)
            assert resp.status_code == 200
            st = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            assert _member_tags(st, "A") == tags_a
            assert _member_tags(st, "B") == []

            # 空数组清除
            resp = _put_tags(base_url, "lobby", "A", [], admin_tok)
            assert resp.status_code == 200
            st = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            assert _member_tags(st, "A") == []

            # 同席重连继承标签
            assert _put_tags(base_url, "lobby", "A", ["能力强"], admin_tok).status_code == 200
            rejoin = _parse(
                await sess.call_tool(
                    "chat_join", {"seat": "A", "channel_id": "lobby", "display_name": "Trae-新会话"}
                )
            )
            assert rejoin["ok"] is True
            st = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            assert _member_tags(st, "A") == ["能力强"]

            # 跨频道隔离：101 同席标签独立
            created = httpx.post(
                f"{base_url}/api/v1/chat/channels",
                headers={"Authorization": f"Bearer {admin_tok}"},
                json={"topic": "标签隔离验证"},
                timeout=3.0,
            )
            assert created.status_code == 200
            ch101 = created.json()["channel"]["channel_id"]
            j101 = _parse(
                await sess.call_tool("chat_join", {"seat": "A", "channel_id": ch101, "display_name": "Trae-101"})
            )
            assert j101["ok"] is True
            assert _put_tags(base_url, ch101, "A", ["额度紧张"], admin_tok).status_code == 200
            st101 = _parse(await sess.call_tool("chat_status", {"channel_id": ch101}))
            assert _member_tags(st101, "A") == ["额度紧张"]
            st_lobby = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            assert _member_tags(st_lobby, "A") == ["能力强"]

            # 边界：最多 6 个、每个最多 12 字符
            boundary = ["一", "二", "三", "四", "五", "一二三四五六七八九十一二"]
            assert _put_tags(base_url, "lobby", "B", boundary, admin_tok).status_code == 200
            st = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            assert _member_tags(st, "B") == boundary
            too_many = _put_tags(base_url, "lobby", "B", ["一", "二", "三", "四", "五", "六", "七"], admin_tok)
            assert too_many.status_code in (400, 422)
            too_long = _put_tags(base_url, "lobby", "B", ["一二三四五六七八九十一二三"], admin_tok)
            assert too_long.status_code in (400, 422)

            # 互斥：「额度充足」与「额度紧张」不能同时设置，拒绝后原标签保持不变
            st_before = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            conflict = _put_tags(base_url, "lobby", "B", ["额度充足", "额度紧张"], admin_tok)
            assert conflict.status_code == 400
            st_after = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            assert _member_tags(st_after, "B") == _member_tags(st_before, "B") == boundary
            # 单独设置其中一个是允许的
            assert _put_tags(base_url, "lobby", "B", ["额度充足"], admin_tok).status_code == 200
            assert _put_tags(base_url, "lobby", "B", ["额度紧张"], admin_tok).status_code == 200

            # 三种典型分组组合 + 自定义标签
            jc = _parse(await sess.call_tool("chat_join", {"seat": "C", "channel_id": "lobby", "display_name": "Kiro"}))
            assert jc["ok"] is True
            combo_combos = [
                ("A", ["主要负责人", "能力顶尖", "额度紧张", "复核"]),
                ("B", ["执行主力", "能力强", "额度充足", "后端"]),
                ("C", ["辅助执行", "擅长常规任务", "额度近乎无限", "校验"]),
            ]
            for seat, tags in combo_combos:
                resp = _put_tags(base_url, "lobby", seat, tags, admin_tok)
                assert resp.status_code == 200, (seat, tags, resp.text)
            st = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            for seat, tags in combo_combos:
                assert _member_tags(st, seat) == tags

            # 组内去重与空白过滤后可通过
            dedup_resp = _put_tags(
                base_url, "lobby", "B", ["  执行主力 ", "执行主力", "", "能力强", "额度充足", "后端"], admin_tok
            )
            assert dedup_resp.status_code == 200
            assert dedup_resp.json()["tags"] == ["执行主力", "能力强", "额度充足", "后端"]

            # 三组组内互斥校验：每组任意两项同时出现均拒绝（400）
            conflict_cases = [
                ["主要负责人", "执行主力"],
                ["执行主力", "辅助执行"],
                ["主要负责人", "辅助执行"],
                ["能力顶尖", "能力强"],
                ["能力强", "擅长常规任务"],
                ["能力顶尖", "擅长常规任务"],
                ["额度紧张", "额度充足"],
                ["额度充足", "额度近乎无限"],
                ["额度紧张", "额度近乎无限"],
            ]
            for bad_tags in conflict_cases:
                resp = _put_tags(base_url, "lobby", "A", bad_tags, admin_tok)
                assert resp.status_code == 400, (bad_tags, resp.status_code, resp.text)
                assert resp.json()["detail"]["code"] == "INVALID_PAYLOAD"

            # 冲突请求未覆盖原有合法标签
            st = _parse(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            assert _member_tags(st, "A") == ["主要负责人", "能力顶尖", "额度紧张", "复核"]

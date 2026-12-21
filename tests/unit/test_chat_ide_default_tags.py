"""全局 IDE 默认标签测试：CRUD/鉴权/校验、大小写与最长分隔符前缀匹配、预设优先合并、动态实时生效与不污染 seat_tags。"""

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
from ai_meeting.application.chatroom import (
    MAX_IDE_NAME_LENGTH,
    MAX_SEAT_TAGS,
    ChatRoomService,
    match_ide_default_tags,
    merge_effective_tags,
)
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.storage.database import Database


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_mcp(res: Any) -> dict[str, Any]:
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


def _make_service(tmp_path: Path) -> tuple[ChatRoomService, Database, AppConfig, FakeClock]:
    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    clk = FakeClock()
    svc = ChatRoomService(db=db, config=cfg, clock=clk)
    return svc, db, cfg, clk


def test_match_and_merge_ide_default_tags_rules() -> None:
    ide_map = {
        "trae": ["辅助执行", "额度近乎无限"],
        "trae cn": ["执行主力", "额度充足"],
        "antigravity": ["执行主力", "能力强", "额度充足"],
    }

    # 精确匹配（大小写不敏感）
    assert match_ide_default_tags("Trae", ide_map) == ["辅助执行", "额度近乎无限"]
    assert match_ide_default_tags("ANTIGRAVITY", ide_map) == ["执行主力", "能力强", "额度充足"]

    # 分隔符前缀匹配 & 最长前缀优先
    assert match_ide_default_tags("Antigravity-审查", ide_map) == ["执行主力", "能力强", "额度充足"]
    assert match_ide_default_tags("Trae CN-1", ide_map) == ["执行主力", "额度充足"]
    assert match_ide_default_tags("Trae_2", ide_map) == ["辅助执行", "额度近乎无限"]
    assert match_ide_default_tags("Trae（验证）", ide_map) == ["辅助执行", "额度近乎无限"]

    # 无分隔符不误匹配：Trae 不命中 TraeCode
    assert match_ide_default_tags("TraeCode", ide_map) == []
    assert match_ide_default_tags("TraeCode-审查", ide_map) == []

    # 无预设全量继承
    eff, inh = merge_effective_tags([], ["执行主力", "能力强", "额度充足"])
    assert eff == ["执行主力", "能力强", "额度充足"]
    assert inh == ["执行主力", "能力强", "额度充足"]

    # 部分组冲突以预设为准
    eff2, inh2 = merge_effective_tags(
        ["主要负责人", "能力顶尖"],
        ["执行主力", "能力强", "额度充足", "自定义"],
    )
    assert eff2 == ["主要负责人", "能力顶尖", "额度充足", "自定义"]
    assert inh2 == ["额度充足", "自定义"]

    # 超 6 个上限以预设为准
    preset_five = ["主要负责人", "自1", "自2", "自3", "自4"]
    eff3, inh3 = merge_effective_tags(preset_five, ["能力强", "额度充足", "自5"])
    assert len(eff3) == MAX_SEAT_TAGS == 6
    assert eff3 == [*preset_five, "能力强"]
    assert inh3 == ["能力强"]


def test_ide_default_tags_crud_auth_and_validation(tmp_path: Path) -> None:
    with _running_app(tmp_path) as (base_url, admin_tok):
        headers = {"Authorization": f"Bearer {admin_tok}"}

        # 管理员鉴权 401
        assert httpx.get(f"{base_url}/api/v1/chat/ide-tags", timeout=3.0).status_code == 401
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Codex",
                json={"tags": ["能力顶尖"]},
                timeout=3.0,
            ).status_code
            == 401
        )
        assert httpx.delete(f"{base_url}/api/v1/chat/ide-tags/Codex", timeout=3.0).status_code == 401

        # 初始预置 Kiro 默认标签，且返回 tag_groups / max_tags / max_tag_length
        r_list = httpx.get(f"{base_url}/api/v1/chat/ide-tags", headers=headers, timeout=3.0)
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["ok"] is True
        assert [item["ide_name"] for item in body["items"]] == ["Kiro"]
        assert body["items"][0]["tags"] == ["辅助执行", "擅长常规任务", "额度充足"]
        assert body["max_tags"] == MAX_SEAT_TAGS
        assert body["max_tag_length"] == 12
        assert len(body["tag_groups"]) == 3

        # 400 校验：空名、超长名、同组互斥、超 6 个
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/%20%20",
                headers=headers,
                json={"tags": ["能力强"]},
                timeout=3.0,
            ).status_code
            == 400
        )
        too_long_name = "A" * (MAX_IDE_NAME_LENGTH + 1)
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/{too_long_name}",
                headers=headers,
                json={"tags": ["能力强"]},
                timeout=3.0,
            ).status_code
            == 400
        )
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Codex",
                headers=headers,
                json={"tags": ["能力顶尖", "能力强"]},
                timeout=3.0,
            ).status_code
            == 400
        )
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Codex",
                headers=headers,
                json={"tags": ["一", "二", "三", "四", "五", "六", "七"]},
                timeout=3.0,
            ).status_code
            == 400
        )

        # 404 删除不存在
        assert httpx.delete(f"{base_url}/api/v1/chat/ide-tags/MissingIDE", headers=headers, timeout=3.0).status_code == 404

        # 新增 & 大小写不敏感更新
        r_put = httpx.put(
            f"{base_url}/api/v1/chat/ide-tags/Codex",
            headers=headers,
            json={"tags": ["主要负责人", "能力顶尖", "额度紧张"]},
            timeout=3.0,
        )
        assert r_put.status_code == 200
        assert r_put.json() == {"ok": True, "ide_name": "Codex", "tags": ["主要负责人", "能力顶尖", "额度紧张"]}

        r_upd = httpx.put(
            f"{base_url}/api/v1/chat/ide-tags/codex",
            headers=headers,
            json={"tags": ["能力顶尖", "额度紧张"]},
            timeout=3.0,
        )
        assert r_upd.status_code == 200
        items = httpx.get(f"{base_url}/api/v1/chat/ide-tags", headers=headers, timeout=3.0).json()["items"]
        assert [item["ide_name"] for item in items] == ["codex", "Kiro"]
        assert items[0]["tags"] == ["能力顶尖", "额度紧张"]

        # 空数组 PUT 删除
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Codex",
                headers=headers,
                json={"tags": []},
                timeout=3.0,
            ).status_code
            == 200
        )
        assert [
            item["ide_name"]
            for item in httpx.get(f"{base_url}/api/v1/chat/ide-tags", headers=headers, timeout=3.0).json()["items"]
        ] == ["Kiro"]

        # 再建后 DELETE 删除
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Antigravity",
                headers=headers,
                json={"tags": ["执行主力", "能力强"]},
                timeout=3.0,
            ).status_code
            == 200
        )
        r_del = httpx.delete(f"{base_url}/api/v1/chat/ide-tags/antigravity", headers=headers, timeout=3.0)
        assert r_del.status_code == 200 and r_del.json()["deleted"] is True
        assert [
            item["ide_name"]
            for item in httpx.get(f"{base_url}/api/v1/chat/ide-tags", headers=headers, timeout=3.0).json()["items"]
        ] == ["Kiro"]


@pytest.mark.asyncio
async def test_ide_default_tags_live_merge_and_no_seat_tag_pollution(tmp_path: Path) -> None:
    with _running_app(tmp_path) as (base_url, admin_tok):
        headers = {"Authorization": f"Bearer {admin_tok}"}
        # 预设全局 IDE 默认标签
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Antigravity",
                headers=headers,
                json={"tags": ["执行主力", "能力强", "额度充足"]},
                timeout=3.0,
            ).status_code
            == 200
        )
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Codex",
                headers=headers,
                json={"tags": ["主要负责人", "能力顶尖", "额度紧张"]},
                timeout=3.0,
            ).status_code
            == 200
        )
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/ide-tags/Trae",
                headers=headers,
                json={"tags": ["辅助执行", "额度近乎无限"]},
                timeout=3.0,
            ).status_code
            == 200
        )

        # 为 A 席预设「能力强」（与 Codex 默认「能力顶尖」同组冲突，应以预设为准）
        assert (
            httpx.put(
                f"{base_url}/api/v1/chat/channels/lobby/seats/A/tags",
                headers=headers,
                json={"tags": ["能力强"]},
                timeout=3.0,
            ).status_code
            == 200
        )

        async with (
            streamable_http_client(f"{base_url}/mcp") as (r, w),
            ClientSession(r, w) as sess,
        ):
            await sess.initialize()
            ja = _parse_mcp(await sess.call_tool("chat_join", {"seat": "A", "channel_id": "lobby", "display_name": "Codex"}))
            jb = _parse_mcp(
                await sess.call_tool(
                    "chat_join", {"seat": "B", "channel_id": "lobby", "display_name": "Antigravity-审查"}
                )
            )
            jc = _parse_mcp(
                await sess.call_tool("chat_join", {"seat": "C", "channel_id": "lobby", "display_name": "TraeCode"})
            )

            # join_channel 返回的 tags 与 online_members[].tags 均反映动态合并结果
            assert ja["tags"] == ["能力强", "主要负责人", "额度紧张"]
            assert jb["tags"] == ["执行主力", "能力强", "额度充足"]
            assert jc["tags"] == []  # Trae 不误命中 TraeCode
            online_by_seat = {m["seat"]: m["tags"] for m in jc["online_members"]}
            assert online_by_seat["A"] == ["能力强", "主要负责人", "额度紧张"]
            assert online_by_seat["B"] == ["执行主力", "能力强", "额度充足"]
            assert online_by_seat["C"] == []

            # state 中 members 返回 tags + inherited_tags，且 seat_tags 保持纯预设不被污染
            st = httpx.get(f"{base_url}/api/v1/chat/channels/lobby/state", headers=headers, timeout=3.0).json()
            assert st["seat_tags"] == {"A": ["能力强"]}
            mem_by_seat = {m["seat"]: m for m in st["members"]}
            assert mem_by_seat["A"]["tags"] == ["能力强", "主要负责人", "额度紧张"]
            assert mem_by_seat["A"]["inherited_tags"] == ["主要负责人", "额度紧张"]
            assert mem_by_seat["B"]["tags"] == ["执行主力", "能力强", "额度充足"]
            assert mem_by_seat["B"]["inherited_tags"] == ["执行主力", "能力强", "额度充足"]

            # chat_status 同步返回生效标签
            pub_st = _parse_mcp(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            pub_by_seat = {m["seat"]: m["tags"] for m in pub_st["online_members"]}
            assert pub_by_seat["A"] == ["能力强", "主要负责人", "额度紧张"]
            assert pub_by_seat["B"] == ["执行主力", "能力强", "额度充足"]

            # 修改默认标签后，在线成员实时生效
            assert (
                httpx.put(
                    f"{base_url}/api/v1/chat/ide-tags/Antigravity",
                    headers=headers,
                    json={"tags": ["辅助执行", "擅长常规任务"]},
                    timeout=3.0,
                ).status_code
                == 200
            )
            pub_st2 = _parse_mcp(await sess.call_tool("chat_status", {"channel_id": "lobby"}))
            pub_by_seat2 = {m["seat"]: m["tags"] for m in pub_st2["online_members"]}
            assert pub_by_seat2["B"] == ["辅助执行", "擅长常规任务"]

            # B 席换 Codex 重连：因未反向写入 chat_seat_tags，自动继承 Codex 默认标签
            jb2 = _parse_mcp(await sess.call_tool("chat_join", {"seat": "B", "channel_id": "lobby", "display_name": "Codex-2"}))
            assert jb2["tags"] == ["主要负责人", "能力顶尖", "额度紧张"]
            st2 = httpx.get(f"{base_url}/api/v1/chat/channels/lobby/state", headers=headers, timeout=3.0).json()
            assert "B" not in st2["seat_tags"]

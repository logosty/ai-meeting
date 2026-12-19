"""盲交（密封提交）统一揭晓测试：交齐前不泄露、收齐直达 DONE 自动揭晓、提前揭晓与租约释放、REST/MCP 权限校验。"""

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
from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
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


@pytest.mark.asyncio
async def test_blind_mode_seal_no_leak_and_auto_reveal_with_free_discussion_on(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="SeatA")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="SeatB")
    ba, bb = ja["binding"], jb["binding"]

    # 开启自由讨论，验证盲交提交不触发剧透广播
    await svc.set_free_discussion(channel_id="c1", enabled=True)

    res = await svc.user_send(channel_id="c1", text="盲猜各自模型", mode="blind")
    assert res["ok"] is True
    th = res["thread"]
    assert th["kind"] == "BLIND" and th["phase"] == "INDEPENDENT"
    thread_id = th["thread_id"]

    # A 领任务并提交密文
    tk_a = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    assert tk_a["action"] == "TASK" and tk_a["kind"] == "BLIND" and tk_a["phase"] == "INDEPENDENT"
    sub_a = await svc.submit_reply(
        channel_id="c1",
        binding=ba,
        thread_id=thread_id,
        task_id=tk_a["task_id"],
        content="A的绝密答案",
        msg_type="OPINION",
    )
    assert sub_a["thread_done"] is False and sub_a["thread_phase"] == "INDEPENDENT"

    # 交齐前：get_channel_state 遮罩正文为盲交占位，get_public_history 完全不泄露
    st_mid = svc.get_channel_state(channel_id="c1")
    all_state_text = "\n".join(m["content"] for m in st_mid["messages"])
    assert "A的绝密答案" not in all_state_text
    assert "（已密封提交，等待统一揭晓）" in all_state_text

    hist_mid = svc.get_public_history(channel_id="c1", after_seq=0, limit=50)
    assert all("A的绝密答案" not in m["content"] for m in hist_mid["messages"])

    # B 不会收到任何剧透 MESSAGE，直接领到自己的盲交 TASK
    tk_b = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert tk_b["action"] == "TASK" and tk_b["thread_id"] == thread_id
    sub_b = await svc.submit_reply(
        channel_id="c1",
        binding=bb,
        thread_id=thread_id,
        task_id=tk_b["task_id"],
        content="B的绝密答案",
        msg_type="OPINION",
    )
    # 收齐直接 DONE，不进 DISCUSSION / SYNTHESIZING
    assert sub_b["thread_done"] is True and sub_b["thread_phase"] == "DONE"

    # 揭晓后：state 与 public_history 均可见双方正文
    st_done = svc.get_channel_state(channel_id="c1")
    done_texts = "\n".join(m["content"] for m in st_done["messages"])
    assert "A的绝密答案" in done_texts and "B的绝密答案" in done_texts
    done_thread = next(t for t in st_done["threads"] if t["thread_id"] == thread_id)
    assert done_thread["status"] == "DONE" and done_thread["phase"] == "DONE"
    assert "A的绝密答案" in done_thread["summary_md"] and "B的绝密答案" in done_thread["summary_md"]

    hist_done = svc.get_public_history(channel_id="c1", after_seq=0, limit=50)
    hist_texts = "\n".join(m["content"] for m in hist_done["messages"])
    assert "A的绝密答案" in hist_texts and "B的绝密答案" in hist_texts

    # 在线参与席位收到 SYSTEM 统一揭晓通知
    note_a = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    note_b = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert note_a["action"] == "MESSAGE" and "全员盲交已收齐，现统一揭晓" in note_a["content"]
    assert note_b["action"] == "MESSAGE" and note_b["seq"] == note_a["seq"]


@pytest.mark.asyncio
async def test_blind_early_reveal_cancels_tasks_releases_leases_and_validates_errors(tmp_path: Path) -> None:
    svc, _, _, _ = _make_service(tmp_path)
    ja = await svc.join_channel(seat="A", channel_id="c1", display_name="SeatA")
    jb = await svc.join_channel(seat="B", channel_id="c1", display_name="SeatB")
    jc = await svc.join_channel(seat="C", channel_id="c1", display_name="SeatC")
    ba, bb, bc = ja["binding"], jb["binding"], jc["binding"]

    # 非盲交线程不可提前揭晓（409）
    qa = await svc.user_send(channel_id="c1", text="普通问答", mode="qa", target_seats=["A"])
    with pytest.raises(MeetingError) as exc_qa:
        await svc.reveal_blind_thread(thread_id=qa["thread"]["thread_id"])
    assert exc_qa.value.http_status == 409

    # 不存在线程返回 404
    with pytest.raises(MeetingError) as exc_404:
        await svc.reveal_blind_thread(thread_id="th-missing")
    assert exc_404.value.http_status == 404

    # 发起三席盲交：A 提交，B 领任务（持租约）未提交，C 未领取
    blind = await svc.user_send(channel_id="c1", text="三席盲交测试", mode="blind")
    thread_id = blind["thread"]["thread_id"]
    tk_a = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    # A 先消耗掉前面 qa 的任务
    if tk_a["thread_id"] != thread_id:
        await svc.submit_reply(
            channel_id="c1", binding=ba, thread_id=tk_a["thread_id"], task_id=tk_a["task_id"], content="qa答复"
        )
        tk_a = await svc.wait_next(channel_id="c1", binding=ba, wait_seconds=1)
    assert tk_a["thread_id"] == thread_id
    await svc.submit_reply(
        channel_id="c1", binding=ba, thread_id=thread_id, task_id=tk_a["task_id"], content="A已交", msg_type="OPINION"
    )
    tk_b = await svc.wait_next(channel_id="c1", binding=bb, wait_seconds=1)
    assert tk_b["action"] == "TASK" and tk_b["task_id"] in svc._task_leases

    # 非发起席无权提前揭晓（403）
    with pytest.raises(MeetingError) as exc_403:
        await svc.reveal_blind_thread(thread_id=thread_id, requester_seat="B")
    assert exc_403.value.code == ErrorCode.FORBIDDEN and exc_403.value.http_status == 403

    # 管理员提前揭晓
    rev = await svc.reveal_blind_thread(thread_id=thread_id)
    assert rev["ok"] is True
    assert rev["status"] == "DONE"
    assert rev["revealed_count"] == 1
    assert rev["pending_seats"] == ["B", "C"]
    assert "A已交" in rev["summary_md"]
    assert "B" in rev["summary_md"] and "C" in rev["summary_md"]
    # B 的租约已释放
    assert tk_b["task_id"] not in svc._task_leases

    # 再次揭晓已结束线程返回 409
    with pytest.raises(MeetingError) as exc_done:
        await svc.reveal_blind_thread(thread_id=thread_id)
    assert exc_done.value.http_status == 409

    # C 收到提前揭晓通知且不再收到已取消任务
    note_c = await svc.wait_next(channel_id="c1", binding=bc, wait_seconds=1)
    assert note_c["action"] == "MESSAGE" and "A已交" in note_c["content"]
    assert (await svc.wait_next(channel_id="c1", binding=bc, wait_seconds=1, ack_seq=note_c["seq"]))["action"] == "WAIT"


@pytest.mark.asyncio
async def test_mcp_chat_blind_open_and_reveal_and_rest_auth(tmp_path: Path) -> None:
    with _running_app(tmp_path) as (base_url, admin_tok):
        headers = {"Authorization": f"Bearer {admin_tok}"}
        async with (
            streamable_http_client(f"{base_url}/mcp") as (r, w),
            ClientSession(r, w) as sess,
        ):
            await sess.initialize()
            ja = _parse_mcp(await sess.call_tool("chat_join", {"seat": "A", "channel_id": "lobby", "display_name": "SeatA"}))
            jb = _parse_mcp(await sess.call_tool("chat_join", {"seat": "B", "channel_id": "lobby", "display_name": "SeatB"}))
            ba, bb = ja["binding"], jb["binding"]

            opened = _parse_mcp(
                await sess.call_tool(
                    "chat_blind_open",
                    {"binding": ba, "channel_id": "lobby", "topic": "主持发起盲交"},
                )
            )
            assert opened["ok"] is True and opened["kind"] == "BLIND" and opened["host_seat"] == "A"
            thread_id = opened["thread_id"]

            # REST 提前揭晓无鉴权返回 401
            assert httpx.post(f"{base_url}/api/v1/chat/threads/{thread_id}/reveal", timeout=3.0).status_code == 401

            # A 提交答案
            tk_a = _parse_mcp(await sess.call_tool("chat_wait", {"binding": ba, "channel_id": "lobby", "wait_seconds": 1}))
            assert tk_a["action"] == "TASK" and tk_a["thread_id"] == thread_id
            _parse_mcp(
                await sess.call_tool(
                    "chat_send",
                    {
                        "binding": ba,
                        "channel_id": "lobby",
                        "thread_id": thread_id,
                        "task_id": tk_a["task_id"],
                        "content": "主持的密文",
                        "msg_type": "OPINION",
                    },
                )
            )

            # B（非发起席）无权通过 MCP 提前揭晓
            denied = _parse_mcp(
                await sess.call_tool(
                    "chat_blind_reveal",
                    {"binding": bb, "channel_id": "lobby", "thread_id": thread_id},
                )
            )
            assert denied["ok"] is False and denied["error"]["code"] == "FORBIDDEN"

            # A（发起席）通过 MCP 提前揭晓成功
            revealed = _parse_mcp(
                await sess.call_tool(
                    "chat_blind_reveal",
                    {"binding": ba, "channel_id": "lobby", "thread_id": thread_id},
                )
            )
            assert revealed["ok"] is True
            assert revealed["status"] == "DONE"
            assert revealed["revealed_count"] == 1
            assert revealed["pending_seats"] == ["B"]
            assert "主持的密文" in revealed["summary_md"]

            # 管理员再调 REST 揭晓已结束线程返回 409
            r_again = httpx.post(
                f"{base_url}/api/v1/chat/threads/{thread_id}/reveal",
                headers=headers,
                timeout=3.0,
            )
            assert r_again.status_code == 409

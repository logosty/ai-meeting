"""v2.17 常驻聊天室增强：独立主持人标识与主持任务流、Kiro 默认标签、归档清屏。"""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
import uvicorn

from ai_meeting.api.app import create_app
from ai_meeting.application.chatroom import ChatRoomService, parse_user_intent
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.database import Database


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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


def _make_service(tmp_path: Path) -> ChatRoomService:
    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    return ChatRoomService(db=db, config=cfg, clock=FakeClock())


def test_parse_user_intent_recognizes_host_phrase() -> None:
    parsed = parse_user_intent("@a 你是主持人，看看这个", ["A", "B"])
    assert parsed.host_seat == "A"

    parsed_default = parse_user_intent("聊聊方案", ["A", "B"], explicit_mode="discuss", default_host="b")
    assert parsed_default.host_seat == "B"

    question = parse_user_intent("A 是主持人吗？", ["A", "B"], explicit_mode="qa")
    assert question.host_seat is None


@pytest.mark.asyncio
async def test_host_designation_and_host_driven_task_flow(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    a = await svc.join_channel(seat="A", display_name="TraeCode")
    b = await svc.join_channel(seat="B", display_name="Kiro IDE")

    # 设置主持人标识：状态、chat_status、join 响应均可识别
    res = await svc.set_channel_host(channel_id="lobby", seat="a")
    assert res == {"ok": True, "channel_id": "lobby", "host_seat": "A"}
    st = svc.get_channel_state()
    assert st["channel"]["host_seat"] == "A"
    mem_by_seat = {m["seat"]: m for m in st["members"]}
    assert mem_by_seat["A"]["is_host"] is True
    assert mem_by_seat["B"]["is_host"] is False
    pub = svc.get_public_status()
    assert pub["host_seat"] == "A"
    assert {m["seat"]: m["is_host"] for m in pub["online_members"]} == {"A": True, "B": False}
    rejoined = await svc.join_channel(seat="B", display_name="Kiro IDE")
    assert rejoined["host_seat"] == "A" and rejoined["is_host"] is False
    b = rejoined

    # 正常任务只派给主持人，其他席位不直接领任务
    sent = await svc.user_send(text="讨论一下缓存方案", mode="discuss")
    thread = sent["thread"]
    assert thread["host_seat"] == "A"
    assert thread["phase"] == "SYNTHESIZING"
    assert set(thread["participants"]) == {"A", "B"}

    task_a = await svc.wait_next(binding=a["binding"], wait_seconds=1)
    assert task_a["action"] == "TASK"
    assert task_a["thread_id"] == thread["thread_id"]
    assert task_a["phase"] == "SYNTHESIZING"
    assert task_a["host_seat"] == "A"
    assert "chat_contact(delegate=true)" in task_a["prompt"]
    assert (await svc.wait_next(binding=b["binding"], wait_seconds=1))["action"] == "WAIT"

    # 主持人通过委派分配子任务，收齐 RESULT 后汇总提交 CONCLUSION
    job = await svc.contact_seat(
        binding=a["binding"], to_seat="B", content="给出你的缓存方案", delegate=True
    )
    task_b = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    assert task_b["action"] == "TASK" and task_b["thread_id"] == job["thread_id"]
    await svc.submit_reply(
        binding=b["binding"], thread_id=job["thread_id"], task_id=task_b["task_id"], content="B 的方案"
    )
    result_msg = await svc.wait_next(binding=a["binding"], skip_task_id=task_a["task_id"], wait_seconds=1)
    assert result_msg["action"] == "MESSAGE" and result_msg["type"] == "RESULT"
    assert result_msg["content"] == "B 的方案"
    assert "委派结果无需交卷" in result_msg["hint"]

    done = await svc.submit_reply(
        binding=a["binding"],
        thread_id=thread["thread_id"],
        task_id=task_a["task_id"],
        content="## 结论\n采用本地缓存",
        msg_type="CONCLUSION",
    )
    assert done["thread_done"] is True
    saved = next(t for t in svc.get_channel_state()["threads"] if t["thread_id"] == thread["thread_id"])
    assert saved["status"] == "DONE"
    assert saved["summary_md"] == "## 结论\n采用本地缓存"


@pytest.mark.asyncio
async def test_qa_host_flow_and_directed_mention_bypass(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    a = await svc.join_channel(seat="A", display_name="TraeCode")
    b = await svc.join_channel(seat="B", display_name="Kiro IDE")
    await svc.set_channel_host(channel_id="lobby", seat="A")

    # 未点名席位的正常问答由主持人接收
    sent = await svc.user_send(text="这个方案有什么风险？", mode="qa")
    assert sent["thread"]["host_seat"] == "A"
    assert sent["thread"]["phase"] == "SYNTHESIZING"
    task_a = await svc.wait_next(binding=a["binding"], wait_seconds=1)
    assert task_a["action"] == "TASK" and task_a["phase"] == "SYNTHESIZING"
    assert (await svc.wait_next(binding=b["binding"], wait_seconds=1))["action"] == "WAIT"
    await svc.submit_reply(
        binding=a["binding"],
        thread_id=sent["thread"]["thread_id"],
        task_id=task_a["task_id"],
        content="风险结论",
        msg_type="CONCLUSION",
    )

    # 显式 @ 指定席位时保持定向问答，不被主持人截流
    directed = await svc.user_send(text="@B 这个方案有什么风险？", mode="qa")
    assert directed["thread"]["host_seat"] is None
    assert directed["thread"]["phase"] == "QA"
    task_b = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    assert task_b["action"] == "TASK" and task_b["thread_id"] == directed["thread"]["thread_id"]
    assert task_b["kind"] == "QA" and task_b["phase"] == "QA"
    assert (await svc.wait_next(binding=a["binding"], wait_seconds=1))["action"] == "WAIT"


@pytest.mark.asyncio
async def test_clear_host_restores_default_task_flow_and_validation(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    a = await svc.join_channel(seat="A", display_name="TraeCode")
    b = await svc.join_channel(seat="B", display_name="Kiro IDE")

    with pytest.raises(MeetingError) as exc:
        await svc.set_channel_host(channel_id="lobby", seat="AB")
    assert "A-Z" in str(exc.value)
    with pytest.raises(MeetingError):
        await svc.set_channel_host(channel_id="missing", seat="A")

    await svc.set_channel_host(channel_id="lobby", seat="A")
    cleared = await svc.set_channel_host(channel_id="lobby", seat="")
    assert cleared["host_seat"] == ""
    assert svc.get_public_status()["host_seat"] == ""

    # 未指定主持人时维持原有全员独立提交流程
    sent = await svc.user_send(text="讨论一下缓存方案", mode="discuss")
    assert sent["thread"]["phase"] == "INDEPENDENT"
    task_a = await svc.wait_next(binding=a["binding"], wait_seconds=1)
    task_b = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    assert task_a["action"] == "TASK" and task_b["action"] == "TASK"
    assert task_a["phase"] == "INDEPENDENT" and task_b["phase"] == "INDEPENDENT"


@pytest.mark.asyncio
async def test_host_offline_fallback_and_explicit_host_followup(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    clock = FakeClock()
    svc = ChatRoomService(db=db, config=cfg, clock=clock)
    a = await svc.join_channel(seat="A", display_name="TraeCode")
    b = await svc.join_channel(seat="B", display_name="Kiro IDE")
    await svc.set_channel_host(channel_id="lobby", seat="A")

    # 显式选择 B 主持：首轮与追问均沿用线程主持人 B
    sent = await svc.user_send(text="讨论一下缓存方案", mode="discuss", host_seat="B")
    assert sent["thread"]["host_seat"] == "B"
    assert sent["thread"]["phase"] == "SYNTHESIZING"
    task_b = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    assert task_b["action"] == "TASK" and task_b["phase"] == "SYNTHESIZING"
    assert (await svc.wait_next(binding=a["binding"], wait_seconds=1))["action"] == "WAIT"
    await svc.submit_reply(
        binding=b["binding"],
        thread_id=sent["thread"]["thread_id"],
        task_id=task_b["task_id"],
        content="B 汇总",
        msg_type="CONCLUSION",
    )

    await svc.thread_followup(thread_id=sent["thread"]["thread_id"], text="补充说明")
    thread = next(t for t in svc.get_channel_state()["threads"] if t["thread_id"] == sent["thread"]["thread_id"])
    assert thread["host_seat"] == "B" and thread["phase"] == "SYNTHESIZING"
    follow_task_b = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    assert follow_task_b["action"] == "TASK" and follow_task_b["phase"] == "SYNTHESIZING"
    assert (await svc.wait_next(binding=a["binding"], wait_seconds=1))["action"] == "WAIT"
    await svc.submit_reply(
        binding=b["binding"],
        thread_id=sent["thread"]["thread_id"],
        task_id=follow_task_b["task_id"],
        content="B 汇总2",
        msg_type="CONCLUSION",
    )

    # 主持人 A 心跳过期时回退原流程：host_seat 标识保留但 host_online=false
    clock.advance(hours=1)
    assert (await svc.wait_next(binding=b["binding"], wait_seconds=1))["action"] == "WAIT"
    fallback = await svc.user_send(text="讨论一下新方案", mode="discuss")
    assert fallback["thread"]["phase"] == "INDEPENDENT"
    assert set(fallback["thread"]["participants"]) == {"B"}
    pub = svc.get_public_status()
    assert pub["host_seat"] == "A" and pub["host_online"] is False
    task_b2 = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    assert task_b2["action"] == "TASK" and task_b2["phase"] == "INDEPENDENT"


@pytest.mark.asyncio
async def test_kiro_default_tags_seeded_and_inherited_on_join(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    items = svc.list_ide_default_tags()
    assert [(i["ide_name"], i["tags"]) for i in items] == [
        ("Kiro", ["辅助执行", "擅长常规任务", "额度充足"])
    ]

    joined = await svc.join_channel(seat="B", display_name="Kiro IDE")
    assert joined["tags"] == ["辅助执行", "擅长常规任务", "额度充足"]
    st = svc.get_channel_state()
    member = next(m for m in st["members"] if m["seat"] == "B")
    assert member["tags"] == ["辅助执行", "擅长常规任务", "额度充足"]
    assert member["inherited_tags"] == ["辅助执行", "擅长常规任务", "额度充足"]

    # 不误匹配相似名称
    joined_code = await svc.join_channel(seat="C", display_name="KiroCode")
    assert joined_code["tags"] == []

    # 席位预设与默认标签同组冲突时以预设为准
    await svc.set_seat_tags(channel_id="lobby", seat="B", tags=["主要负责人", "能力强"])
    st2 = svc.get_channel_state()
    member_b = next(m for m in st2["members"] if m["seat"] == "B")
    assert member_b["tags"] == ["主要负责人", "能力强", "额度充足"]
    assert member_b["inherited_tags"] == ["额度充足"]


@pytest.mark.asyncio
async def test_archive_and_clear_channel_flow(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    a = await svc.join_channel(seat="A", display_name="Alice")
    await svc.submit_reply(binding=a["binding"], content="第一条")
    await svc.submit_reply(binding=a["binding"], content="第二条")

    before = svc.get_channel_state()
    assert before["cleared_before_seq"] == 0
    assert [m["content"] for m in before["messages"]][-2:] == ["第一条", "第二条"]
    last_seq = before["messages"][-1]["seq"]

    res = await svc.archive_and_clear_channel(channel_id="lobby")
    assert res["archived"] == 3
    assert res["cleared_before_seq"] == last_seq
    archive_id = res["archive"]["archive_id"]
    assert res["archive"]["first_seq"] == 1 and res["archive"]["last_seq"] == last_seq

    after = svc.get_channel_state()
    assert after["messages"] == []
    assert after["cleared_before_seq"] == last_seq
    assert after["channel"]["cleared_before_seq"] == last_seq
    assert [x["archive_id"] for x in after["archives"]] == [archive_id]

    detail = svc.get_archive(archive_id=archive_id)
    contents = [m["content"] for m in detail["archive"]["messages"]]
    assert len(contents) == 3 and contents[-2:] == ["第一条", "第二条"]

    # 清屏后新消息正常显示，历史公开查询同样只返回清屏后的消息
    await svc.submit_reply(binding=a["binding"], content="清屏后新消息")
    after_new = svc.get_channel_state()
    assert [m["content"] for m in after_new["messages"]] == ["清屏后新消息"]
    history = svc.get_public_history(channel_id="lobby", after_seq=0)
    assert [m["content"] for m in history["messages"]] == ["清屏后新消息"]

    res2 = await svc.archive_and_clear_channel(channel_id="lobby")
    assert res2["archived"] == 1
    listed = svc.list_channel_archives(channel_id="lobby")
    assert len(listed["archives"]) == 2

    # 无新消息时幂等返回 0，不产生空归档
    res3 = await svc.archive_and_clear_channel(channel_id="lobby")
    assert res3["archived"] == 0 and res3["archive"] is None
    assert len(svc.list_channel_archives(channel_id="lobby")["archives"]) == 2


@pytest.mark.asyncio
async def test_archive_masks_unrevealed_private_and_unmasks_after_reveal(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    a = await svc.join_channel(seat="A", display_name="Alice")
    b = await svc.join_channel(seat="B", display_name="Bob")
    await svc.user_send(text="审查", mode="review", target_seats=["A", "B"])

    task_a = await svc.wait_next(binding=a["binding"], wait_seconds=1)
    await svc.submit_reply(
        binding=a["binding"],
        thread_id=task_a["thread_id"],
        task_id=task_a["task_id"],
        content="A保密发现",
        msg_type="REVIEW_FINDING",
    )

    res = await svc.archive_and_clear_channel(channel_id="lobby")
    archive_id = res["archive"]["archive_id"]
    detail = svc.get_archive(archive_id=archive_id)
    archived_a = next(m for m in detail["archive"]["messages"] if m["content"] == "A保密发现" or m.get("masked"))
    assert archived_a["visibility"] == "PRIVATE"
    assert archived_a.get("masked") is True
    assert archived_a["content"] == "（已提交独立意见，等待本轮全员交齐后统一揭晓）"
    assert all("A保密发现" not in m["content"] for m in detail["archive"]["messages"])

    # 归档清屏不影响进行中任务；全员交齐揭晓后归档自动解封
    task_b = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    await svc.submit_reply(
        binding=b["binding"],
        thread_id=task_b["thread_id"],
        task_id=task_b["task_id"],
        content="B发现",
        msg_type="REVIEW_FINDING",
    )
    detail2 = svc.get_archive(archive_id=archive_id)
    unmasked_a = next(m for m in detail2["archive"]["messages"] if m.get("sender_seat") == "A" and m.get("visibility") == "PRIVATE")
    assert unmasked_a["content"] == "A保密发现"
    assert not unmasked_a.get("masked")


@pytest.mark.asyncio
async def test_archive_list_pagination(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    a = await svc.join_channel(seat="A", display_name="Alice")
    for i in range(23):
        await svc.submit_reply(binding=a["binding"], content=f"消息 {i}")
        res = await svc.archive_and_clear_channel(channel_id="lobby")
        assert res["archived"] == (2 if i == 0 else 1)

    page1 = svc.list_channel_archives(channel_id="lobby", limit=20, offset=0)
    assert page1["total"] == 23 and len(page1["archives"]) == 20 and page1["has_more"] is True
    page2 = svc.list_channel_archives(channel_id="lobby", limit=20, offset=20)
    assert page2["total"] == 23 and len(page2["archives"]) == 3 and page2["has_more"] is False
    ids = [x["archive_id"] for x in page1["archives"] + page2["archives"]]
    assert len(set(ids)) == 23


@pytest.mark.asyncio
async def test_release_removed_seat_clears_lock_and_kicks_protected_member(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    await svc.join_channel(seat="A", display_name="Alice")
    b = await svc.join_channel(seat="B", display_name="Bob")

    # 普通移除后席位锁定，无法直接再入
    await svc.remove_member(member_id=b["member_id"])
    assert [r["seat"] for r in svc.get_channel_state()["removed_seats"]] == ["B"]
    with pytest.raises(MeetingError):
        await svc.join_channel(seat="B", display_name="NewB")

    # 永久移除并释放：清除锁定，新人可直接占用 B 席
    rel = await svc.release_removed_seat(channel_id="lobby", seat="b")
    assert rel == {
        "ok": True,
        "channel_id": "lobby",
        "seat": "B",
        "released": True,
        "removed_members": 0,
    }
    assert svc.get_channel_state()["removed_seats"] == []
    new_b = await svc.join_channel(seat="B", display_name="NewB")
    assert new_b["ok"] is True and new_b["seat"] == "B"

    # 重复释放已释放席位返回 409，非法席位格式返回 400
    with pytest.raises(MeetingError) as exc:
        await svc.release_removed_seat(channel_id="lobby", seat="B")
    assert exc.value.http_status == 409
    with pytest.raises(MeetingError) as exc2:
        await svc.release_removed_seat(channel_id="lobby", seat="AB")
    assert exc2.value.http_status == 400

    # 受保护席位（重新邀请入席后）永久移除：同时踢出在线会话并清锁
    await svc.remove_member(member_id=new_b["member_id"])
    inv = await svc.reinvite_seat(channel_id="lobby", seat="B")
    rejoined = await svc.join_channel(
        seat="B", display_name="ProtectedB", invite_code=inv["invite_code"]
    )
    assert rejoined["ok"] is True
    rel2 = await svc.release_removed_seat(channel_id="lobby", seat="B")
    assert rel2["removed_members"] == 1
    st2 = svc.get_channel_state()
    assert st2["removed_seats"] == []
    assert all(m["seat"] != "B" for m in st2["members"])
    kicked = await svc.wait_next(binding=rejoined["binding"], wait_seconds=1)
    assert kicked["action"] == "REMOVED"
    third_b = await svc.join_channel(seat="B", display_name="ThirdB")
    assert third_b["seat"] == "B"


@pytest.mark.asyncio
async def test_dissolve_channel_sends_offline_message_to_online_seats(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    a = await svc.join_channel(seat="A", display_name="Alice")
    b = await svc.join_channel(seat="B", display_name="Bob")

    res = await svc.dissolve_channel(channel_id="lobby")
    assert res["ok"] is True and res["notified"] == ["A", "B"]
    msg_a = await svc.wait_next(binding=a["binding"], wait_seconds=1)
    assert msg_a["action"] == "MESSAGE" and msg_a["from"] == "USER" and msg_a["type"] == "CHAT"
    assert msg_a["content"] == "本次协作结束，请大家下线离开聊天室。"
    msg_b = await svc.wait_next(binding=b["binding"], wait_seconds=1)
    assert msg_b["seq"] == res["seq"] and msg_b["content"] == msg_a["content"]

    st = svc.get_channel_state()
    last = st["messages"][-1]
    assert last["sender_type"] == "USER" and last["sender_name"] == "我"
    assert last["content"] == "本次协作结束，请大家下线离开聊天室。"

    res2 = await svc.dissolve_channel(channel_id="lobby", text="  辛苦，散会  ")
    assert res2["notified"] == ["A", "B"]
    msg_a2 = await svc.wait_next(binding=a["binding"], ack_seq=msg_a["seq"], wait_seconds=1)
    assert msg_a2["seq"] == res2["seq"] and msg_a2["content"] == "辛苦，散会"

    with pytest.raises(MeetingError):
        await svc.dissolve_channel(channel_id="missing")


@pytest.mark.asyncio
async def test_host_and_archive_rest_endpoints(tmp_path: Path) -> None:
    with _running_app(tmp_path) as (base_url, admin_tok):
        headers = {"Authorization": f"Bearer {admin_tok}"}

        # 鉴权
        assert httpx.put(f"{base_url}/api/v1/chat/channels/lobby/host", json={"seat": "A"}, timeout=3.0).status_code == 401
        assert httpx.post(f"{base_url}/api/v1/chat/channels/lobby/archive", timeout=3.0).status_code == 401
        assert httpx.get(f"{base_url}/api/v1/chat/channels/lobby/archives", timeout=3.0).status_code == 401

        # 主持人标识设置 / 校验 / 清空
        r_host = httpx.put(
            f"{base_url}/api/v1/chat/channels/lobby/host",
            headers=headers,
            json={"seat": "A"},
            timeout=3.0,
        )
        assert r_host.status_code == 200 and r_host.json()["host_seat"] == "A"
        state = httpx.get(f"{base_url}/api/v1/chat/channels/lobby/state", headers=headers, timeout=3.0).json()
        assert state["channel"]["host_seat"] == "A"
        bad = httpx.put(
            f"{base_url}/api/v1/chat/channels/lobby/host",
            headers=headers,
            json={"seat": "AB"},
            timeout=3.0,
        )
        assert bad.status_code == 400

        # 制造一条消息后归档清屏
        sent = httpx.post(
            f"{base_url}/api/v1/chat/channels/lobby/send",
            headers=headers,
            json={"text": "待归档消息", "mode": "chat"},
            timeout=3.0,
        )
        assert sent.status_code == 200
        r_arch = httpx.post(
            f"{base_url}/api/v1/chat/channels/lobby/archive", headers=headers, timeout=3.0
        )
        assert r_arch.status_code == 200
        arch_body = r_arch.json()
        assert arch_body["archived"] == 1
        archive_id = arch_body["archive"]["archive_id"]

        state2 = httpx.get(f"{base_url}/api/v1/chat/channels/lobby/state", headers=headers, timeout=3.0).json()
        assert state2["messages"] == []
        assert state2["cleared_before_seq"] == arch_body["cleared_before_seq"]

        r_list = httpx.get(f"{base_url}/api/v1/chat/channels/lobby/archives", headers=headers, timeout=3.0)
        assert r_list.status_code == 200 and len(r_list.json()["archives"]) == 1
        list_body = r_list.json()
        assert list_body["total"] == 1 and list_body["has_more"] is False
        r_page = httpx.get(
            f"{base_url}/api/v1/chat/channels/lobby/archives?limit=1&offset=1",
            headers=headers,
            timeout=3.0,
        )
        assert r_page.status_code == 200
        assert r_page.json()["archives"] == [] and r_page.json()["total"] == 1
        r_detail = httpx.get(f"{base_url}/api/v1/chat/archives/{archive_id}", headers=headers, timeout=3.0)
        assert r_detail.status_code == 200
        assert r_detail.json()["archive"]["messages"][0]["content"] == "待归档消息"
        assert httpx.get(f"{base_url}/api/v1/chat/archives/missing", headers=headers, timeout=3.0).status_code == 404

        # 永久移除/释放席位接口：鉴权与未移除席位 409
        assert httpx.post(f"{base_url}/api/v1/chat/channels/lobby/seats/C/release", timeout=3.0).status_code == 401
        r_rel = httpx.post(
            f"{base_url}/api/v1/chat/channels/lobby/seats/C/release", headers=headers, timeout=3.0
        )
        assert r_rel.status_code == 409

        # 结束解散接口：鉴权 + 以用户身份追加下线通知消息
        assert httpx.post(f"{base_url}/api/v1/chat/channels/lobby/dissolve", timeout=3.0).status_code == 401
        r_dis = httpx.post(
            f"{base_url}/api/v1/chat/channels/lobby/dissolve",
            headers=headers,
            json={},
            timeout=3.0,
        )
        assert r_dis.status_code == 200
        assert r_dis.json()["ok"] is True and r_dis.json()["notified"] == []
        state3 = httpx.get(f"{base_url}/api/v1/chat/channels/lobby/state", headers=headers, timeout=3.0).json()
        assert state3["messages"][-1]["sender_type"] == "USER"
        assert state3["messages"][-1]["content"] == "本次协作结束，请大家下线离开聊天室。"

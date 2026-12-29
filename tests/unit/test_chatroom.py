"""聊天室派单、心跳、重投和交卷。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_meeting.application.chatroom import ChatRoomService, parse_user_intent
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.database import Database


def test_parse_user_intent_rules() -> None:
    online = ["A", "B", "C"]

    r1 = parse_user_intent("你们审核一下 src/auth.py 代码", online)
    assert r1.kind == "REVIEW"
    assert r1.target_path == "src/auth.py"
    assert r1.participants == ["A", "B", "C"]

    r2 = parse_user_intent("A 席位你作为主持人商量一个缓存方案出来", online)
    assert r2.kind == "DISCUSS"
    assert r2.host_seat == "A"
    assert r2.participants == ["A", "B", "C"]

    r3 = parse_user_intent("@B 这里并发翻倍怎么改？", online)
    assert r3.kind == "QA"
    assert r3.participants == ["B"]

    r4 = parse_user_intent("随便聊聊", online, explicit_mode="discuss", explicit_host="C")
    assert r4.kind == "DISCUSS"
    assert r4.host_seat == "C"


@pytest.mark.asyncio
async def test_unrelated_notifications_share_wait_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    binding = (await svc.join_channel(seat="A"))["binding"]
    ticks = iter([0.0, 0.0, 1.0, 2.0])
    monkeypatch.setattr("ai_meeting.application.chatroom.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    notify = AsyncMock(side_effect=[True, True, False])
    monkeypatch.setattr(svc.notifier, "wait_for_change", notify)

    idle = await svc.wait_next(binding=binding, wait_seconds=5)
    assert [call.kwargs["timeout"] for call in notify.await_args_list] == [5, 4, 3]
    assert idle["action"] == "WAIT" and idle["n"] == 1


@pytest.mark.asyncio
async def test_free_chat_and_seat_delivery(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = (await svc.join_channel(seat="A"))["binding"]
    b = (await svc.join_channel(seat="B"))["binding"]
    broadcast = await svc.user_send(text="讨论交叉审核")
    assert broadcast["thread"] is None and broadcast["notified"] == ["A", "B"]
    assert (await svc.wait_next(binding=a))["seq"] == broadcast["seq"]
    assert (await svc.wait_next(binding=b))["seq"] == broadcast["seq"]
    assert (await svc.wait_next(binding=a, ack_seq=broadcast["seq"], wait_seconds=1))["action"] == "WAIT"
    offline_mention = await svc.user_send(text="@Z 单独找离线席位", mode="chat")
    assert offline_mention["thread"] is None and offline_mention["notified"] == []
    chat = await svc.user_send(text="@b 讨论审核", mode="auto")
    assert chat["notified"] == ["B"] and chat["thread"] is None
    assert not svc.get_channel_state()["threads"]
    assert (await svc.wait_next(binding=b, ack_seq=broadcast["seq"]))["seq"] == chat["seq"]
    note = await svc.contact_seat(binding=a, to_seat="B", content="补充背景")
    msg = await svc.wait_next(binding=b, ack_seq=chat["seq"])
    assert msg["seq"] == note["seq"] and msg["from"] == "A"
    with pytest.raises(MeetingError):
        await svc.contact_seat(binding=a, to_seat="A", content="循环")
    with pytest.raises(MeetingError):
        await svc.contact_seat(binding=a, to_seat="C", content="离线")
    await svc.user_send(text="@A 分析", mode="qa")
    parent = await svc.wait_next(binding=a)
    job = await svc.contact_seat(binding=a, to_seat="B", content="核查", delegate=True)
    with pytest.raises(MeetingError):
        await svc.contact_seat(binding=b, to_seat="A", content="回派", delegate=True)
    # 即使未确认刚收到的提醒，也能领取后续任务。
    task = await svc.wait_next(binding=b)
    assert task["kind"] == "DELEGATE" and task["thread_id"] == job["thread_id"]
    args = dict(binding=b, thread_id=job["thread_id"], task_id=task["task_id"], content="核查完毕")
    receipt = await svc.submit_reply(**args)
    assert receipt["thread_done"] and await svc.submit_reply(**args) == receipt
    result = await svc.wait_next(binding=a, skip_task_id=parent["task_id"])
    assert result["type"] == "RESULT" and result["content"] == "核查完毕"
    a = (await svc.join_channel(seat="A"))["binding"]
    assert await svc.wait_next(binding=a) == result
    assert (await svc.wait_next(binding=a, ack_seq=result["seq"]))["task_id"] == parent["task_id"]


@pytest.mark.asyncio
async def test_optional_cross_review(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = (await svc.join_channel(seat="A"))["binding"]
    b = (await svc.join_channel(seat="B"))["binding"]
    assert parse_user_intent("@a 审核", ["A", "B"], explicit_mode="review").participants == ["A"]
    await svc.user_send(text="方案", mode="discuss", cross_review=False, host_seat="A")
    for binding in (a, b):
        task = await svc.wait_next(binding=binding)
        await svc.submit_reply(
            binding=binding, thread_id=task["thread_id"], task_id=task["task_id"], content="建议",
        )
    assert (await svc.wait_next(binding=a))["phase"] == "SYNTHESIZING"


@pytest.mark.asyncio
async def test_redelivered_flag_and_result_delivery_once(tmp_path: Path) -> None:
    """验证 TASK 的 redelivered 标记、同参重交幂等、委派结果只投递一次及完成后不再领取。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    clk = FakeClock()
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=clk)
    a = (await svc.join_channel(seat="A"))["binding"]
    b = (await svc.join_channel(seat="B"))["binding"]

    job = await svc.contact_seat(binding=a, to_seat="B", content="核查", delegate=True)

    # 首次领取：redelivered=False
    first = await svc.wait_next(binding=b, wait_seconds=1)
    assert first["action"] == "TASK"
    assert first["redelivered"] is False

    # 租约内同一会话不重复领取
    again = await svc.wait_next(binding=b, wait_seconds=1)
    assert again["action"] == "WAIT"

    # 同席重连释放旧租约，立即恢复领取且标记重投
    b2 = (await svc.join_channel(seat="B"))["binding"]
    recovered = await svc.wait_next(binding=b2, wait_seconds=1)
    assert recovered["action"] == "TASK"
    assert recovered["task_id"] == first["task_id"]
    assert recovered["redelivered"] is True

    # 重连后租约内仍不重复领取，推进时钟超过租期后可重投
    assert (await svc.wait_next(binding=b2, wait_seconds=1))["action"] == "WAIT"
    clk.advance(seconds=svc.task_lease_seconds + 1)
    expired = await svc.wait_next(binding=b2, wait_seconds=1)
    assert expired["action"] == "TASK"
    assert expired["task_id"] == first["task_id"]
    assert expired["redelivered"] is True

    # 同参重交返回原回执
    args = dict(binding=b2, thread_id=job["thread_id"], task_id=first["task_id"], content="核查完毕")
    receipt = await svc.submit_reply(**args)
    assert receipt["thread_done"] is True
    assert await svc.submit_reply(**args) == receipt

    # 委派人只收到一次 RESULT，确认后不再投递
    result = await svc.wait_next(binding=a, wait_seconds=1)
    assert result["action"] == "MESSAGE" and result["type"] == "RESULT"
    assert result["content"] == "核查完毕"
    assert (await svc.wait_next(binding=a, ack_seq=result["seq"], wait_seconds=1))["action"] == "WAIT"
    assert (await svc.wait_next(binding=a, wait_seconds=1))["action"] == "WAIT"

    # 幂等重交不会产生第二条 RESULT
    assert await svc.submit_reply(**args) == receipt
    assert (await svc.wait_next(binding=a, wait_seconds=1))["action"] == "WAIT"

    # 完成后受委派人不再重复领取该任务
    assert (await svc.wait_next(binding=b2, wait_seconds=1))["action"] == "WAIT"


@pytest.mark.asyncio
async def test_repeated_topic_followup_survives_context_window(tmp_path: Path) -> None:
    """原题同文追问即使在长线程中也必须可见。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    binding = (await svc.join_channel(seat="A"))["binding"]
    topic = "重新核对上次结果"
    tid = (await svc.user_send(text=topic, mode="qa"))["thread"]["thread_id"]
    for i in range(9):
        task = await svc.wait_next(binding=binding, wait_seconds=1)
        if i:
            assert task["context"][-1]["text"] == topic
        await svc.submit_reply(binding=binding, thread_id=tid, task_id=task["task_id"], content=f"核对 {i}")
        await svc.thread_followup(thread_id=tid, text=topic)


@pytest.mark.asyncio
async def test_join_channel_auto_assigns_seats_atomically(tmp_path: Path) -> None:
    """未传 seat 时按 A→Z 顺延分配空席，离席后可复用空位，并发调用不撞席，满 26 席报冲突。"""
    import asyncio
    import string
    from ai_meeting.domain.enums import ErrorCode
    from ai_meeting.domain.errors import MeetingError

    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())

    first = await svc.join_channel(channel_id="103", display_name="Client1")
    second = await svc.join_channel(channel_id="103", seat="   ", display_name="Client2")
    assert first["seat"] == "A"
    assert second["seat"] == "B"

    # A 席离开后，下次自动分配应补回 A 席；再下次顺延到 C 席
    await svc.leave_channel(channel_id="103", binding=first["binding"])
    refill = await svc.join_channel(channel_id="103")
    third = await svc.join_channel(channel_id="103")
    assert refill["seat"] == "A" and refill["display_name"] == "A席"
    assert third["seat"] == "C" and third["display_name"] == "C席"

    assert svc.get_public_status("103")["seat_limit"] == 5
    svc.set_seat_limit(channel_id="103", limit=26)

    # 并发无 seat 加入应分配互不冲突的连续席位
    concurrent = await asyncio.gather(
        *(svc.join_channel(channel_id="103", display_name=f"P{i}") for i in range(4))
    )
    assert sorted(r["seat"] for r in concurrent) == ["D", "E", "F", "G"]

    # 填满剩余 A–Z 席位后，继续缺省加入应返回 REQUEST_CONFLICT
    for _ in range(len(string.ascii_uppercase) - 7):
        await svc.join_channel(channel_id="103")
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="103")
    assert exc.value.code == ErrorCode.REQUEST_CONFLICT


@pytest.mark.asyncio
async def test_remove_reinvite_release_and_force_dissolve(tmp_path: Path) -> None:
    """验证移出席位、禁止自动重连、一次性重新邀请、释放锁定及强制清场。"""
    from ai_meeting.domain.enums import ErrorCode

    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = await svc.join_channel(channel_id="104", seat="A", display_name="ClientA")
    b = await svc.join_channel(channel_id="104", seat="B", display_name="ClientB")

    # 移出 A 席后 wait 返回 REMOVED，且无邀请码不能直接重连
    removed = await svc.remove_member(channel_id="104", seat="A")
    assert removed["removed"] is True and removed["seat"] == "A"
    assert (await svc.wait_next(channel_id="104", binding=a["binding"], wait_seconds=1))["action"] == "REMOVED"
    with pytest.raises(MeetingError) as exc:
        await svc.join_channel(channel_id="104", seat="A")
    assert exc.value.code == ErrorCode.FORBIDDEN

    status = svc.get_public_status("104", desktop=True)
    assert [r["seat"] for r in status["removed_seats"]] == ["A"]
    assert status["online_members"][0]["seat"] == "B"
    assert status["online_members"][0]["listening"] is False

    # 一次性重新邀请后可凭邀请码重入
    invite = await svc.reinvite_seat(channel_id="104", seat="A")
    rejoined = await svc.join_channel(channel_id="104", seat="A", invite_code=invite["invite_code"])
    assert rejoined["seat"] == "A"

    # 再次移出后释放锁定，可直接空席重入
    await svc.remove_member(member_id=rejoined["member_id"])
    released = await svc.release_removed_seat(channel_id="104", seat="A")
    assert released["released"] is True
    assert (await svc.join_channel(channel_id="104", seat="A"))["seat"] == "A"

    # 强制清场会释放所有未离席成员
    ended = await svc.dissolve_channel(channel_id="104", force=True)
    assert ended["released"] == 2
    assert svc.get_public_status("104", desktop=True)["online_members"] == []
    assert b["seat"] == "B"


@pytest.mark.asyncio
async def test_force_dissolve_cancels_delivered_and_queued_tasks_before_seat_reuse(tmp_path: Path) -> None:
    """强制清场后同席新成员不会接手旧任务，其他频道仍可领取。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    old = (await svc.join_channel(seat="A"))["binding"]
    other = (await svc.join_channel(channel_id="104", seat="A"))["binding"]
    await svc.user_send(text="处理中", mode="qa", target_seats=["A"])
    running = await svc.wait_next(binding=old, wait_seconds=1)
    await svc.user_send(text="排队中", mode="qa", target_seats=["A"])
    await svc.user_send(channel_id="104", text="其他频道", mode="qa", target_seats=["A"])

    await svc.dissolve_channel(force=True)
    assert running["task_id"] not in svc._task_leases
    assert svc.get_channel_state()["threads"] == []
    with svc.db.read() as conn:
        tasks = conn.execute("SELECT state FROM chat_thread_tasks WHERE channel_id = 'lobby'").fetchall()
        assert [row["state"] for row in tasks] == ["CANCELLED", "CANCELLED"]

    new = (await svc.join_channel(seat="A"))["binding"]
    await svc.user_send(text="新任务", mode="qa", target_seats=["A"])
    assert (await svc.wait_next(binding=new, wait_seconds=1))["topic"] == "新任务"
    assert (await svc.wait_next(channel_id="104", binding=other, wait_seconds=1))["topic"] == "其他频道"


@pytest.mark.asyncio
async def test_host_change_notifies_online_seats_and_syncs_host_seat(tmp_path: Path) -> None:
    """验证主持切换向在线席位广播通知、去重重复设置、清空时标 host_cleared，且 MESSAGE/TASK 同步当前主持人。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = (await svc.join_channel(channel_id="105", seat="A", display_name="HostA"))["binding"]
    b = (await svc.join_channel(channel_id="105", seat="B", display_name="WorkerB"))["binding"]

    # 首次指定主持人 A
    r1 = await svc.set_channel_host(channel_id="105", seat="A")
    assert r1["changed"] is True and r1["host_seat"] == "A" and r1["prev_host_seat"] == ""
    assert sorted(r1["notified"]) == ["A", "B"]

    msg_a = await svc.wait_next(channel_id="105", binding=a, wait_seconds=1)
    msg_b = await svc.wait_next(channel_id="105", binding=b, wait_seconds=1)
    assert msg_a["action"] == "MESSAGE" and msg_a["host_change"] is True and msg_a["host_seat"] == "A"
    assert "A 席" in msg_b["content"]

    # 重复设置同一主持人不重复发通知
    dup = await svc.set_channel_host(channel_id="105", seat="A")
    assert dup["changed"] is False and dup["notified"] == [] and dup["seq"] is None

    # 切换主持人 A -> B
    r2 = await svc.set_channel_host(channel_id="105", seat="B")
    assert r2["changed"] is True and r2["prev_host_seat"] == "A" and r2["host_seat"] == "B"
    sw_a = await svc.wait_next(channel_id="105", binding=a, ack_seq=msg_a["seq"], wait_seconds=1)
    assert sw_a["host_change"] is True and sw_a["prev_host_seat"] == "A" and sw_a["host_seat"] == "B"
    assert "A 席" in sw_a["content"] and "B 席" in sw_a["content"]

    # 清空主持人 B -> ""
    r3 = await svc.set_channel_host(channel_id="105", seat="")
    assert r3["changed"] is True and r3["host_seat"] == "" and r3["prev_host_seat"] == "B"
    clr_a = await svc.wait_next(channel_id="105", binding=a, ack_seq=sw_a["seq"], wait_seconds=1)
    assert clr_a["host_change"] is True and clr_a["host_cleared"] is True and clr_a["prev_host_seat"] == "B"

    # 再次指定 B，普通消息与任务均携带最新频道主持人信息
    await svc.set_channel_host(channel_id="105", seat="B")
    await svc.wait_next(channel_id="105", binding=a, ack_seq=clr_a["seq"], wait_seconds=1)
    await svc.user_send(channel_id="105", text="@A 核查", mode="qa")
    tk = await svc.wait_next(channel_id="105", binding=a, wait_seconds=1)
    assert tk["action"] == "TASK" and tk["channel_host_seat"] == "B"


@pytest.mark.asyncio
async def test_dissolve_directive_and_no_heartbeat_hint_after_leave(tmp_path: Path) -> None:
    """验证明确下线指令透传且豁免清屏、解散态交卷/取消/离席不再提示保持心跳。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = (await svc.join_channel(channel_id="105", seat="A", display_name="HostA"))["binding"]
    b = (await svc.join_channel(channel_id="105", seat="B", display_name="WorkerB"))["binding"]

    await svc.user_send(channel_id="105", text="@A 收尾", mode="qa")
    tk = await svc.wait_next(channel_id="105", binding=a, wait_seconds=1)
    await svc.user_send(channel_id="105", text="@B 辅助", mode="qa")
    tk_b = await svc.wait_next(channel_id="105", binding=b, wait_seconds=1)

    ended = await svc.dissolve_channel(channel_id="105", text="会议结束，请全员离席")
    assert ended["action"] == "DISSOLVE" and ended["dissolved"] is True
    assert sorted(ended["notified"]) == ["A", "B"]

    # 清屏并永久清理后，未确认的下线指令仍必须送达。
    svc.clear_channel(channel_id="105", through=ended["seq"])
    svc.purge_cleared_history(channel_id="105")
    d_msg = await svc.wait_next(channel_id="105", binding=a, wait_seconds=1)
    assert d_msg["action"] == "MESSAGE" and d_msg["dissolve"] is True and d_msg["must_leave"] is True
    assert "am leave" in d_msg["hint"]

    # 仍有待确认 dissolve 时交卷，不得提示续调 am wait 或保持心跳
    rec = await svc.submit_reply(
        channel_id="105", binding=a, thread_id=tk["thread_id"], task_id=tk["task_id"], content="已收尾"
    )
    assert rec["dissolve_pending"] is True
    assert "am leave" in rec["next_step"] and "立即续调 am wait" not in rec["next_step"] and "勿再续调" in rec["next_step"]
    history = svc.get_public_history(channel_id="105", after_seq=ended["seq"])["messages"]
    assert all("保持心跳" not in m["content"] and "保持在线心跳" not in m["content"] for m in history)

    # 取消任务同样不提示保持心跳
    await svc.cancel_thread(thread_id=tk_b["thread_id"])
    history2 = svc.get_public_history(channel_id="105", after_seq=ended["seq"])["messages"]
    assert all("保持心跳" not in m["content"] for m in history2)

    # 离席返回值明确提示停止调用 am wait，勿保持心跳
    left = await svc.leave_channel(channel_id="105", binding=a)
    assert left["left"] is True and "停止调用 am wait" in left["next_step"]


def test_cli_emit_preserves_dissolve_and_host_change_fields(capsys: pytest.CaptureFixture[str]) -> None:
    """验证 CLI emit 对 dissolve 消息保留 hint/dissolve/must_leave，对普通消息去掉 hint，对清空主持保留 host_cleared。"""
    import json
    from ai_meeting.cli import emit

    emit({
        "ok": True,
        "action": "MESSAGE",
        "from": "USER",
        "seq": 10,
        "content": "普通消息",
        "hint": "不应显示",
        "host_seat": "B",
    })
    normal = json.loads(capsys.readouterr().out)
    assert "hint" not in normal and normal["host_seat"] == "B"

    emit({
        "ok": True,
        "action": "MESSAGE",
        "from": "USER",
        "seq": 11,
        "content": "请下线",
        "dissolve": True,
        "must_leave": True,
        "hint": "收到结束下线通知，请执行 am leave。",
    })
    dissolve = json.loads(capsys.readouterr().out)
    assert dissolve["dissolve"] is True and dissolve["must_leave"] is True and "am leave" in dissolve["hint"]

    emit({
        "ok": True,
        "action": "MESSAGE",
        "from": "SYSTEM",
        "seq": 12,
        "content": "已取消主持人",
        "host_change": True,
        "host_seat": "",
        "prev_host_seat": "B",
        "host_cleared": True,
    })
    clr = json.loads(capsys.readouterr().out)
    assert clr["host_change"] is True and clr["host_cleared"] is True and clr["prev_host_seat"] == "B"
    assert "host_seat" not in clr


@pytest.mark.asyncio
async def test_discuss_leave_routing(tmp_path: Path) -> None:
    """讨论模式下，主持人独立收尾，其余席位仅收到离席通知。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    await svc.join_channel(seat="D", display_name="Host")
    a = (await svc.join_channel(seat="A", display_name="Worker"))["binding"]
    await svc.set_channel_host(channel_id="lobby", seat="D")
    notice = await svc.wait_next(binding=a, wait_seconds=1)
    result = await svc.user_send(text="d你把还有问题的地方列一下给我吧。 其他人可以下线了", mode="discuss")
    assert result["thread"]["participants"] == ["D"]
    leave = await svc.wait_next(binding=a, ack_seq=notice["seq"], wait_seconds=1)
    assert leave["action"] == "MESSAGE" and leave["must_leave"]
    end = await svc.user_send(text="下线", mode="discuss", target_seats=["D"])
    assert end["thread"] is None and end["notified"] == ["D"]


@pytest.mark.asyncio
async def test_purge_preserves_delegate_result_until_ack(tmp_path: Path) -> None:
    """委派结果在确认前可正常投递，确认后可永久清理。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    host = (await svc.join_channel(seat="A"))["binding"]
    worker = (await svc.join_channel(seat="B"))["binding"]
    await svc.contact_seat(binding=host, to_seat="B", content="核查", delegate=True)
    task = await svc.wait_next(binding=worker, wait_seconds=1)
    await svc.submit_reply(binding=worker, thread_id=task["thread_id"], task_id=task["task_id"], content="核查完毕")

    cursor = svc.latest_channel_seq("lobby")
    svc.clear_channel(channel_id="lobby", through=cursor)
    svc.purge_cleared_history(channel_id="lobby")
    result = await svc.wait_next(binding=host, wait_seconds=1)
    assert result["type"] == "RESULT" and result["content"] == "核查完毕"

    svc.clear_channel(channel_id="lobby", through=cursor)
    svc.purge_cleared_history(channel_id="lobby")
    assert (await svc.wait_next(binding=host, wait_seconds=1))["action"] == "WAIT"
    svc.ack_messages(channel_id="lobby", binding=host, seqs=[result["seq"]])
    svc.clear_channel(channel_id="lobby", through=cursor)
    assert svc.purge_cleared_history(channel_id="lobby")["deleted"] == 1


@pytest.mark.asyncio
async def test_purge_cleared_history_removes_hidden_messages_and_resets_cursor(tmp_path: Path) -> None:
    """验证永久删除清屏前历史消息、清理归档且不破坏后续新消息投递。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    a = (await svc.join_channel(seat="A", display_name="Worker"))["binding"]

    await svc.user_send(text="历史消息1", mode="chat")
    await svc.user_send(text="历史消息2", mode="chat")
    hist = svc.get_public_history(channel_id="lobby", limit=20)
    seq2 = max(m["seq"] for m in hist["messages"])

    svc.clear_channel(channel_id="lobby", through=seq2)
    await svc.user_send(text="保留的新消息", mode="chat")

    purged = svc.purge_cleared_history(channel_id="lobby")
    assert purged["ok"] is True
    assert purged["deleted"] >= 2
    assert purged["cleared_before_seq"] == 0

    after = svc.get_public_history(channel_id="lobby", limit=20)
    contents = [m["content"] for m in after["messages"]]
    assert "历史消息1" not in contents and "历史消息2" not in contents
    assert "保留的新消息" in contents
    assert after["cleared_before_seq"] == 0

    # 场景 B：全部清屏后永久删除，再发新消息应仍能正常投递给在线席位。
    latest_seq = max(m["seq"] for m in after["messages"])
    svc.clear_channel(channel_id="lobby", through=latest_seq)
    purged_all = svc.purge_cleared_history(channel_id="lobby")
    assert purged_all["ok"] is True and purged_all["cleared_before_seq"] == 0
    assert svc.get_public_history(channel_id="lobby", limit=20)["messages"] == []

    assert svc.latest_channel_seq("lobby") == latest_seq
    await svc.user_send(text="删空后的新消息", mode="chat", target_seats=["A"])
    got = await svc.wait_next(binding=a, wait_seconds=1, ack_seq=1)
    assert got["seq"] > latest_seq
    assert got["action"] == "MESSAGE" and got["content"] == "删空后的新消息"


@pytest.mark.asyncio
async def test_code_annotations_do_not_trigger_seat_mentions(tmp_path: Path) -> None:
    """验证 @Transactional / @Override 等代码注解不会误判为席位提及，而单字母 @Z 仍保持离线席位语义。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())
    await svc.join_channel(seat="A", display_name="DevA")
    await svc.join_channel(seat="B", display_name="DevB")

    # review/discuss 模式下不应把 @Transactional 当作席位名
    parsed = parse_user_intent("请检查 @Transactional 和 @Override 的用法", ["A", "B"], explicit_mode="review")
    assert parsed.participants == ["A", "B"]

    # chat 模式下不应因包含注解导致通知列表为空
    chat_res = await svc.user_send(text="看下 @Transactional 事务边界", mode="chat")
    assert chat_res["notified"] == ["A", "B"]

    # 单字母离线席位 @Z 仍应保持空通知列表
    offline_res = await svc.user_send(text="@Z 请看这里", mode="chat")
    assert offline_res["notified"] == []

    await svc.set_channel_host(channel_id="lobby", seat="A")
    qa = await svc.user_send(text="解释 @Transactional 和 @Override", mode="qa")
    assert qa["thread"]["host_seat"] == "A"
    assert qa["thread"]["phase"] == "SYNTHESIZING"
def test_match_ide_default_tags_aliases() -> None:
    """验证 TRAE / TraeCode / TraeCN 等同源名称可互通继承默认标签，且精确/前缀匹配优先。"""
    from ai_meeting.application.room.rules import match_ide_default_tags

    only_traecode = {"traecode": ["执行主力", "擅长常规任务"]}
    assert match_ide_default_tags("TRAE (大肥鱼-高)", only_traecode) == ["执行主力", "擅长常规任务"]
    assert match_ide_default_tags("TraeCN", only_traecode) == ["执行主力", "擅长常规任务"]

    only_trae = {"trae": ["辅助执行", "额度充足"]}
    assert match_ide_default_tags("TraeCode", only_trae) == ["辅助执行", "额度充足"]
    assert match_ide_default_tags("TraeCode (大肥鱼)", only_trae) == ["辅助执行", "额度充足"]

    both = {"trae": ["辅助执行"], "traecode": ["执行主力"]}
    assert match_ide_default_tags("TRAE (大肥鱼-高)", both) == ["辅助执行"]
    assert match_ide_default_tags("TraeCode", both) == ["执行主力"]

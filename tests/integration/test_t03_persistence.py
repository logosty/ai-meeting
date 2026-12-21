"""T03 持久化与事务测试：迁移、重启恢复、20 并发幂等提交、同键异参冲突与提交后通知前崩溃。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.migrations import default_migrations_dir, run_migrations


@pytest.mark.asyncio
async def test_t03_migration_and_restart_persistence(tmp_path: Path) -> None:
    """测试新库初始化、旧版本副本迁移升级以及重启后不丢席位与历史。"""
    db_path = tmp_path / "legacy.db"
    mdir = default_migrations_dir()

    # 1. 模拟旧版本库（仅执行 001_initial.sql）
    conn = sqlite3.connect(str(db_path))
    conn.executescript((mdir / "001_initial.sql").read_text(encoding="utf-8"))
    conn.execute(
        "INSERT INTO schema_migrations(version, name, applied_at) VALUES (1, '001_initial.sql', '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    # 2. 启动服务自动执行 002 增量迁移
    cfg = AppConfig(data_dir=tmp_path / "data", db_path=db_path)
    svc1 = MeetingService(config=cfg, clock=FakeClock())
    with svc1.db.read() as rconn:
        vers = [r["version"] for r in rconn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert vers == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]
        assert run_migrations(rconn) == []
        # 005 迁移建表校验
        tbl = rconn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'chat_seat_tags'"
        ).fetchone()
        assert tbl is not None
        archive_tbl = rconn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'chat_archives'"
        ).fetchone()
        assert archive_tbl is not None

    # 3. 创建会议并加入 B，同时写入 005 席位标签，然后模拟重启
    chat1 = ChatRoomService(db=svc1.db, config=cfg, clock=FakeClock())
    await chat1.join_channel(seat="A", channel_id="lobby", display_name="Trae")
    await chat1.set_seat_tags(channel_id="lobby", seat="A", tags=["主要负责人", "能力强"])
    c = await svc1.create_room(request_id="c1", client_join_id="ja", code="3001", topic="持久化测试")
    rid = c["data"]["room_id"]
    ba = c["data"]["binding"]
    j = await svc1.join_room(request_id="j1", client_join_id="jb", code="3001", seat="B")
    bb = j["data"]["binding"]
    await svc1.ready(room_id=rid, binding=ba, request_id="ra")
    await svc1.ready(room_id=rid, binding=bb, request_id="rb")

    # 4. 重启服务实例（同 DB 路径）
    svc2 = MeetingService(config=cfg, clock=FakeClock())
    st = await svc2.status(room_id=rid, binding=ba)
    assert st["data"]["status"] == "RUNNING"
    assert st["data"]["phase"] == "DRAFT"
    assert len(st["data"]["members"]) == 2
    hist = await svc2.history(room_id=rid, binding=ba)
    assert len(hist["data"]["events"]) >= 4
    # 005 席位标签在重启后保留
    chat2 = ChatRoomService(db=svc2.db, config=cfg, clock=FakeClock())
    st2 = chat2.get_channel_state(channel_id="lobby")
    member_a = next(m for m in st2["members"] if m["seat"] == "A")
    assert member_a["tags"] == ["主要负责人", "能力强"]
    with svc2.db.read() as rconn:
        assert rconn.execute("SELECT COUNT(*) FROM chat_seat_tags WHERE channel_id = 'lobby' AND seat = 'A'").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_t03_concurrent_20_submits_and_conflict(tmp_path: Path) -> None:
    """并发提交同一结果 20 次仅产生 1 个回执和 1 次推进；同键异参返回 REQUEST_CONFLICT。"""
    cfg = AppConfig(data_dir=tmp_path / "data")
    svc = MeetingService(config=cfg, clock=FakeClock())

    c = await svc.create_room(request_id="c1", client_join_id="ja", code="3002", topic="并发幂等")
    rid = c["data"]["room_id"]
    ba = c["data"]["binding"]
    j = await svc.join_room(request_id="j1", client_join_id="jb", code="3002", seat="B")
    bb = j["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ra")
    await svc.ready(room_id=rid, binding=bb, request_id="rb")

    na = await svc.next_step(room_id=rid, binding=ba, wait_seconds=1)
    d = na["data"]
    assert d["action"] == "TASK"

    payload = {"option": "方案A", "basis": "依据", "tradeoffs": "权衡", "risks": [], "unknowns": []}

    async def do_submit():
        return await svc.submit(
            room_id=rid,
            binding=ba,
            request_id="same-req-id-20",
            task_id=d["task_id"],
            lease_id=d["lease_id"],
            stage_rev=d["stage_rev"],
            kind=d["kind"],
            payload=payload,
        )

    results = await asyncio.gather(*[do_submit() for _ in range(20)])
    receipt_ids = {r["data"]["receipt_id"] for r in results}
    assert len(receipt_ids) == 1

    with svc.db.read() as rconn:
        cnt = rconn.execute("SELECT COUNT(*) FROM receipts WHERE room_id = ?", (rid,)).fetchone()[0]
        assert cnt == 1

    # 同键异参必须返回 REQUEST_CONFLICT
    with pytest.raises(MeetingError) as exc_info:
        await svc.submit(
            room_id=rid,
            binding=ba,
            request_id="same-req-id-20",
            task_id=d["task_id"],
            lease_id=d["lease_id"],
            stage_rev=d["stage_rev"],
            kind=d["kind"],
            payload={"option": "篡改方案", "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
        )
    assert exc_info.value.code == ErrorCode.REQUEST_CONFLICT


@pytest.mark.asyncio
async def test_t03_crash_after_commit_before_notify(tmp_path: Path) -> None:
    """事务提交后通知前崩溃，重启后状态完整且不重复推进。"""

    class SimulatedCrash(RuntimeError):
        pass

    def crash_on_submit(op: str) -> None:
        if op == "submit:DRAFT":
            raise SimulatedCrash("模拟提交后通知前崩溃")

    cfg = AppConfig(data_dir=tmp_path / "data")
    svc1 = MeetingService(config=cfg, clock=FakeClock(), after_commit_hook=crash_on_submit)
    c = await svc1.create_room(request_id="c1", client_join_id="ja", code="3003", topic="崩溃恢复")
    rid = c["data"]["room_id"]
    ba = c["data"]["binding"]
    j = await svc1.join_room(request_id="j1", client_join_id="jb", code="3003", seat="B")
    bb = j["data"]["binding"]
    await svc1.ready(room_id=rid, binding=ba, request_id="ra")
    await svc1.ready(room_id=rid, binding=bb, request_id="rb")

    na = await svc1.next_step(room_id=rid, binding=ba, wait_seconds=1)
    da = na["data"]
    with pytest.raises(SimulatedCrash):
        await svc1.submit(
            room_id=rid,
            binding=ba,
            request_id="sub-a-crash",
            task_id=da["task_id"],
            lease_id=da["lease_id"],
            stage_rev=da["stage_rev"],
            kind=da["kind"],
            payload={"option": "A方案", "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
        )

    # 重启新实例（无崩溃钩子），同 request_id 重试返回原回执，且不会重复推进
    svc2 = MeetingService(config=cfg, clock=FakeClock())
    await svc2.recover_on_startup()
    retry_resp = await svc2.submit(
        room_id=rid,
        binding=ba,
        request_id="sub-a-crash",
        task_id=da["task_id"],
        lease_id=da["lease_id"],
        stage_rev=da["stage_rev"],
        kind=da["kind"],
        payload={"option": "A方案", "basis": "依据", "tradeoffs": "", "risks": [], "unknowns": []},
    )
    assert retry_resp["ok"] is True
    with svc2.db.read() as rconn:
        cnt = rconn.execute("SELECT COUNT(*) FROM receipts WHERE room_id = ?", (rid,)).fetchone()[0]
        assert cnt == 1

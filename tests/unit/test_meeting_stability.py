"""本地服务迁移、消息投递和桌面轮询回归用例。"""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.application.notifier import RoomNotifier
from ai_meeting.config import AppConfig
from ai_meeting.launcher import LauncherManager
from ai_meeting.storage import logs
from ai_meeting.storage.database import Database
from ai_meeting.storage.migrations import run_migrations


def test_migration_failure_rolls_back_and_can_retry(tmp_path: Path) -> None:
    script = tmp_path / "001_example.sql"
    first = "CREATE TABLE example (counter INTEGER NOT NULL DEFAULT 0);"
    script.write_text(first + " INSERT INTO missing VALUES (1);")
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        with pytest.raises(sqlite3.OperationalError):
            run_migrations(conn, tmp_path)
        assert not conn.in_transaction
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == []
        script.write_text(first)
        assert run_migrations(conn, tmp_path) == [1]
        assert run_migrations(conn, tmp_path) == []


async def test_progress_preserves_auto_reply_and_discussion_budget(tmp_path: Path) -> None:
    config = AppConfig(data_dir=tmp_path)
    chat = ChatRoomService(db=Database(config.db_path), config=config)
    binding = (await chat.join_channel(seat="A"))["binding"]
    await chat.join_channel(seat="B")
    await chat.set_free_discussion(channel_id="lobby", enabled=True, limit=1)
    await chat.user_send(text="请检查", mode="chat", target_seats=["A"])
    before = chat.latest_member_activity("lobby", "A")
    progress = await chat.submit_reply(binding=binding, content="检查中", msg_type="PROGRESS")
    assert not progress["broadcasted"]
    assert chat.get_public_history()["messages"][-1]["type"] == "PROGRESS"
    assert chat.latest_member_activity("lobby", "A") == before
    final = await chat.submit_reply(binding=binding, content="完成")
    assert final["broadcasted"]
    assert chat.latest_member_activity("lobby", "A")[0] == final["seq"]


async def test_notification_between_query_and_wait_is_retained() -> None:
    notifier = RoomNotifier()
    token = notifier.current_token("room")
    assert notifier.current_token("room") is token
    await notifier.notify("room")
    assert "room" not in notifier._events
    assert await notifier.wait_for_change("room", token, timeout=0)
    assert notifier.current_token("room") is not token


async def test_desktop_status_reuses_connection_and_proxy(tmp_path: Path, monkeypatch) -> None:
    config = AppConfig(data_dir=tmp_path)
    db = Database(config.db_path)
    chat = ChatRoomService(db=db, config=config)
    chat.ensure_default_channel()
    manager = LauncherManager(chat=chat, config=config)
    connect = Mock(wraps=db._connect)
    monkeypatch.setattr(db, "_connect", connect)
    chat.get_public_status(desktop=True)
    connect.assert_called_once()
    detect = Mock(return_value="")
    monkeypatch.setattr("ai_meeting.launcher.manager.detect_system_proxy_url", detect)
    await asyncio.gather(manager.refresh_system_proxy(), manager.refresh_system_proxy())
    detect.assert_called_once()


def test_log_tail_across_rotations(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(logs, "MAX_LOG_BYTES", 8)
    path = tmp_path / "seat.jsonl"
    for value in ("甲", "乙", "丙", "丁"):
        logs.rotate_if_needed(path, 4)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(value + "\n")
    assert logs.tail_lines(path, 3) == ["乙", "丙", "丁"]
    assert logs.tail_lines(path, 1) == ["丁"]
    assert not (tmp_path / "seat.jsonl.3").exists()

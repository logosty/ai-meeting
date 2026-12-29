"""席位队列、执行进度与停止请求隔离。"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.launcher import LauncherManager
from ai_meeting.launcher.progress import TurnProgress
from ai_meeting.launcher.session import TurnResult
from ai_meeting.launcher.worker import SeatWorker
from ai_meeting.storage.database import Database


@pytest.fixture
def room(tmp_path: Path):
    cfg = AppConfig(data_dir=tmp_path / "data")
    return ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())


async def test_queue_move_is_seat_local_and_matches_delivery(room):
    bindings = {seat: (await room.join_channel(seat=seat))["binding"] for seat in ("A", "B")}
    for text in ("甲", "乙", "丙"):
        await room.user_send(text=text, mode="qa", target_seats=["A", "B"])

    def positions():
        return {(t["seat"], job["topic"]): (t["task_id"], t["queue_position"])
                for job in room.get_public_status()["active_threads"] for t in job["tasks"]}

    tid, pos = positions()["A", "乙"]
    assert pos == 2
    args = dict(channel_id="lobby", task_id=tid, direction="up")
    assert (await room.move_task(**args))["changed"]
    assert not (await room.move_task(**args))["changed"]
    assert positions()["A", "乙"][1] == 1
    assert positions()["B", "乙"][1] == 2
    with pytest.raises(MeetingError):
        await room.move_task(channel_id="other", task_id=tid, direction="down")
    assert (await room.wait_next(binding=bindings["A"], wait_seconds=1))["topic"] == "乙"
    assert (await room.wait_next(binding=bindings["B"], wait_seconds=1))["topic"] == "甲"
    assert positions()["A", "乙"][1] == 0
    with pytest.raises(MeetingError) as error:
        await room.move_task(**args)
    assert error.value.code == ErrorCode.TASK_INACTIVE
    await room.move_task(channel_id="lobby", task_id=positions()["A", "甲"][0], direction="down")
    assert positions()["A", "丙"][1] == 1


async def test_queue_skips_paused_and_keeps_new_priority_first(room):
    binding = (await room.join_channel(seat="A", adapter_type="managed_cli"))["binding"]
    for text in ("暂停项", "待办一", "待办二"):
        await room.user_send(text=text, mode="qa", target_seats=["A"])
    first = await room.wait_next(binding=binding, wait_seconds=1)
    room.settle_turn(first["task_id"], "PAUSED")
    jobs = {t["topic"]: t for t in room.get_public_status()["active_threads"]}
    assert jobs["暂停项"]["tasks"][0]["queue_position"] == 0
    await room.move_task(channel_id="lobby", task_id=jobs["待办一"]["tasks"][0]["task_id"], direction="down")
    await room.user_send(text="优先项", mode="qa", target_seats=["A"], strategy="priority")
    await room.cancel_thread(thread_id=jobs["待办一"]["thread_id"])
    assert (await room.wait_next(binding=binding, wait_seconds=1))["topic"] == "优先项"
    assert (await room.wait_next(binding=binding, wait_seconds=1))["topic"] == "待办二"


async def test_progress_warns_without_cancelling_or_replaying(monkeypatch):
    monkeypatch.setenv("AI_MEETING_STALL_SECONDS", "10")
    progress = TurnProgress()
    warnings = []
    progress.begin(warnings.append)
    try:
        progress.last_event -= 11
        progress._check(warnings.append)
        assert warnings == [10] and progress.snapshot()["stalled"]
        progress.touch()
        assert not progress.snapshot()["stalled"]
        assert progress.snapshot()["stop_state"] == "NONE"
    finally:
        progress.finish(failed=False)
    assert not progress.snapshot()["stalled"]


@pytest.mark.parametrize("fail", [True, False])
async def test_stop_during_slow_model_query_waits_for_turn_exit(room, monkeypatch, fail):
    manager = LauncherManager(chat=room, config=room.config)
    member = await room.join_channel(seat="A", adapter_type="managed_cli")
    mid = member["member_id"]
    adapter = manager.adapters["agy"]
    worker = SeatWorker(chat=room, data_dir=room.config.data_dir, channel_id="lobby", seat="A",
                        member_id=mid, binding=member["binding"], session="test", display_name="A",
                        preset={"model": "mock"}, cwd=str(room.config.data_dir), adapter=adapter)
    manager._workers[mid] = worker
    query_started, turn_started = asyncio.Event(), asyncio.Event()
    release_query, release_turn, cancelling = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_models():
        query_started.set()
        await release_query.wait()
        return []

    async def delayed_stop(*, cancel_event, **kwargs):
        turn_started.set()
        await cancel_event.wait()
        cancelling.set()
        await release_turn.wait()
        if fail:
            raise RuntimeError("停止握手失败")
        return TurnResult(cancelled=True)

    monkeypatch.setattr(adapter, "list_models", slow_models)
    worker._cli_session = AsyncMock()
    worker._cli_session.send_turn = delayed_stop
    query = asyncio.create_task(manager.list_models(tool="agy", refresh=True))
    turn = asyncio.create_task(worker._execute_locked_turn(prompt="任务", since_seq=0, phase="执行中"))
    try:
        await asyncio.wait_for(asyncio.gather(query_started.wait(), turn_started.wait()), 3)
        await worker._on_adapter_event({"kind": "progress", "usage": {"inputTokens": 12, "outputTokens": 8}})
        info = worker.status_dict()
        assert info["turn_usage"]["input_tokens"] == 12 and info["last_progress_at"]
        tid = info["turn_id"]
        with pytest.raises(MeetingError):
            manager.stop_turn(member_id=mid, turn_id="old")
        receipt = manager.stop_turn(member_id=mid, turn_id=tid)
        assert receipt["requested"] and not receipt["stopped"]
        await asyncio.wait_for(cancelling.wait(), 1)
        assert not query.done() and not turn.done()
        assert worker.status_dict()["stop_state"] == "STOPPING"
        assert not manager.stop_turn(member_id=mid, turn_id=tid)["requested"]
        release_turn.set()
        await asyncio.wait_for(turn, 2)
        assert worker.status_dict()["stop_state"] == ("FAILED" if fail else "STOPPED")
        if fail:
            assert "停止握手失败" in worker.last_error
    finally:
        release_query.set()
        release_turn.set()
        turn.cancel()
        await asyncio.gather(query, turn, return_exceptions=True)
        await manager.shutdown()

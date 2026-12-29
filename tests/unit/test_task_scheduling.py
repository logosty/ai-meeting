"""托管任务抢占、恢复和跨席位调度的回归场景。"""

from pathlib import Path

import pytest

from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.database import Database


@pytest.fixture
def room(tmp_path: Path) -> ChatRoomService:
    cfg = AppConfig(data_dir=tmp_path / "data")
    return ChatRoomService(db=Database(cfg.db_path), config=cfg, clock=FakeClock())


async def start_task(room):
    binding = (await room.join_channel(seat="A", adapter_type="managed_cli"))["binding"]
    await room.user_send(text="原任务", mode="qa", target_seats=["A"])
    return binding, await room.wait_next(binding=binding, wait_seconds=1)


async def reply(room, binding, task):
    return await room.submit_reply(binding=binding, thread_id=task["thread_id"],
                                   task_id=task["task_id"], content="完成")


def state(room, task):
    return next(item["execution_state"] for thread in room.get_public_status()["active_threads"]
                for item in thread["tasks"] if item["task_id"] == task["task_id"])


async def test_priority_precedes_queue_and_resume_is_explicit(room):
    binding, first = await start_task(room)
    await room.user_send(text="普通排队", mode="qa", target_seats=["A"])
    assert state(room, first) == "RUNNING"
    await room.user_send(text="紧急", mode="qa", target_seats=["A"], strategy="priority")
    assert state(room, first) == "INTERRUPTING"
    assert room.inspect_interrupt_signal(channel_id="lobby", binding=binding,
                                         active_task_id=first["task_id"])["reason"] == "switch"
    with pytest.raises(MeetingError) as error:
        await reply(room, binding, first)
    assert error.value.code == ErrorCode.TASK_INACTIVE
    assert room.settle_turn(first["task_id"]) == "PAUSED"
    urgent = await room.wait_next(binding=binding, wait_seconds=1)
    assert urgent["topic"] == "紧急"
    await reply(room, binding, urgent)
    normal = await room.wait_next(binding=binding, wait_seconds=1)
    assert normal["topic"] == "普通排队"
    await reply(room, binding, normal)
    await room.resume_task(channel_id="lobby", task_id=first["task_id"])
    with pytest.raises(MeetingError):
        await room.resume_task(channel_id="lobby", task_id=first["task_id"])
    resumed = await room.wait_next(binding=binding, wait_seconds=1)
    assert resumed["task_id"] == first["task_id"] and "核实已有进度" in resumed["prompt"]


async def test_append_preserves_task_and_replace_rejects_stale_reply(room):
    binding, first = await start_task(room)
    for text in ("要求一", "要求二"):
        await room.user_send(text=text, strategy="append", target_seats=["A"])
    assert room.settle_turn(first["task_id"]) == "QUEUED"
    updated = await room.wait_next(binding=binding, wait_seconds=1)
    assert updated["task_id"] == first["task_id"]
    assert "要求一" in updated["prompt"] and "要求二" in updated["prompt"]
    await room.user_send(text="替换", mode="qa", strategy="replace", target_seats=["A"])
    assert room.settle_turn(first["task_id"]) == "CANCELLED"
    replacement = await room.wait_next(binding=binding, wait_seconds=1)
    assert replacement["topic"] == "替换"
    with pytest.raises(MeetingError) as error:
        await reply(room, binding, first)
    assert error.value.code == ErrorCode.TASK_INACTIVE
    assert state(room, replacement) == "RUNNING"


async def test_restart_keeps_interruptions_paused_and_failed_tasks_recoverable(room):
    binding, first = await start_task(room)
    await room.user_send(text="新任务", mode="qa", strategy="priority", target_seats=["A"])
    restarted = ChatRoomService(db=room.db, config=room.config, clock=FakeClock())
    restarted.recover_interruptions()
    assert state(restarted, first) == "PAUSED"
    second = await restarted.wait_next(binding=binding, wait_seconds=1)
    assert second["topic"] == "新任务"
    assert restarted.settle_turn(second["task_id"], "FAILED") == "FAILED"
    await restarted.resume_task(channel_id="lobby", task_id=second["task_id"])
    assert (await restarted.wait_next(binding=binding, wait_seconds=1))["task_id"] == second["task_id"]
    assert state(restarted, first) == "PAUSED"


async def test_external_seat_rejects_preemption_atomically(room):
    _, first = await start_task(room)
    await room.join_channel(seat="B", adapter_type="cli")
    with pytest.raises(MeetingError, match="托管"):
        await room.user_send(text="跨席位", mode="qa", strategy="priority", target_seats=["A", "B"])
    assert len(room.get_public_status()["active_threads"]) == 1
    assert state(room, first) == "RUNNING"

"""关联委派的任务状态和结果投递。"""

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


async def _start(room: ChatRoomService, adapter: str = "managed_cli"):
    host = (await room.join_channel(seat="A", adapter_type=adapter))["binding"]
    worker = (await room.join_channel(seat="B"))["binding"]
    await room.user_send(text="汇总结果", mode="qa", target_seats=["A"])
    parent = await room.wait_next(binding=host, wait_seconds=1)
    return host, worker, parent


async def test_linked_results_resume_managed_parent_only_once(room: ChatRoomService) -> None:
    host, worker, parent = await _start(room)
    other = (await room.join_channel(seat="C"))["binding"]
    for seat in ("B", "C"):
        await room.contact_seat(binding=host, to_seat=seat, content=f"核查{seat}", delegate=True,
                                parent_task_id=parent["task_id"])
    b = await room.wait_next(binding=worker, wait_seconds=1)
    c = await room.wait_next(binding=other, wait_seconds=1)
    args = dict(binding=worker, thread_id=b["thread_id"], task_id=b["task_id"], content="结果B")
    receipt = await room.submit_reply(**args)
    assert await room.submit_reply(**args) == receipt
    with room.db.read() as conn:
        assert room._has_open_children(conn, parent["task_id"])
    with pytest.raises(MeetingError):
        await room.submit_reply(binding=host, thread_id=parent["thread_id"], task_id=parent["task_id"], content="提前结算")

    await room.cancel_thread(thread_id=c["thread_id"])
    resumed = await room.wait_next(binding=host, skip_task_id=parent["task_id"], wait_seconds=1)
    assert resumed["action"] == "TASK" and resumed["task_id"] == parent["task_id"]
    assert resumed["prompt"].count("结果B") == 1 and "已取消" in resumed["prompt"]
    assert not resumed["redelivered"]


async def test_cancel_parent_cascades_only_to_linked_children(room: ChatRoomService) -> None:
    host, worker, parent = await _start(room)
    await room.join_channel(seat="C")
    await room.contact_seat(binding=host, to_seat="B", content="子任务", delegate=True,
                            parent_task_id=parent["task_id"])
    child = await room.wait_next(binding=worker, wait_seconds=1)
    await room.contact_seat(binding=worker, to_seat="C", content="下级任务", delegate=True,
                            parent_task_id=child["task_id"])
    independent = await room.contact_seat(binding=host, to_seat="C", content="独立任务", delegate=True)

    await room.cancel_thread(thread_id=parent["thread_id"])
    assert [t["thread_id"] for t in room.get_channel_state()["threads"]] == [independent["thread_id"]]
    with pytest.raises(MeetingError):
        await room.submit_reply(binding=worker, thread_id=child["thread_id"], task_id=child["task_id"], content="迟到结果")
    with pytest.raises(MeetingError) as exc:
        await room.contact_seat(binding=host, to_seat="B", content="过期委派", delegate=True,
                                parent_task_id=parent["task_id"])
    assert exc.value.code == ErrorCode.TASK_INACTIVE


@pytest.mark.parametrize("failed", [False, True])
async def test_external_parent_receives_child_terminal_result(room: ChatRoomService, failed: bool) -> None:
    host, worker, parent = await _start(room, adapter="cli")
    await room.contact_seat(binding=host, to_seat="B", content="核查", delegate=True, parent_task_id=parent["task_id"])
    child = await room.wait_next(binding=worker, wait_seconds=1)
    if failed:
        assert room.settle_turn(child["task_id"], "FAILED") == "FAILED"
    else:
        await room.submit_reply(binding=worker, thread_id=child["thread_id"], task_id=child["task_id"], content="核查结果")

    result = await room.wait_next(binding=host, skip_task_id=parent["task_id"], wait_seconds=1)
    assert result["type"] == "RESULT" and result["thread_id"] == child["thread_id"]
    assert ("执行失败" if failed else "核查结果") in result["content"]
    receipt = await room.submit_reply(binding=host, thread_id=parent["thread_id"], task_id=parent["task_id"],
                                      content="完整汇总", ack_seq=result["seq"])
    assert receipt["thread_done"]
    if failed:
        await room.resume_task(channel_id="lobby", task_id=child["task_id"])
        retry = await room.wait_next(binding=worker, wait_seconds=1)
        assert retry["task_id"] == child["task_id"]


async def test_paused_parent_keeps_child_result_without_automatic_restart(room: ChatRoomService) -> None:
    host, worker, parent = await _start(room)
    with pytest.raises(MeetingError):
        await room.contact_seat(binding=worker, to_seat="A", content="错误席位", delegate=True,
                                parent_task_id=parent["task_id"])
    await room.contact_seat(binding=host, to_seat="B", content="核查", delegate=True, parent_task_id=parent["task_id"])
    child = await room.wait_next(binding=worker, wait_seconds=1)
    with room.db.write() as conn:
        conn.execute("UPDATE chat_thread_tasks SET execution_state = 'PAUSED' WHERE task_id = ?", (parent["task_id"],))
    await room.submit_reply(binding=worker, thread_id=child["thread_id"], task_id=child["task_id"], content="已核查")
    with room.db.read() as conn:
        saved = conn.execute("SELECT execution_state, prompt FROM chat_thread_tasks WHERE task_id = ?",
                             (parent["task_id"],)).fetchone()
        assert saved["execution_state"] == "PAUSED" and "已核查" in saved["prompt"]

"""按席位协调托管任务的抢占和恢复。"""

import sqlite3

from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class SchedulingMixin:
    """将调度决策与任务投递放在同一事务内。

    @author ganyingle
    @date: 2026-12-29 16:06
    """

    def recover_interruptions(self) -> None:
        """服务重启时保守暂停未确认收尾的轮次，避免重复写入。"""
        with self.db.write() as conn:
            conn.execute("""UPDATE chat_thread_tasks SET execution_state = 'PAUSED'
                            WHERE execution_state = 'INTERRUPTING'""")

    def _schedule_in_tx(self, conn: sqlite3.Connection, channel: str, seats: list[str],
                        strategy: str, seq: int, now: str, *, thread_id: str = "", text: str = "") -> None:
        """校验全部目标并为新任务分配优先级。"""
        members = self._online_members(conn, channel)
        for seat in seats:
            if seat not in members or members[seat]["adapter_type"] != "managed_cli":
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"{seat} 席不是在线托管席位，无法直接中断。")
        if thread_id:
            conn.execute("UPDATE chat_thread_tasks SET priority_seq = ? WHERE thread_id = ?", (seq, thread_id))
        for seat in seats:
            current = conn.execute(
                """SELECT t.task_id, t.thread_id FROM chat_thread_tasks t
                   JOIN chat_threads h ON t.thread_id = h.thread_id
                   WHERE t.channel_id = ? AND t.assignee_seat = ? AND h.status = 'ACTIVE'
                     AND t.execution_state IN ('RUNNING','INTERRUPTING') AND t.state = 'DELIVERED'
                   ORDER BY t.rowid DESC LIMIT 1""", (channel, seat)
            ).fetchone()
            if not current:
                if strategy == "append":
                    raise MeetingError(ErrorCode.TASK_INACTIVE, "该席位没有正在执行的任务。")
                continue
            tid = current["task_id"]
            if strategy == "replace":
                # 取消整个线程会影响其他参与席位，必须由用户显式取消多人任务。
                other = conn.execute(
                    """SELECT 1 FROM chat_thread_tasks WHERE thread_id = ? AND assignee_seat != ?
                       AND state IN ('PENDING','DELIVERED') LIMIT 1""", (current["thread_id"], seat)
                ).fetchone()
                if other:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "当前为多人任务，请先取消原线程或改用优先执行。")
                self._cancel_tree_in_tx(conn, current["thread_id"], now)
                continue
            if strategy == "append":
                conn.execute(
                    "UPDATE chat_thread_tasks SET prompt = prompt || ?, priority_seq = ? WHERE task_id = ?",
                    ("\n用户追加要求：" + text, seq, tid),
                )
            conn.execute(
                """UPDATE chat_thread_tasks SET execution_state = 'INTERRUPTING', after_interrupt = ?
                   WHERE task_id = ?""", ("QUEUED" if strategy == "append" else "PAUSED", tid)
            )

    def settle_turn(self, task_id: str, outcome: str = "") -> str:
        """在轮次退出后确认切换，优先处理已写入的调度请求。"""
        with self.db.write() as conn:
            task = conn.execute(
                "SELECT thread_id, execution_state, after_interrupt FROM chat_thread_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if not task:
                return "CANCELLED"
            state = task["execution_state"]
            if state == "INTERRUPTING":
                outcome = task["after_interrupt"]
            elif state != "RUNNING" or not outcome:
                return state
            if outcome == "FAILED":
                self._cancel_tree_in_tx(conn, task["thread_id"], self.clock.now().isoformat(),
                                        failed=True, task_id=task_id)
            else:
                conn.execute(
                    """UPDATE chat_thread_tasks SET execution_state = ?, state = 'PENDING',
                       after_interrupt = 'PAUSED' WHERE task_id = ?""", (outcome, task_id)
                )
            self._release_task_leases([task_id])
            return outcome

    async def move_task(self, *, channel_id: str, task_id: str, direction: str) -> dict:
        """按实际领取顺序在本席队列中移动一位，已领取的任务不能移动。"""
        if direction not in ("up", "down"):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "移动方向必须是 up 或 down。")
        with self.db.write() as conn:
            rows = conn.execute(
                """SELECT t.task_id FROM chat_thread_tasks t JOIN chat_threads h ON h.thread_id = t.thread_id
                   WHERE t.channel_id = ? AND t.assignee_seat = (
                       SELECT assignee_seat FROM chat_thread_tasks WHERE task_id = ? AND channel_id = ?
                   ) AND h.status = 'ACTIVE' AND t.phase = h.phase AND t.round_num = h.round_num
                   AND t.state = 'PENDING' AND t.execution_state = 'QUEUED'
                   ORDER BY t.priority_seq DESC, t.created_at, t.rowid""",
                (channel_id, task_id, channel_id),
            )
            ids = [row["task_id"] for row in rows]
            if task_id not in ids:
                raise MeetingError(ErrorCode.TASK_INACTIVE, "任务已移出本频道待办队列，请刷新。", http_status=409)
            index = ids.index(task_id)
            dest = index + (-1 if direction == "up" else 1)
            if not 0 <= dest < len(ids):
                return {"ok": True, "task_id": task_id, "queue_position": index + 1, "changed": False}
            ids[index], ids[dest] = ids[dest], ids[index]
            # 紧凑重排现有优先级，后续紧急任务的频道序号仍高于整条队列。
            conn.executemany("UPDATE chat_thread_tasks SET priority_seq = ? WHERE task_id = ?",
                             ((len(ids) - i, tid) for i, tid in enumerate(ids)))
        await self._after_commit(channel_id)
        return {"ok": True, "task_id": task_id, "queue_position": dest + 1, "changed": True}

    async def resume_task(self, *, channel_id: str, task_id: str) -> dict:
        """显式恢复已暂停或失败的任务，保留原任务编号与上下文。"""
        with self.db.write() as conn:
            task = conn.execute(
                """SELECT t.assignee_seat FROM chat_thread_tasks t JOIN chat_threads h ON h.thread_id = t.thread_id
                   WHERE t.channel_id = ? AND t.task_id = ? AND h.status = 'ACTIVE'
                   AND t.phase = h.phase AND t.round_num = h.round_num AND t.execution_state IN ('PAUSED','FAILED')""",
                (channel_id, task_id),
            ).fetchone()
            if not task:
                raise MeetingError(ErrorCode.TASK_INACTIVE, "仅能恢复当前频道已暂停或失败的任务。")
            waiting = self._has_open_children(conn, task_id)
            execution = "WAITING" if waiting else "QUEUED"
            conn.execute(
                """UPDATE chat_thread_tasks SET state = ?, execution_state = ?, priority_seq = 0,
                   prompt = prompt || ? WHERE task_id = ?""",
                ("DELIVERED" if waiting else "PENDING", execution,
                 "\n恢复任务，请先核实已有进度，避免重复执行已完成的操作。", task_id),
            )
            self._release_task_leases([task_id])
        await self._after_commit(channel_id)
        receipt = {"ok": True, "task_id": task_id, "execution_state": execution}
        if waiting:
            receipt["warning"] = "已恢复，继续等待关联子任务。"
        return receipt

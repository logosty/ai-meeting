"""关联委派的任务等待、结果归集和取消。"""

from __future__ import annotations

import json
import sqlite3

from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class DelegationsMixin:
    """关联委派的生命周期管理。

    @author ganyingle
    @date: 2026-12-29 16:06
    """

    @staticmethod
    def _wait_for_child(conn: sqlite3.Connection, channel_id: str, seat: str, task_id: str) -> None:
        """只有本席已领取且仍在执行或等待的父任务可派生委派。"""
        changed = conn.execute(
            """UPDATE chat_thread_tasks SET execution_state = 'WAITING'
               WHERE channel_id = ? AND assignee_seat = ? AND task_id = ?
                 AND state = 'DELIVERED' AND execution_state IN ('RUNNING', 'WAITING')
                 AND thread_id IN (SELECT thread_id FROM chat_threads WHERE channel_id = ? AND status = 'ACTIVE')""",
            (channel_id, seat, task_id, channel_id),
        )
        if not changed.rowcount:
            raise MeetingError(ErrorCode.TASK_INACTIVE, "父任务已失效或未由当前席位领取。", http_status=409)

    @staticmethod
    def _has_open_children(conn: sqlite3.Connection, task_id: str) -> bool:
        """已报告失败的子任务可以单独恢复，不再阻塞父任务。"""
        return conn.execute(
            """SELECT 1 FROM chat_threads h JOIN chat_thread_tasks t ON t.thread_id = h.thread_id
               WHERE h.parent_task_id = ? AND h.status = 'ACTIVE'
                 AND t.state IN ('PENDING', 'DELIVERED') AND t.execution_state != 'FAILED' LIMIT 1""",
            (task_id,),
        ).fetchone() is not None

    def _record_child_outcome(self, conn: sqlite3.Connection, child: sqlite3.Row, text: str) -> bool:
        """记录子任务结果，返回是否需要单独投递 RESULT。"""
        parent_id = child["parent_task_id"]
        if not parent_id:
            return True
        parent = conn.execute(
            """SELECT t.execution_state, m.adapter_type
               FROM chat_thread_tasks t JOIN chat_threads h ON h.thread_id = t.thread_id
               LEFT JOIN chat_members m ON m.channel_id = t.channel_id AND m.seat = t.assignee_seat
                 AND m.left_at IS NULL
               WHERE t.task_id = ? AND t.channel_id = ? AND t.assignee_seat = ?
                 AND h.status = 'ACTIVE' AND t.state IN ('PENDING', 'DELIVERED')""",
            (parent_id, child["channel_id"], child["host_seat"]),
        ).fetchone()
        if not parent:
            return False
        managed = parent["adapter_type"] in ("managed_cli", None)
        # 暂停期间也要保留收到的结果，最后一个子任务结束时只唤醒等待中的父任务。
        if managed:
            conn.execute(
                "UPDATE chat_thread_tasks SET prompt = prompt || ? WHERE task_id = ?",
                (f"\n委派结果 [{child['thread_id']}] {child['topic']}\n{text}", parent_id),
            )
        if parent["execution_state"] == "WAITING" and not self._has_open_children(conn, parent_id):
            if managed:
                conn.execute(
                    "UPDATE chat_thread_tasks SET state = 'PENDING', execution_state = 'QUEUED' WHERE task_id = ?",
                    (parent_id,),
                )
                self._release_task_leases([parent_id])
            else:
                conn.execute(
                    "UPDATE chat_thread_tasks SET execution_state = 'RUNNING' WHERE task_id = ?",
                    (parent_id,),
                )
        return not managed

    def _cancel_tree_in_tx(
        self, conn: sqlite3.Connection, thread_id: str, now: str, *, failed: bool = False, task_id: str = "",
    ) -> list[str]:
        """取消关联的委派树，执行失败时保留根任务供用户恢复。"""
        root = conn.execute(
            "SELECT * FROM chat_threads WHERE thread_id = ? AND status = 'ACTIVE'", (thread_id,)
        ).fetchone()
        if not root:
            return []
        affected = []
        if failed:
            # 多席线程失败仅作用于实际报错的任务。
            candidates = conn.execute(
                """SELECT task_id FROM chat_thread_tasks WHERE thread_id = ?
                   AND state IN ('PENDING', 'DELIVERED') AND execution_state != 'FAILED'
                   AND (? = '' OR task_id = ?)""",
                (thread_id, task_id, task_id),
            ).fetchall()
            if not candidates:
                return []
            if len(candidates) != 1:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, "请指定失败任务。", http_status=400)
            task_id = candidates[0]["task_id"]
            conn.execute(
                "UPDATE chat_thread_tasks SET state = 'PENDING', execution_state = 'FAILED' WHERE task_id = ?",
                (task_id,),
            )
            affected.append(task_id)

        # 仅沿显式关联向下遍历，不按主持席号推断归属。
        descendants = conn.execute(
            """WITH RECURSIVE tree(id) AS (
                   SELECT ?
                   UNION
                   SELECT c.thread_id FROM tree
                   JOIN chat_thread_tasks t ON t.thread_id = tree.id
                   JOIN chat_threads c ON c.parent_task_id = t.task_id
                   WHERE c.channel_id = ? AND c.status = 'ACTIVE'
                     AND (tree.id != ? OR ? = '' OR t.task_id = ?)
               ) SELECT id FROM tree WHERE id != ?""",
            (thread_id, root["channel_id"], thread_id, task_id if failed else "", task_id, thread_id),
        )
        cancelled = [row["id"] for row in descendants]
        if not failed:
            cancelled.append(thread_id)
        if cancelled:
            ids = json.dumps(cancelled)
            rows = conn.execute(
                """UPDATE chat_thread_tasks SET state = 'CANCELLED', execution_state = 'CANCELLED'
                   WHERE thread_id IN (SELECT value FROM json_each(?))
                     AND state IN ('PENDING', 'DELIVERED') RETURNING task_id""",
                (ids,),
            )
            affected.extend(row["task_id"] for row in rows)
            conn.execute(
                """UPDATE chat_threads SET status = 'CANCELLED', phase = 'DONE', closed_at = ?
                   WHERE thread_id IN (SELECT value FROM json_each(?))""",
                (now, ids),
            )

        # 整树取消时只向仍有效的上级报告根节点，避免唤醒被取消的中间席位。
        if root["kind"] == "DELEGATE":
            reason = "执行失败" if failed else "已取消"
            text = f"委派任务 {thread_id} {reason}。"
            deliver = self._record_child_outcome(conn, root, text)
            self._append_msg(
                conn, channel_id=root["channel_id"], thread_id=thread_id,
                sender_type="SYSTEM", msg_type="RESULT", target_seats=[root["host_seat"]],
                content=text, created_at=now, meta={"pending": [root["host_seat"]]} if deliver else {},
            )
        self._release_task_leases(affected)
        return affected

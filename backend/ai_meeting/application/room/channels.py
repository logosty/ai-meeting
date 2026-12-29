"""频道生命周期、清屏与历史清理。"""

from __future__ import annotations

import sqlite3
from typing import Any

from ai_meeting.application.room.rules import (
    BOT_CHANNEL_ID,
    BOT_CHANNEL_NAME,
    DEFAULT_CHANNEL_ID,
    DEFAULT_CHANNEL_NAME,
    FIXED_CHANNEL_IDS,
)
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class ChannelsMixin:
    """频道生命周期、清屏与历史清理。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    def _ensure_channel_in_tx(
        self, conn: sqlite3.Connection, channel_id: str, name: str = "", description: str = ""
    ) -> None:
        exists = conn.execute(
            "SELECT channel_id FROM chat_channels WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        if exists is None:
            if conn.execute("SELECT 1 FROM chat_retired_channels WHERE channel_id = ?", (channel_id,)).fetchone():
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "频道已删除，请使用新的邀请。", http_status=404)
            conn.execute(
                """INSERT INTO chat_channels(
                       channel_id, name, description, created_at, free_discussion_limit
                   ) VALUES (?, ?, ?, ?, ?)""",
                (
                    channel_id,
                    name or (DEFAULT_CHANNEL_NAME if channel_id == DEFAULT_CHANNEL_ID else channel_id),
                    description or "常驻多 AI 协作群聊，上线一次保持心跳待命，由你随时发话派活。",
                    self.clock.now().isoformat(),
                    self.free_discussion_max_broadcasts,
                ),
            )

    def ensure_default_channel(self) -> None:
        with self.db.write() as conn:
            self._ensure_channel_in_tx(conn, DEFAULT_CHANNEL_ID, DEFAULT_CHANNEL_NAME)
            self._ensure_channel_in_tx(
                conn,
                BOT_CHANNEL_ID,
                BOT_CHANNEL_NAME,
                "外部机器人专用常驻聊天室，承接飞书 Bot 默认消息与自动调度任务。",
            )

    def list_channels(self, *, desktop: bool = False) -> list[dict[str, Any]]:
        self.ensure_default_channel()
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT channel_id, name, description, created_at, free_discussion, free_discussion_limit, next_seq
                FROM chat_channels
                ORDER BY
                    CASE channel_id
                        WHEN ? THEN 0
                        WHEN ? THEN 1
                        ELSE 2
                    END,
                    created_at ASC
                """,
                (DEFAULT_CHANNEL_ID, BOT_CHANNEL_ID),
            ).fetchall()
            out = []
            for r in rows:
                cid = r["channel_id"]
                mcnt = conn.execute(
                    "SELECT COUNT(*) FROM chat_members WHERE channel_id = ? AND left_at IS NULL",
                    (cid,),
                ).fetchone()[0]
                tcnt = conn.execute(
                    "SELECT COUNT(*) FROM chat_threads WHERE channel_id = ? AND status = 'ACTIVE'",
                    (cid,),
                ).fetchone()[0]
                raw_limit = r["free_discussion_limit"]
                fd_limit = (
                    int(raw_limit)
                    if raw_limit is not None and int(raw_limit) > 0
                    else self.free_discussion_max_broadcasts
                )
                out.append(
                    {
                        "channel_id": cid,
                        "name": r["name"],
                        "description": r["description"],
                        "created_at": r["created_at"],
                        "free_discussion": bool(r["free_discussion"]),
                        "free_discussion_limit": fd_limit,
                        "active_members": len(self._online_members(conn, cid)) if desktop else int(mcnt),
                        **({"latest_seq": r["next_seq"] - 1} if desktop else {}),
                        "active_threads": int(tcnt),
                    }
                )
            return out

    def clear_channel(self, *, channel_id: str, through: int) -> dict[str, Any]:
        """更新公开消息的显示起点，传零恢复历史，不修改任务状态，并清理已清屏普通群聊的待投递标记。"""
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT cleared_before_seq FROM chat_channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if row is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "频道不存在。", http_status=404)
            if type(through) is not int or through < 0 or through >= self._next_seq(conn, channel_id):
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, "清屏位置无效，请刷新频道。")
            cursor = max(row["cleared_before_seq"], through) if through else 0
            conn.execute("UPDATE chat_channels SET cleared_before_seq = ? WHERE channel_id = ?", (cursor, channel_id))
            if cursor > 0:
                # 清理已清屏普通群聊的 pending，防止重连或恢复历史后重放旧消息；保留任务、线程提醒与下线指令。
                cleared = conn.execute(
                    """UPDATE chat_messages
                       SET meta_json = json_set(meta_json, '$.pending', json('[]'))
                       WHERE channel_id = ? AND seq <= ? AND visibility = 'PUBLIC'
                         AND msg_type = 'CHAT' AND thread_id IS NULL
                         AND COALESCE(json_extract(meta_json, '$.dissolve'), 0) != 1
                         AND json_array_length(meta_json, '$.pending') > 0
                       RETURNING seq""",
                    (channel_id, cursor),
                )
                cleared_seqs = {row["seq"] for row in cleared}
        if cursor > 0:
            # 保留未确认结果和下线指令的重投窗口。
            for key in [k for k in self._msg_deliveries if k[0] == channel_id and k[2] in cleared_seqs]:
                del self._msg_deliveries[key]
        return {"ok": True, "cleared_before_seq": cursor}

    def purge_cleared_history(self, *, channel_id: str) -> dict[str, Any]:
        """永久删除清屏前隐藏的非活跃历史消息与归档，并将清屏起点归零。"""
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT cleared_before_seq FROM chat_channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if row is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "频道不存在。", http_status=404)
            cursor = int(row["cleared_before_seq"] or 0)
            if cursor <= 0:
                return {"ok": True, "deleted": 0, "cleared_before_seq": 0}
            # 委派线程结束后结果可能尚未送达，待所有接收人确认后再允许清理。
            cur = conn.execute(
                """DELETE FROM chat_messages
                   WHERE channel_id = ? AND seq <= ?
                     AND COALESCE(json_array_length(meta_json, '$.pending'), 0) = 0
                     AND (thread_id IS NULL OR thread_id NOT IN (
                         SELECT thread_id FROM chat_threads WHERE channel_id = ? AND status = 'ACTIVE'
                     ))""",
                (channel_id, cursor, channel_id),
            )
            deleted = int(cur.rowcount or 0)
            conn.execute(
                """DELETE FROM chat_threads
                   WHERE channel_id = ? AND status != 'ACTIVE'
                     AND thread_id NOT IN (
                         SELECT DISTINCT thread_id FROM chat_messages
                         WHERE channel_id = ? AND thread_id IS NOT NULL
                     )""",
                (channel_id, channel_id),
            )
            conn.execute(
                "DELETE FROM chat_archives WHERE channel_id = ? AND up_to_seq <= ?",
                (channel_id, cursor),
            )
            conn.execute("UPDATE chat_channels SET cleared_before_seq = 0 WHERE channel_id = ?", (channel_id,))
        return {"ok": True, "deleted": deleted, "cleared_before_seq": 0}

    async def delete_channel(self, *, channel_id: str, created_at: str, latest_seq: int) -> dict[str, Any]:
        """删除指定的空闲频道及其关联记录。"""
        if channel_id in FIXED_CHANNEL_IDS:
            label = DEFAULT_CHANNEL_NAME if channel_id == DEFAULT_CHANNEL_ID else BOT_CHANNEL_NAME
            raise MeetingError(ErrorCode.FORBIDDEN, f"{label}不能删除。", http_status=409)
        with self.db.write() as conn:
            # 撤销期内若换了同号频道、出现新消息或有人入席，不能沿用旧的删除意图。
            channel = conn.execute(
                "SELECT created_at FROM chat_channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if channel is None or channel["created_at"] != created_at or self._next_seq(conn, channel_id) - 1 != latest_seq:
                raise MeetingError(ErrorCode.REQUEST_CONFLICT, "频道已变化，已取消删除。", http_status=409)
            if self._online_members(conn, channel_id) or conn.execute(
                "SELECT 1 FROM chat_threads WHERE channel_id = ? AND status = 'ACTIVE' LIMIT 1", (channel_id,)
            ).fetchone():
                raise MeetingError(ErrorCode.REQUEST_CONFLICT, "频道仍有在线成员或任务，暂时不能删除。", http_status=409)
            conn.execute("INSERT INTO chat_retired_channels(channel_id) VALUES (?)", (channel_id,))
            conn.execute("DELETE FROM chat_channels WHERE channel_id = ?", (channel_id,))

        self._release_task_leases([key for key, lease in self._task_leases.items() if lease.channel_id == channel_id])
        for cache in (self._msg_deliveries, self._pending_floor):
            for key in [k for k in cache if k[0] == channel_id]:
                del cache[key]
        await self._after_commit(channel_id)
        return {"ok": True, "channel_id": channel_id}

    def _next_channel_number(self, conn: sqlite3.Connection) -> str:
        """分配递增数字聊天室编号（从 101 开始递增）。"""
        rows = conn.execute("SELECT channel_id FROM chat_channels UNION ALL SELECT channel_id FROM chat_retired_channels").fetchall()
        nums = [int(r["channel_id"]) for r in rows if str(r["channel_id"]).isdigit()]
        return str((max(nums) + 1) if nums else 101)

    async def create_channel(self, *, topic: str = "") -> dict[str, Any]:
        """新建多开聊天室：编号自动 +1，传入主题则用主题，未传则默认为「聊天室 {编号}」。"""
        raw_topic = (topic or "").strip()
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            channel_id = self._next_channel_number(conn)
            name = raw_topic if raw_topic else f"聊天室 {channel_id}"
            conn.execute(
                """INSERT INTO chat_channels(
                       channel_id, name, description, created_at, free_discussion_limit
                   ) VALUES (?, ?, ?, ?, ?)""",
                (
                    channel_id,
                    name,
                    "独立协作聊天室，上线一次保持心跳待命，由你随时发话派活。",
                    now,
                    self.free_discussion_max_broadcasts,
                ),
            )
            seq = self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                content=f"已创建【{name}】（编号 {channel_id}），请各 AI 运行 am -c {channel_id} join 软件名。",
                created_at=now,
            )
        await self._after_commit(channel_id)
        return {
            "ok": True,
            "channel": {
                "channel_id": channel_id,
                "name": name,
                "created_at": now,
                "free_discussion": False,
                "free_discussion_limit": self.free_discussion_max_broadcasts,
                "active_members": 0,
                "active_threads": 0,
            },
        }

    async def dissolve_channel(
        self, *, channel_id: str = DEFAULT_CHANNEL_ID, text: str = "", force: bool = False
    ) -> dict[str, Any]:
        """发送结束下线通知，强制清场时同时取消频道未完成任务并释放席位。"""
        body = (text or "").strip() or "本次协作结束，请大家下线离开聊天室。"
        now = self.clock.now().isoformat()
        released_ids: list[str] = []
        with self.db.write() as conn:
            ch = conn.execute(
                "SELECT channel_id FROM chat_channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            online = list(self._online_members(conn, channel_id))
            seq = self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="USER",
                sender_name="我",
                msg_type="CHAT",
                target_seats=online,
                content=body,
                meta={"pending": online, "dissolve": True},
                created_at=now,
            )
            if force:
                # 即使席位已经离线，也要终止按席号投递的旧任务。
                conn.execute(
                    """UPDATE chat_thread_tasks SET state = 'CANCELLED'
                       WHERE channel_id = ? AND state IN ('PENDING', 'DELIVERED')""",
                    (channel_id,),
                )
                conn.execute(
                    """UPDATE chat_threads SET status = 'CANCELLED', phase = 'DONE', closed_at = ?
                       WHERE channel_id = ? AND status = 'ACTIVE'""",
                    (now, channel_id),
                )
                rows = conn.execute(
                    "SELECT member_id, seat FROM chat_members WHERE channel_id = ? AND left_at IS NULL",
                    (channel_id,),
                ).fetchall()
                released_ids = [r["member_id"] for r in rows]
                if released_ids:
                    conn.execute(
                        "UPDATE chat_members SET left_at = ?, leave_reason = 'REMOVED' WHERE channel_id = ? AND left_at IS NULL",
                        (now, channel_id),
                    )
                    self._clear_seat_pending(conn, channel_id, [r["seat"] for r in rows], dissolve_only=False)
                    self._append_msg(
                        conn,
                        channel_id=channel_id,
                        sender_type="SYSTEM",
                        msg_type="SYSTEM",
                        content=f"已强制清场，释放 {len(released_ids)} 个未离席席位。",
                        created_at=now,
                    )
        if force:
            self._release_task_leases([key for key, lease in self._task_leases.items() if lease.channel_id == channel_id])
        for mid in released_ids:
            self._release_member_state(mid)
        await self._after_commit(channel_id)
        return {
            "ok": True,
            "action": "DISSOLVE",
            "dissolved": True,
            "channel_id": channel_id,
            "seq": seq,
            "notified": online,
            "released": len(released_ids),
        }

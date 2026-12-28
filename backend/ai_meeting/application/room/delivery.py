"""消息写入、待投递队列与确认。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any


class DeliveryMixin:
    """消息写入、待投递队列与确认。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    def _next_seq(self, conn: sqlite3.Connection, channel_id: str) -> int:
        row = conn.execute(
            "SELECT next_seq FROM chat_channels WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        return int(row["next_seq"]) if row else 1

    def _append_msg(
        self,
        conn: sqlite3.Connection,
        *,
        channel_id: str,
        sender_type: str,
        msg_type: str,
        content: str,
        thread_id: str | None = None,
        sender_seat: str = "",
        sender_name: str = "",
        visibility: str = "PUBLIC",
        target_seats: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> int:
        seq = self._next_seq(conn, channel_id)
        now = created_at or self.clock.now().isoformat()
        conn.execute(
            """
            INSERT INTO chat_messages(
                channel_id, seq, thread_id, sender_type, sender_seat, sender_name,
                msg_type, visibility, target_seats_json, content, meta_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                channel_id,
                seq,
                thread_id,
                sender_type,
                sender_seat,
                sender_name,
                msg_type,
                visibility,
                json.dumps(target_seats or [], ensure_ascii=False),
                content,
                json.dumps(meta or {}, ensure_ascii=False),
                now,
            ),
        )
        return seq

    def _ack_message(
        self, conn: sqlite3.Connection, channel_id: str, member: sqlite3.Row, ack_seq: int | None
    ) -> None:
        """确认当前席位已读消息，供下一次等待或交卷复用。"""
        seat = member["seat"]
        member_id = member["member_id"]
        if isinstance(ack_seq, int) and not isinstance(ack_seq, bool) and ack_seq > 0:
            # 仅允许清除本频道、PUBLIC 且当前席位在 pending 里的确认项，防止越权 ACK。
            cur = conn.execute(
                """UPDATE chat_messages
                   SET meta_json = json_set(
                       meta_json,
                       '$.pending',
                       json(COALESCE((
                           SELECT json_group_array(value)
                           FROM json_each(meta_json, '$.pending')
                           WHERE value != ?
                       ), '[]'))
                   )
                   WHERE channel_id = ? AND seq = ? AND visibility = 'PUBLIC'
                     AND EXISTS (SELECT 1 FROM json_each(meta_json, '$.pending') WHERE value = ?)""",
                (seat, channel_id, ack_seq, seat),
            )
            if cur.rowcount > 0:
                self._msg_deliveries.pop((channel_id, member_id, ack_seq), None)
                if ack_seq > int(member["last_delivered_seq"] or 0):
                    conn.execute(
                        "UPDATE chat_members SET last_delivered_seq = ? WHERE member_id = ?",
                        (ack_seq, member_id),
                    )

    @staticmethod
    def _clear_seat_pending(
        conn: sqlite3.Connection,
        channel_id: str,
        seats: list[str],
        *,
        dissolve_only: bool = False,
    ) -> None:
        """从历史未确认提醒中移除指定席位，避免前任消息波及新入席会话。"""
        targets = {(s or "").strip().upper() for s in seats if (s or "").strip()}
        if not targets:
            return
        if dissolve_only:
            rows = conn.execute(
                """SELECT seq, meta_json FROM chat_messages
                   WHERE channel_id = ? AND json_extract(meta_json, '$.dissolve') = 1
                     AND json_array_length(COALESCE(json_extract(meta_json, '$.pending'), '[]')) > 0""",
                (channel_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT seq, meta_json FROM chat_messages
                   WHERE channel_id = ?
                     AND json_array_length(COALESCE(json_extract(meta_json, '$.pending'), '[]')) > 0""",
                (channel_id,),
            ).fetchall()
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            pending = meta.get("pending")
            if not isinstance(pending, list):
                continue
            remaining = [p for p in pending if str(p).strip().upper() not in targets]
            if len(remaining) != len(pending):
                meta["pending"] = remaining
                conn.execute(
                    "UPDATE chat_messages SET meta_json = ? WHERE channel_id = ? AND seq = ?",
                    (json.dumps(meta, ensure_ascii=False), channel_id, row["seq"]),
                )

    @staticmethod
    def _has_pending_dissolve(
        conn: sqlite3.Connection, channel_id: str, seat: str | None = None
    ) -> bool:
        """检查频道或指定席位是否存在尚未确认的结束下线指令。"""
        if seat:
            row = conn.execute(
                """SELECT 1 FROM chat_messages
                   WHERE channel_id = ? AND json_extract(meta_json, '$.dissolve') = 1
                     AND EXISTS (SELECT 1 FROM json_each(meta_json, '$.pending') WHERE value = ?)
                   LIMIT 1""",
                (channel_id, seat),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT 1 FROM chat_messages
                   WHERE channel_id = ? AND json_extract(meta_json, '$.dissolve') = 1
                     AND json_array_length(COALESCE(json_extract(meta_json, '$.pending'), '[]')) > 0
                   LIMIT 1""",
                (channel_id,),
            ).fetchone()
        return row is not None

    def _next_message(
        self,
        conn: sqlite3.Connection,
        channel_id: str,
        member: sqlite3.Row,
        ack_seq: int | None,
        now_ts: float,
    ) -> tuple[dict[str, Any] | None, float | None]:
        """确认本人 pending 提醒并返回最早可投递消息（未 ACK 过重投窗口可同会话重投）。"""
        self._ack_message(conn, channel_id, member, ack_seq)
        seat = member["seat"]
        member_id = member["member_id"]
        floor_key = (channel_id, seat)
        floor = self._pending_floor.get(floor_key, 0)
        ch_row = conn.execute(
            "SELECT cleared_before_seq FROM chat_channels WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        cleared_before = int(ch_row["cleared_before_seq"] or 0) if ch_row else 0
        max_seq = self._next_seq(conn, channel_id) - 1
        rows = conn.execute(
            """SELECT seq, sender_seat, sender_type, target_seats_json, content, thread_id, msg_type, meta_json
               FROM chat_messages
               WHERE channel_id = ? AND seq > ? AND visibility = 'PUBLIC'
                 AND EXISTS (SELECT 1 FROM json_each(meta_json, '$.pending') WHERE value = ?)
                 AND NOT (
                     msg_type = 'CHAT' AND thread_id IS NULL AND seq <= ?
                     AND COALESCE(json_extract(meta_json, '$.dissolve'), 0) != 1
                 )
               ORDER BY seq ASC""",
            (channel_id, floor, seat, cleared_before),
        ).fetchall()
        if not rows:
            self._pending_floor[floor_key] = max_seq
        else:
            self._pending_floor[floor_key] = int(rows[0]["seq"]) - 1
        next_retry_at: float | None = None
        for row in rows:
            key = (channel_id, member_id, int(row["seq"]))
            prev_exp = self._msg_deliveries.get(key)
            if prev_exp is None or now_ts >= prev_exp:
                redelivered = prev_exp is not None
                self._msg_deliveries[key] = now_ts + self.message_retry_seconds
                try:
                    msg_meta = json.loads(row["meta_json"] or "{}")
                    if not isinstance(msg_meta, dict):
                        msg_meta = {}
                except (json.JSONDecodeError, TypeError):
                    msg_meta = {}
                channel_host = self._channel_host_seat(conn, channel_id)
                fd_enabled, fd_limit = self._get_free_discussion_config(conn, channel_id)
                hint = ""
                try:
                    raw_targets = json.loads(row["target_seats_json"] or "[]")
                    target_seats = [str(t) for t in raw_targets] if isinstance(raw_targets, list) else []
                except (json.JSONDecodeError, TypeError):
                    target_seats = []
                payload: dict[str, Any] = {
                    "ok": True,
                    "action": "MESSAGE",
                    "channel_id": channel_id,
                    "from": row["sender_seat"] or row["sender_type"],
                    "seq": row["seq"],
                    "content": row["content"],
                    "thread_id": row["thread_id"],
                    "type": row["msg_type"],
                    "target_seats": target_seats,
                    "host_seat": channel_host,
                    "redelivered": redelivered,
                    "free_discussion": fd_enabled,
                }
                if msg_meta.get("host_change"):
                    payload["host_change"] = True
                    if msg_meta.get("prev_host_seat"):
                        payload["prev_host_seat"] = msg_meta["prev_host_seat"]
                    if not channel_host:
                        payload["host_cleared"] = True
                if msg_meta.get("dissolve"):
                    payload["dissolve"] = True
                    payload["must_leave"] = True
                    hint += " 收到结束下线通知，请立即停止续调 am wait 并执行 am leave 离席。"
                if fd_enabled:
                    _, fd_used = self._free_discussion_round_stats(conn, channel_id)
                    fd_left = max(0, fd_limit - fd_used)
                    if fd_left > 0:
                        payload["broadcast_left"] = fd_left
                        if fd_left <= 3:
                            hint += f" 自由讨论仅剩 {fd_left} 条广播，请合并发言准备收口。"
                    else:
                        hint += " 本轮自由讨论广播额度已用尽，后续发言仅落历史记录不再互投。"
                payload["hint"] = hint.strip()
                return payload, None
            if next_retry_at is None or prev_exp < next_retry_at:
                next_retry_at = prev_exp
        return None, next_retry_at

    def latest_channel_seq(self, channel_id: str) -> int:
        """返回频道已分配的最大序号，清理历史后仍可作为轮次游标。"""
        with self.db.read() as conn:
            return self._next_seq(conn, channel_id) - 1

    def drain_ready_messages(
        self,
        *,
        channel_id: str,
        binding: str,
        after_seq: int,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """取出本席位后续已就绪的普通待处理消息，静默确认 host_change，遇到 dissolve 立即停下。"""
        items: list[dict[str, Any]] = []
        now_ts = self._now_ts()
        with self.db.write() as conn:
            member = self._auth_member(conn, channel_id, binding)
            seat = member["seat"]
            member_id = member["member_id"]
            ch_row = conn.execute(
                "SELECT cleared_before_seq FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            cleared_before = int(ch_row["cleared_before_seq"] or 0) if ch_row else 0
            rows = conn.execute(
                """SELECT seq, sender_seat, sender_type, target_seats_json, content, thread_id, msg_type, meta_json
                   FROM chat_messages
                   WHERE channel_id = ? AND seq > ? AND visibility = 'PUBLIC'
                     AND EXISTS (SELECT 1 FROM json_each(meta_json, '$.pending') WHERE value = ?)
                     AND NOT (
                         msg_type = 'CHAT' AND thread_id IS NULL AND seq <= ?
                         AND COALESCE(json_extract(meta_json, '$.dissolve'), 0) != 1
                     )
                   ORDER BY seq ASC""",
                (channel_id, int(after_seq), seat, cleared_before),
            ).fetchall()
            channel_host = self._channel_host_seat(conn, channel_id)
            fd_enabled, fd_limit = self._get_free_discussion_config(conn, channel_id)
            for row in rows:
                if len(items) >= max(1, int(limit)):
                    break
                try:
                    msg_meta = json.loads(row["meta_json"] or "{}")
                    if not isinstance(msg_meta, dict):
                        msg_meta = {}
                except (json.JSONDecodeError, TypeError):
                    msg_meta = {}
                if msg_meta.get("dissolve"):
                    break
                seq = int(row["seq"])
                if msg_meta.get("host_change"):
                    self._ack_message(conn, channel_id, member, seq)
                    continue
                self._msg_deliveries[(channel_id, member_id, seq)] = now_ts + self.message_retry_seconds
                try:
                    raw_targets = json.loads(row["target_seats_json"] or "[]")
                    target_seats = [str(t) for t in raw_targets] if isinstance(raw_targets, list) else []
                except (json.JSONDecodeError, TypeError):
                    target_seats = []
                payload: dict[str, Any] = {
                    "ok": True,
                    "action": "MESSAGE",
                    "channel_id": channel_id,
                    "from": row["sender_seat"] or row["sender_type"],
                    "seq": seq,
                    "content": row["content"],
                    "thread_id": row["thread_id"],
                    "type": row["msg_type"],
                    "target_seats": target_seats,
                    "host_seat": channel_host,
                    "redelivered": False,
                    "free_discussion": fd_enabled,
                }
                if fd_enabled:
                    _, fd_used = self._free_discussion_round_stats(conn, channel_id)
                    payload["broadcast_left"] = max(0, fd_limit - fd_used)
                items.append(payload)
        return items

    def ack_messages(self, *, channel_id: str, binding: str, seqs: list[int]) -> None:
        """批量确认本席位已读的多条消息。"""
        if not seqs:
            return
        with self.db.write() as conn:
            member = self._auth_member(conn, channel_id, binding)
            for seq in seqs:
                self._ack_message(conn, channel_id, member, seq)

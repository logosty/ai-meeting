"""自由讨论配置、广播额度与收敛判定。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ai_meeting.application.room.rules import FREE_DISCUSSION_LIMIT_MAX
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class DiscussionMixin:
    """自由讨论配置、广播额度与收敛判定。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    def _get_free_discussion_config(self, conn: sqlite3.Connection, channel_id: str) -> tuple[bool, int]:
        row = conn.execute(
            "SELECT free_discussion, free_discussion_limit FROM chat_channels WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        if row is None:
            return False, self.free_discussion_max_broadcasts
        raw_limit = row["free_discussion_limit"]
        limit = (
            int(raw_limit)
            if raw_limit is not None and int(raw_limit) > 0
            else self.free_discussion_max_broadcasts
        )
        return bool(row["free_discussion"]), limit

    def _is_free_discussion_enabled(self, conn: sqlite3.Connection, channel_id: str) -> bool:
        return self._get_free_discussion_config(conn, channel_id)[0]

    def _free_discussion_round_stats(self, conn: sqlite3.Connection, channel_id: str) -> tuple[int, int]:
        """返回 (最近一次用户群聊 seq, 本轮已触发的自由讨论 AI 广播条数)。"""
        last_user_row = conn.execute(
            """SELECT COALESCE(MAX(seq), 0) AS last_seq
               FROM chat_messages
               WHERE channel_id = ? AND sender_type = 'USER'
                 AND msg_type = 'CHAT' AND thread_id IS NULL""",
            (channel_id,),
        ).fetchone()
        last_user_seq = int(last_user_row["last_seq"]) if last_user_row else 0
        cnt_row = conn.execute(
            """SELECT COUNT(*) AS cnt
               FROM chat_messages
               WHERE channel_id = ? AND seq > ?
                 AND sender_type = 'AI' AND msg_type = 'CHAT' AND thread_id IS NULL
                 AND json_extract(meta_json, '$.free_discussion_broadcast') = 1""",
            (channel_id, last_user_seq),
        ).fetchone()
        return last_user_seq, int(cnt_row["cnt"]) if cnt_row else 0

    def _free_discussion_broadcast_count(self, conn: sqlite3.Connection, channel_id: str) -> int:
        """统计自最近一次用户群聊以来本频道已触发的自由讨论 AI 广播条数。"""
        _, cnt = self._free_discussion_round_stats(conn, channel_id)
        return cnt

    async def set_free_discussion(
        self,
        *,
        channel_id: str,
        enabled: bool | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """更新指定频道的自由讨论开关和/或广播上限。"""
        if enabled is None and limit is None:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "请至少提供 enabled 或 limit 参数。", http_status=400)
        if enabled is not None and not isinstance(enabled, bool):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "enabled 必须为布尔值。", http_status=400)
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= FREE_DISCUSSION_LIMIT_MAX)
        ):
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"limit 必须为 1 到 {FREE_DISCUSSION_LIMIT_MAX} 之间的整数。",
                http_status=400,
            )

        with self.db.write() as conn:
            ch = conn.execute(
                "SELECT channel_id, free_discussion, free_discussion_limit FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            new_enabled = bool(ch["free_discussion"]) if enabled is None else enabled
            cur_limit = (
                int(ch["free_discussion_limit"])
                if ch["free_discussion_limit"] is not None and int(ch["free_discussion_limit"]) > 0
                else self.free_discussion_max_broadcasts
            )
            new_limit = cur_limit if limit is None else limit
            conn.execute(
                "UPDATE chat_channels SET free_discussion = ?, free_discussion_limit = ? WHERE channel_id = ?",
                (1 if new_enabled else 0, new_limit, channel_id),
            )
        result: dict[str, Any] = {
            "ok": True,
            "channel_id": channel_id,
            "free_discussion": new_enabled,
        }
        if limit is not None:
            result["free_discussion_limit"] = new_limit
        return result

    def get_free_discussion_convergence_state(
        self,
        *,
        channel_id: str,
        managed_seats: list[str],
    ) -> dict[str, Any]:
        """判断当前频道自由讨论是否已全员收敛、需要触发主持人终结收口。"""
        with self.db.read() as conn:
            ch = conn.execute(
                "SELECT free_discussion, host_seat, cleared_before_seq FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if ch is None or not bool(ch["free_discussion"]):
                return {"eligible": False}
            host_seat = (ch["host_seat"] or "").strip().upper()
            if not host_seat:
                return {"eligible": False}
            active_th = conn.execute(
                "SELECT 1 FROM chat_threads WHERE channel_id = ? AND status = 'ACTIVE' LIMIT 1",
                (channel_id,),
            ).fetchone()
            if active_th is not None:
                return {"eligible": False}
            last_user_seq, fd_used = self._free_discussion_round_stats(conn, channel_id)
            if fd_used < 2:
                return {"eligible": False}
            latest = conn.execute(
                """SELECT seq, sender_type, sender_seat, meta_json, created_at
                   FROM chat_messages
                   WHERE channel_id = ? AND thread_id IS NULL AND msg_type = 'CHAT' AND visibility = 'PUBLIC'
                   ORDER BY seq DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
            if latest is None:
                return {"eligible": False}
            latest_seq = int(latest["seq"])
            if latest_seq <= last_user_seq:
                return {"eligible": False}
            try:
                latest_meta = json.loads(latest["meta_json"] or "{}")
                if not isinstance(latest_meta, dict):
                    latest_meta = {}
            except (json.JSONDecodeError, TypeError):
                latest_meta = {}
            if latest_meta.get("free_discussion_wrapup"):
                return {"eligible": False}
            latest_seat = (latest["sender_seat"] or "").strip().upper()
            if latest["sender_type"] == "AI" and latest_seat == host_seat:
                return {"eligible": False}
            cleared_before = int(ch["cleared_before_seq"] or 0)
            if managed_seats:
                seat_set = {s.strip().upper() for s in managed_seats if s and s.strip()}
                pending_rows = conn.execute(
                    """SELECT meta_json
                       FROM chat_messages
                       WHERE channel_id = ? AND seq > ? AND visibility = 'PUBLIC'
                         AND json_array_length(COALESCE(json_extract(meta_json, '$.pending'), '[]')) > 0""",
                    (channel_id, cleared_before),
                ).fetchall()
                for row in pending_rows:
                    try:
                        meta = json.loads(row["meta_json"] or "{}")
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(meta, dict):
                        continue
                    pending_list = meta.get("pending") or []
                    if any(str(s).strip().upper() in seat_set for s in pending_list):
                        return {"eligible": False}
            return {
                "eligible": True,
                "host_seat": host_seat,
                "last_user_seq": last_user_seq,
                "latest_seq": latest_seq,
                "latest_created_at": str(latest["created_at"] or ""),
                "fd_used": fd_used,
            }

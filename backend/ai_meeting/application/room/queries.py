"""频道状态、历史记录与轮次活动查询。"""

from __future__ import annotations

import json
from typing import Any

from ai_meeting.application.room.rules import (
    DEFAULT_CHANNEL_ID,
    match_ide_default_tags,
    merge_effective_tags,
)
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class QueriesMixin:
    """频道状态、历史记录与轮次活动查询。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    def get_channel_state(self, channel_id: str = DEFAULT_CHANNEL_ID, *, desktop: bool = False) -> dict[str, Any]:
        """读取在线成员与活动线程，不加载聊天历史。"""
        now = self.clock.now()
        with self.db.read() as conn:
            ch = conn.execute(
                "SELECT channel_id, name, description, created_at, free_discussion, free_discussion_limit, host_seat, seat_limit, cleared_before_seq, workspace_path, allow_host_spawn FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            host_seat = (ch["host_seat"] or "").strip().upper()
            member_rows = conn.execute(
                "SELECT * FROM chat_members WHERE channel_id = ? AND left_at IS NULL ORDER BY seat ASC",
                (channel_id,),
            ).fetchall()
            busy_seats = self._busy_seats(conn, channel_id)
            seat_tags = self._load_seat_tags(conn, channel_id)
            ide_defaults = self._load_ide_defaults(conn)
            ide_tags_map = {name.lower(): tags for name, tags in ide_defaults.items()}
            members = []
            for m in member_rows:
                status, idle_s = self._compute_online_status(m, m["seat"] in busy_seats, now)
                defaults = match_ide_default_tags(m["display_name"], ide_tags_map)
                effective_tags, _ = merge_effective_tags(seat_tags.get(m["seat"], []), defaults)
                members.append(
                    {
                        "member_id": m["member_id"],
                        "seat": m["seat"],
                        "display_name": m["display_name"],
                        "is_host": m["seat"].strip().upper() == host_seat,
                        "tags": effective_tags,
                        "defaults": defaults,
                        "online_status": status,
                        "listening": self._is_listening(m["member_id"]),
                        "idle_seconds": idle_s,
                        "spawned_by": (m["spawned_by"] or "").strip().upper(),
                    }
                )
            removed_rows = conn.execute(
                "SELECT seat, display_name, status, invite_token_hash FROM chat_removed_seats "
                "WHERE channel_id = ? ORDER BY seat ASC",
                (channel_id,),
            ).fetchall()
            removed_seats = [
                {
                    "seat": r["seat"],
                    "display_name": r["display_name"],
                    "status": (r["status"] or "REMOVED").upper(),
                    "has_invite": bool(r["invite_token_hash"]),
                }
                for r in removed_rows
            ]
            threads = conn.execute(
                "SELECT thread_id, kind, phase, host_seat, topic, parent_task_id FROM chat_threads "
                "WHERE channel_id = ? AND status = 'ACTIVE' ORDER BY created_at DESC",
                (channel_id,),
            ).fetchall()
            task_map = {}
            positions = {}
            for task in conn.execute(
                """SELECT t.thread_id, t.task_id, t.assignee_seat AS seat, t.execution_state, t.state
                   FROM chat_thread_tasks t JOIN chat_threads h ON t.thread_id = h.thread_id
                   WHERE h.channel_id = ? AND h.status = 'ACTIVE' AND t.round_num = h.round_num
                   AND t.phase = h.phase ORDER BY t.priority_seq DESC, t.created_at, t.rowid""", (channel_id,)
            ):
                item = dict(task)
                position = 0
                if item.pop("state") == "PENDING" and task["execution_state"] == "QUEUED":
                    seat = task["seat"]
                    position = positions[seat] = positions.get(seat, 0) + 1
                item["queue_position"] = position
                task_map.setdefault(task["thread_id"], []).append(item)
            return {
                "channel": {
                    "host_seat": host_seat,
                    "seat_limit": ch["seat_limit"],
                    "workspace_path": ch["workspace_path"] or "",
                    "allow_host_spawn": bool(ch["allow_host_spawn"]),
                },
                "free_discussion": bool(ch["free_discussion"]),
                "seat_tags": seat_tags,
                "ide_defaults": ide_defaults,
                "members": members,
                "removed_seats": removed_seats,
                "threads": [dict(t, tasks=task_map.get(t["thread_id"], [])) for t in threads],
                **({
                    "global_workspace": self._read_global_workspace(conn),
                    "cli_presets": self._read_cli_presets(conn),
                } if desktop else {}),
            }

    def get_public_status(self, channel_id: str = DEFAULT_CHANNEL_ID, *, desktop: bool = False) -> dict[str, Any]:
        """供 am status 使用的紧凑在线状态视图。"""
        st = self.get_channel_state(channel_id=channel_id, desktop=desktop)
        host_seat = st["channel"].get("host_seat", "")
        host_online = bool(host_seat) and any(
            m["seat"] == host_seat and m["online_status"] != "STALE" for m in st["members"]
        )
        return {
            "ok": True,
            "channel_id": channel_id,
            "host_seat": host_seat,
            "host_online": host_online,
            "seat_limit": st["channel"]["seat_limit"],
            # 仅管理窗口需要配置来源和移除状态，避免增加 AI 的状态查询开销。
            **(
                {
                    "seat_tags": st["seat_tags"],
                    "ide_defaults": st["ide_defaults"],
                    "removed_seats": st["removed_seats"],
                    "workspace_path": st["channel"].get("workspace_path") or "",
                    "global_workspace": st["global_workspace"],
                    "cli_presets": st["cli_presets"],
                }
                if desktop
                else {}
            ),
            "free_discussion": bool(st["free_discussion"]),
            "allow_host_spawn": bool(st["channel"].get("allow_host_spawn", True)),
            "online_members": [
                {
                    "seat": m["seat"],
                    "display_name": m["display_name"],
                    "status": m["online_status"],
                    "reachable": m["online_status"] != "STALE",
                    "idle_s": m["idle_seconds"],
                    "is_host": m["is_host"],
                    "tags": m["tags"],
                    **({"spawned_by": m["spawned_by"]} if m.get("spawned_by") else {}),
                    **(
                        {
                            "member_id": m["member_id"],
                            "listening": m["listening"],
                            "defaults": m["defaults"],
                        }
                        if desktop
                        else {}
                    ),
                }
                for m in st["members"]
            ],
            "active_threads": [
                {
                    "thread_id": t["thread_id"],
                    "kind": t["kind"],
                    "phase": t["phase"],
                    "host_seat": t["host_seat"],
                    "topic": t["topic"][:80],
                    "parent_task_id": t["parent_task_id"],
                    "tasks": t["tasks"],
                }
                for t in st["threads"]
            ],
        }

    def inspect_interrupt_signal(
        self,
        *,
        channel_id: str,
        binding: str,
        active_thread_id: str = "",
        active_task_id: str = "",
        since_seq: int = 0,
    ) -> dict[str, Any] | None:
        """只读窥探当前托管席位是否收到 L1/L2 中断信号（不消费消息、不改状态）。"""
        with self.db.read() as conn:
            try:
                member, removed_resp = self._auth_member_or_removed(conn, channel_id, binding)
            except MeetingError:
                return {"level": "L1", "reason": "removed"}
            if removed_resp is not None or member is None:
                return {"level": "L1", "reason": "removed"}
            seat = member["seat"].strip().upper()
            if self._has_pending_dissolve(conn, channel_id, seat):
                return {"level": "L1", "reason": "dissolve"}
            if active_thread_id:
                th = conn.execute(
                    "SELECT status FROM chat_threads WHERE thread_id = ?",
                    (active_thread_id,),
                ).fetchone()
                if th is None or th["status"] != "ACTIVE":
                    return {"level": "L1", "reason": "task_cancelled"}
            if active_task_id:
                trow = conn.execute(
                    "SELECT state, execution_state FROM chat_thread_tasks WHERE task_id = ?",
                    (active_task_id,),
                ).fetchone()
                if trow and trow["execution_state"] == "INTERRUPTING":
                    return {"level": "L1", "reason": "switch"}
                if trow is None or trow["state"] == "CANCELLED":
                    return {"level": "L1", "reason": "task_cancelled"}

            # L2：仅对来自用户或当前主持人的定向中途提醒触发软中断，避免旁听/同伴广播打断。
            host_seat = self._channel_host_seat(conn, channel_id)
            rows = conn.execute(
                """
                SELECT seq, sender_type, sender_seat, target_seats_json, meta_json
                FROM chat_messages
                WHERE channel_id = ? AND visibility = 'PUBLIC' AND seq > ?
                  AND EXISTS (SELECT 1 FROM json_each(meta_json, '$.pending') WHERE UPPER(value) = ?)
                ORDER BY seq DESC LIMIT 10
                """,
                (channel_id, int(since_seq or 0), seat),
            ).fetchall()
            for row in rows:
                try:
                    meta = json.loads(row["meta_json"] or "{}")
                    if not isinstance(meta, dict):
                        meta = {}
                except (json.JSONDecodeError, TypeError):
                    meta = {}
                if meta.get("host_change") or meta.get("free_discussion_broadcast") or meta.get("dissolve"):
                    continue
                sender_type = (row["sender_type"] or "").strip().upper()
                sender_seat = (row["sender_seat"] or "").strip().upper()
                if sender_type == "SYSTEM":
                    continue
                try:
                    targets = [str(s).strip().upper() for s in json.loads(row["target_seats_json"] or "[]")]
                except (json.JSONDecodeError, TypeError):
                    targets = []
                is_user = sender_type == "USER"
                is_host = bool(host_seat) and sender_type == "AI" and sender_seat == host_seat and sender_seat != seat
                if is_user or (is_host and seat in targets):
                    return {
                        "level": "L2",
                        "reason": "redirect",
                        "seq": int(row["seq"]),
                        "from": "USER" if is_user else sender_seat,
                    }
        return None

    def latest_member_activity(self, channel_id: str, seat: str) -> tuple[int, int]:
        """查询该席位最新公开聊天序号（不含 am contact 委派/定向提醒）及发起中的委派子线程数量。"""
        with self.db.read() as conn:
            msg_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM chat_messages "
                "WHERE channel_id = ? AND sender_type = 'AI' AND sender_seat = ? "
                "AND msg_type = 'CHAT' AND COALESCE(target_seats_json, '[]') = '[]'",
                (channel_id, seat),
            ).fetchone()
            del_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM chat_threads "
                "WHERE channel_id = ? AND kind = 'DELEGATE' AND host_seat = ? AND status = 'ACTIVE'",
                (channel_id, seat),
            ).fetchone()
        return int(msg_row["max_seq"]), int(del_row["cnt"])

    def get_public_history(
        self,
        *,
        channel_id: str = DEFAULT_CHANNEL_ID,
        after_seq: int = 0,
        limit: int = 30,
    ) -> dict[str, Any]:
        """只读获取频道公开消息历史，严格过滤 PRIVATE 意见与内部 meta。"""
        clamped_limit = max(1, min(int(limit), 100))
        cursor = int(after_seq)
        with self.db.read() as conn:
            ch = conn.execute(
                "SELECT channel_id, free_discussion, free_discussion_limit, cleared_before_seq FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            cleared_before = int(ch["cleared_before_seq"] or 0)
            fd_enabled, fd_limit = self._get_free_discussion_config(conn, channel_id)
            _, fd_used = self._free_discussion_round_stats(conn, channel_id)
            if cursor <= 0:
                rows = conn.execute(
                    """SELECT seq, thread_id, sender_type, sender_seat, sender_name,
                              msg_type, target_seats_json, content, meta_json, created_at
                       FROM chat_messages
                       WHERE channel_id = ? AND visibility = 'PUBLIC' AND seq > ?
                       ORDER BY seq DESC LIMIT ?""",
                    (channel_id, cleared_before, clamped_limit),
                ).fetchall()
                rows.reverse()
            else:
                rows = conn.execute(
                    """SELECT seq, thread_id, sender_type, sender_seat, sender_name,
                              msg_type, target_seats_json, content, meta_json, created_at
                       FROM chat_messages
                       WHERE channel_id = ? AND visibility = 'PUBLIC' AND seq > ?
                       ORDER BY seq ASC LIMIT ?""",
                    (channel_id, max(cursor, cleared_before), clamped_limit),
                ).fetchall()

        messages = []
        for r in rows:
            try:
                raw_targets = json.loads(r["target_seats_json"] or "[]")
                targets = [t for t in raw_targets if isinstance(t, str) and t.strip()]
            except (json.JSONDecodeError, TypeError):
                targets = []
            item: dict[str, Any] = {
                "seq": int(r["seq"]),
                "thread_id": r["thread_id"],
                "from": r["sender_name"] or r["sender_seat"] or r["sender_type"],
                "seat": r["sender_seat"],
                "type": r["msg_type"],
                "target_seats": targets,
                "content": r["content"],
                "created_at": r["created_at"],
            }
            try:
                raw_meta = json.loads(r["meta_json"] or "{}")
                if isinstance(raw_meta, dict) and isinstance(raw_meta.get("usage"), dict) and raw_meta["usage"]:
                    item["usage"] = raw_meta["usage"]
            except (json.JSONDecodeError, TypeError):
                pass
            messages.append(item)
        return {
            "ok": True,
            "channel_id": channel_id,
            "free_discussion": fd_enabled,
            "free_discussion_used": fd_used,
            "free_discussion_limit": fd_limit,
            "cleared_before_seq": cleared_before,
            "messages": messages,
        }

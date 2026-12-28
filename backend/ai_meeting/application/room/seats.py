"""席位分配、标签、主持权限与 IDE 默认设置。"""

from __future__ import annotations

import json
import sqlite3
import string
from typing import Any

from ai_meeting.application.room.rules import normalize_ide_name, normalize_seat_tags
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class SeatsMixin:
    """席位分配、标签、主持权限与 IDE 默认设置。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    def _load_seat_tags(self, conn: sqlite3.Connection, channel_id: str) -> dict[str, list[str]]:
        rows = conn.execute(
            "SELECT seat, tags_json FROM chat_seat_tags WHERE channel_id = ?",
            (channel_id,),
        ).fetchall()
        result: dict[str, list[str]] = {}
        for row in rows:
            try:
                parsed = json.loads(row["tags_json"] or "[]")
            except json.JSONDecodeError:
                parsed = []
            if isinstance(parsed, list):
                result[row["seat"]] = [t for t in parsed if isinstance(t, str)]
        return result

    @staticmethod
    def _seats(conn: sqlite3.Connection, channel_id: str) -> str:
        row = conn.execute("SELECT seat_limit FROM chat_channels WHERE channel_id = ?", (channel_id,)).fetchone()
        if row is None:
            raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
        return string.ascii_uppercase[:row["seat_limit"]]

    @classmethod
    def _check_seat(cls, conn: sqlite3.Connection, channel_id: str, seat: str) -> None:
        seats = cls._seats(conn, channel_id)
        if len(seat) != 1 or seat not in seats:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"当前频道仅开放 A 至 {seats[-1]} 席。")

    def set_seat_limit(self, *, channel_id: str, limit: int) -> dict[str, Any]:
        """调整频道席位数量，不挤掉现有席位或未完成任务。"""
        if type(limit) is not int or not 1 <= limit <= 26:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "每个频道可设置 1 至 26 席。")
        with self.db.write() as conn:
            if limit < len(self._seats(conn, channel_id)):
                occupied = {row["seat"] for row in conn.execute(
                    "SELECT seat FROM chat_members WHERE channel_id = ? AND left_at IS NULL", (channel_id,)
                )}
                occupied.update(self._busy_seats(conn, channel_id))
                occupied.add(self._channel_host_seat(conn, channel_id))
                blocked = sorted(occupied.intersection(string.ascii_uppercase[limit:]))
                if blocked:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT,
                        f"{'、'.join(blocked)} 席仍有成员、任务或主持人，请先释放这些席位。")
            conn.execute("UPDATE chat_channels SET seat_limit = ? WHERE channel_id = ?", (limit, channel_id))
        return {"ok": True, "seat_limit": limit}

    async def set_seat_tags(
        self,
        *,
        channel_id: str,
        seat: str,
        tags: list[str],
    ) -> dict[str, Any]:
        """设置指定频道席位的持久标签。"""
        norm_seat = seat.strip().upper()
        if not norm_seat:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "席位不能为空。", http_status=400)
        norm_tags = normalize_seat_tags(tags)
        now = self.clock.now().isoformat()

        with self.db.write() as conn:
            ch = conn.execute(
                "SELECT channel_id FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            self._check_seat(conn, channel_id, norm_seat)
            if not norm_tags:
                conn.execute(
                    "DELETE FROM chat_seat_tags WHERE channel_id = ? AND seat = ?",
                    (channel_id, norm_seat),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO chat_seat_tags(channel_id, seat, tags_json, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(channel_id, seat) DO UPDATE SET
                        tags_json = excluded.tags_json,
                        updated_at = excluded.updated_at
                    """,
                    (channel_id, norm_seat, json.dumps(norm_tags, ensure_ascii=False), now),
                )
        return {
            "ok": True,
            "channel_id": channel_id,
            "seat": norm_seat,
            "tags": norm_tags,
        }

    @staticmethod
    def _channel_host_seat(conn: sqlite3.Connection, channel_id: str) -> str:
        """读取频道已指定的主持人席位（空字符串表示未指定）。"""
        row = conn.execute(
            "SELECT host_seat FROM chat_channels WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        return (row["host_seat"] or "").strip().upper() if row else ""

    @staticmethod
    def _get_allow_host_spawn(conn: sqlite3.Connection, channel_id: str) -> bool:
        """读取频道是否允许主持人自动拉起临时 CLI 席位（默认开启）。"""
        row = conn.execute(
            "SELECT allow_host_spawn FROM chat_channels WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        if row is None:
            return True
        return bool(row["allow_host_spawn"])

    def set_allow_host_spawn(self, *, channel_id: str, enabled: bool) -> dict[str, Any]:
        """设置频道是否允许主持人自动拉起临时 CLI 席位。"""
        if not isinstance(enabled, bool):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "enabled 必须为布尔值。", http_status=400)
        with self.db.write() as conn:
            ch = conn.execute(
                "SELECT channel_id FROM chat_channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            conn.execute(
                "UPDATE chat_channels SET allow_host_spawn = ? WHERE channel_id = ?",
                (1 if enabled else 0, channel_id),
            )
        return {"ok": True, "channel_id": channel_id, "allow_host_spawn": enabled}

    def verify_host_binding(self, *, channel_id: str, binding: str) -> dict[str, Any]:
        """校验调用方 binding 是否属于当前频道的主持人席位。"""
        with self.db.read() as conn:
            member = self._auth_member(conn, channel_id, binding)
            host_seat = self._channel_host_seat(conn, channel_id)
            if not host_seat or member["seat"].strip().upper() != host_seat:
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    "仅当前频道主持人可执行此操作。",
                    retryable=False,
                    http_status=403,
                )
            return {
                "member_id": member["member_id"],
                "seat": member["seat"].strip().upper(),
                "display_name": member["display_name"],
            }

    def get_online_member_by_seat(self, *, channel_id: str, seat: str) -> dict[str, Any] | None:
        """查询指定频道某席位的当前在线成员信息。"""
        norm_seat = (seat or "").strip().upper()
        if not norm_seat:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT member_id, seat, display_name, adapter_type, binding_hash, spawned_by
                FROM chat_members
                WHERE channel_id = ? AND seat = ? AND left_at IS NULL
                ORDER BY joined_at DESC LIMIT 1
                """,
                (channel_id, norm_seat),
            ).fetchone()
        if row is None:
            return None
        return {
            "member_id": row["member_id"],
            "seat": row["seat"],
            "display_name": row["display_name"],
            "adapter_type": row["adapter_type"] or "cli",
            "spawned_by": (row["spawned_by"] or "").strip().upper(),
        }

    async def force_leave_member(
        self, *, channel_id: str, member_id: str, reason: str = "DISMISSED"
    ) -> bool:
        """在不写入移除黑名单的前提下强制结束指定在线成员记录。"""
        now = self.clock.now().isoformat()
        seat = ""
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT seat FROM chat_members WHERE channel_id = ? AND member_id = ? AND left_at IS NULL",
                (channel_id, member_id),
            ).fetchone()
            if row is None:
                return False
            seat = row["seat"]
            conn.execute(
                "UPDATE chat_members SET left_at = ?, leave_reason = ? WHERE member_id = ?",
                (now, reason, member_id),
            )
            self._clear_seat_pending(conn, channel_id, [seat], dissolve_only=False)
            self._pending_floor.pop((channel_id, seat), None)
        self._release_member_state(member_id)
        await self._after_commit(channel_id)
        return True

    async def append_system_notice(self, *, channel_id: str, content: str) -> int:
        """写入一条公开系统审计通知（不推送待处理提醒）。"""
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            self._ensure_channel_in_tx(conn, channel_id)
            seq = self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                content=content.strip(),
                created_at=now,
            )
        await self._after_commit(channel_id)
        return seq

    async def set_channel_host(self, *, channel_id: str, seat: str) -> dict[str, Any]:
        """设置或清空频道独立主持人标识，并在变更时通知全体在线席位。"""
        norm_seat = (seat or "").strip().upper()
        if norm_seat and (len(norm_seat) != 1 or norm_seat not in string.ascii_uppercase):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "主持人席位必须为 A-Z 单字母。", http_status=400)
        now = self.clock.now().isoformat()
        changed = False
        seq: int | None = None
        notified: list[str] = []
        with self.db.write() as conn:
            ch = conn.execute(
                "SELECT channel_id, host_seat FROM chat_channels WHERE channel_id = ?", (channel_id,)
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            prev_host = (ch["host_seat"] or "").strip().upper()
            if norm_seat:
                self._check_seat(conn, channel_id, norm_seat)
            if prev_host != norm_seat:
                changed = True
                conn.execute(
                    "UPDATE chat_channels SET host_seat = ? WHERE channel_id = ?",
                    (norm_seat, channel_id),
                )
                notified = list(self._online_members(conn, channel_id))
                if norm_seat and prev_host:
                    content = f"主持人已从 {prev_host} 席切换为 {norm_seat} 席。"
                elif norm_seat:
                    content = f"主持人已指定为 {norm_seat} 席。"
                else:
                    content = f"已取消当前主持人（原：{prev_host} 席）。"
                seq = self._append_msg(
                    conn,
                    channel_id=channel_id,
                    sender_type="SYSTEM",
                    msg_type="SYSTEM",
                    target_seats=notified,
                    content=content,
                    meta={
                        "pending": notified,
                        "host_change": True,
                        "host_seat": norm_seat,
                        "prev_host_seat": prev_host,
                    },
                    created_at=now,
                )
        if changed:
            await self._after_commit(channel_id)
        return {
            "ok": True,
            "channel_id": channel_id,
            "host_seat": norm_seat,
            "prev_host_seat": prev_host,
            "changed": changed,
            "seq": seq,
            "notified": notified,
        }

    async def set_ide_default_tags(self, *, ide_name: str, tags: list[str]) -> dict[str, Any]:
        """设置或清空指定 IDE 的全局默认标签。"""
        ide_key, clean_name = normalize_ide_name(ide_name)
        norm_tags = normalize_seat_tags(tags)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            if not norm_tags:
                conn.execute("DELETE FROM chat_ide_default_tags WHERE ide_key = ?", (ide_key,))
            else:
                conn.execute(
                    """
                    INSERT INTO chat_ide_default_tags(ide_key, ide_name, tags_json, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(ide_key) DO UPDATE SET
                        ide_name = excluded.ide_name,
                        tags_json = excluded.tags_json,
                        updated_at = excluded.updated_at
                    """,
                    (ide_key, clean_name, json.dumps(norm_tags, ensure_ascii=False), now),
                )
        return {"ok": True, "ide_name": clean_name, "tags": norm_tags}

    def _load_ide_defaults(self, conn: sqlite3.Connection) -> dict[str, list[str]]:
        rows = conn.execute("SELECT ide_name, tags_json FROM chat_ide_default_tags ORDER BY ide_key").fetchall()
        result: dict[str, list[str]] = {}
        for row in rows:
            try:
                parsed = json.loads(row["tags_json"] or "[]")
            except json.JSONDecodeError:
                parsed = []
            if isinstance(parsed, list):
                result[row["ide_name"]] = [t for t in parsed if isinstance(t, str)]
        return result

    @staticmethod
    def _allocate_seat_in_tx(conn: sqlite3.Connection, channel_id: str) -> str:
        """在写事务内按 A-Z 顺序分配首个未占用且未被移除的席位，避免并发撞席。"""
        occupied = {
            r["seat"].strip().upper()
            for r in conn.execute(
                """
                SELECT seat FROM chat_members WHERE channel_id = ? AND left_at IS NULL
                UNION
                SELECT seat FROM chat_removed_seats WHERE channel_id = ?
                """,
                (channel_id, channel_id),
            ).fetchall()
        }
        seats = SeatsMixin._seats(conn, channel_id)
        for seat in seats:
            if seat not in occupied:
                return seat
        raise MeetingError(
            ErrorCode.REQUEST_CONFLICT,
            f"当前频道的 {len(seats)} 个席位已满，请增加席位或等待成员离席。",
            http_status=409,
        )

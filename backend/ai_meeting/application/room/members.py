"""成员身份校验、在线状态及入席离席管理。"""

from __future__ import annotations

import asyncio
import hmac
import sqlite3
import string
import uuid
from datetime import datetime, timezone
from typing import Any

from ai_meeting.application.room.rules import (
    DEFAULT_CHANNEL_ID,
    match_ide_default_tags,
    merge_effective_tags,
)
from ai_meeting.application.security import generate_binding, hash_secret
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


def _parse_dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class MembersMixin:
    """成员身份校验、在线状态及入席离席管理。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    @staticmethod
    def _removed_response(channel_id: str, seat: str) -> dict[str, Any]:
        return {
            "ok": True,
            "action": "REMOVED",
            "channel_id": channel_id,
            "seat": seat,
            "reason": "REMOVED_BY_USER",
            "retryable": False,
            "do_not_reconnect": True,
            "hint": "你已被管理员移出聊天室。请立即停止循环调用 am wait，不要自动调用 am join 重连；等待用户重新邀请后再使用新指令加入。",
        }

    @staticmethod
    def _auth_member_row(row: sqlite3.Row | None) -> sqlite3.Row:
        if row is None:
            raise MeetingError(
                ErrorCode.BINDING_INVALID,
                "聊天室参会凭据无效。",
                retryable=False,
                recovery_action="请核对 channel_id 与 binding；不要盲目重试，如需入席请使用最新指令。",
                http_status=403,
            )
        if row["left_at"] is not None:
            reason = (row["leave_reason"] or "").upper()
            if reason == "REMOVED":
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    "你已被管理员移出该聊天室，当前凭据已失效。",
                    retryable=False,
                    recovery_action="请立即停止调用 am wait，不要自动调用 am join 重连；需等待管理员手动重新邀请。",
                    http_status=403,
                )
            if reason == "REPLACED":
                raise MeetingError(
                    ErrorCode.BINDING_INVALID,
                    "当前会话已被同席新会话替换。",
                    retryable=False,
                    recovery_action="请停止旧会话的 am wait，不要重复调用 am join。",
                    http_status=403,
                )
            raise MeetingError(
                ErrorCode.BINDING_INVALID,
                "当前会话已退出聊天室。",
                retryable=False,
                recovery_action="如需重新加入，请先确认用户意图后再调用 am join。",
                http_status=403,
            )
        return row

    def _auth_member_or_removed(
        self, conn: sqlite3.Connection, channel_id: str, binding: str
    ) -> tuple[sqlite3.Row | None, dict[str, Any] | None]:
        """校验成员凭据；若会话已被管理员移除，返回 REMOVED 终止响应而非抛错。"""
        b_hash = hash_secret(binding)
        row = conn.execute(
            "SELECT * FROM chat_members WHERE channel_id = ? AND binding_hash = ?",
            (channel_id, b_hash),
        ).fetchone()
        if row is not None and row["left_at"] is not None and (row["leave_reason"] or "").upper() == "REMOVED":
            return None, self._removed_response(channel_id, row["seat"])
        return self._auth_member_row(row), None

    def _auth_member(
        self, conn: sqlite3.Connection, channel_id: str, binding: str
    ) -> sqlite3.Row:
        b_hash = hash_secret(binding)
        row = conn.execute(
            "SELECT * FROM chat_members WHERE channel_id = ? AND binding_hash = ?",
            (channel_id, b_hash),
        ).fetchone()
        return self._auth_member_row(row)

    def _stale_threshold(self) -> int:
        return max(180, int(3.0 * self.max_wait_seconds))

    def _is_listening(self, member_id: str) -> bool:
        return self._active_waiters.get(member_id, 0) > 0

    def _compute_online_status(
        self, member: sqlite3.Row, has_active_task: bool, now: datetime
    ) -> tuple[str, int]:
        ls = _parse_dt(member["last_seen"])
        idle_s = max(0, int((now - ls).total_seconds())) if ls else 999999
        stale_threshold = self._stale_threshold()
        if self._is_listening(member["member_id"]):
            return ("WORKING" if has_active_task else "ONLINE"), idle_s
        if has_active_task and idle_s <= max(stale_threshold, 600):
            return "WORKING", idle_s
        if idle_s <= stale_threshold:
            return "ONLINE", idle_s
        return "STALE", idle_s

    @staticmethod
    def _busy_seats(conn: sqlite3.Connection, channel_id: str) -> set[str]:
        return {
            r["assignee_seat"]
            for r in conn.execute(
                """
                SELECT DISTINCT t.assignee_seat
                FROM chat_thread_tasks t
                JOIN chat_threads th ON th.thread_id = t.thread_id
                WHERE t.channel_id = ? AND th.status = 'ACTIVE' AND t.state IN ('PENDING', 'DELIVERED')
                  AND t.execution_state NOT IN ('PAUSED', 'FAILED')
                """,
                (channel_id,),
            ).fetchall()
        }

    def _online_members(self, conn: sqlite3.Connection, channel_id: str) -> dict[str, sqlite3.Row]:
        """派单与提醒仅选真实连接中或心跳仍在活跃窗口内的席位。"""
        now = self.clock.now()
        stale_threshold = self._stale_threshold()
        rows = conn.execute(
            "SELECT * FROM chat_members WHERE channel_id = ? AND left_at IS NULL ORDER BY seat",
            (channel_id,),
        )
        active: dict[str, sqlite3.Row] = {}
        for row in rows:
            ls = _parse_dt(row["last_seen"])
            idle_s = max(0, int((now - ls).total_seconds())) if ls else 999999
            if self._is_listening(row["member_id"]) or idle_s <= stale_threshold:
                active[row["seat"]] = row
        return active

    @staticmethod
    def _validate_targets(seats: list[str], online: list[str]) -> list[str]:
        targets = list(dict.fromkeys(seat.strip().upper() for seat in seats if seat.strip()))
        missing = [seat for seat in targets if seat not in online]
        if not targets or missing:
            reason = "席位不在线：" + "、".join(missing) if missing else "请指定有效的在线席位。"
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, reason, http_status=400)
        return targets

    async def join_channel(
        self,
        *,
        seat: str = "",
        channel_id: str = DEFAULT_CHANNEL_ID,
        display_name: str = "",
        role_hint: str = "",
        adapter_type: str = "cli",
        invite_code: str = "",
        spawned_by: str = "",
        reject_occupied: bool = False,
    ) -> dict[str, Any]:
        """连入常驻聊天室并获取专属 binding（未传 seat 时按 A-Z 自动分配空席；被移除席位须凭一次性 invite_code 才可再入）。"""
        requested_seat = (seat or "").strip().upper()
        cleaned_invite = (invite_code or "").strip()
        norm_spawned_by = (spawned_by or "").strip().upper()
        if norm_spawned_by and (len(norm_spawned_by) != 1 or norm_spawned_by not in string.ascii_uppercase):
            norm_spawned_by = ""
        now = self.clock.now().isoformat()
        binding = generate_binding()
        b_hash = hash_secret(binding)
        member_id = f"cm-{uuid.uuid4().hex[:10]}"

        with self.db.write() as conn:
            self._ensure_channel_in_tx(conn, channel_id)
            if cleaned_invite and not requested_seat:
                raise MeetingError(
                    ErrorCode.INVALID_PAYLOAD,
                    "使用 invite_code 重新入席时必须指定对应 seat。",
                    retryable=False,
                    http_status=400,
                )
            if requested_seat:
                self._check_seat(conn, channel_id, requested_seat)
                removed = conn.execute(
                    "SELECT status, invite_token_hash FROM chat_removed_seats WHERE channel_id = ? AND seat = ?",
                    (channel_id, requested_seat),
                ).fetchone()
                if removed is not None:
                    expected_hash = removed["invite_token_hash"]
                    seat_status = (removed["status"] or "REMOVED").upper()
                    if (
                        not expected_hash
                        or not cleaned_invite
                        or not hmac.compare_digest(hash_secret(cleaned_invite), expected_hash)
                    ):
                        msg = (
                            f"{requested_seat} 席受防挤占保护，替换当前会话需管理员重新生成邀请码。"
                            if seat_status == "PROTECTED"
                            else f"{requested_seat} 席已被管理员移出聊天室，禁止自动重连。"
                        )
                        raise MeetingError(
                            ErrorCode.FORBIDDEN,
                            msg,
                            retryable=False,
                            recovery_action="请立即停止重试 am join 与 am wait；请等待用户重新邀请。",
                            http_status=403,
                        )
                    # 消费一次性邀请码后保留 PROTECTED 保护，防止旧指令无令牌挤掉新会话。
                    conn.execute(
                        """
                        UPDATE chat_removed_seats
                        SET status = 'PROTECTED', invite_token_hash = NULL, invited_at = NULL
                        WHERE channel_id = ? AND seat = ?
                        """,
                        (channel_id, requested_seat),
                    )
                elif cleaned_invite:
                    raise MeetingError(
                        ErrorCode.INVALID_PAYLOAD,
                        f"{requested_seat} 席当前未被移除或受保护，无需使用邀请码。",
                        retryable=False,
                        http_status=400,
                    )
            norm_seat = requested_seat or self._allocate_seat_in_tx(conn, channel_id)
            name = display_name.strip() or f"{norm_seat}席"
            # 替换同席位旧会话并收集旧 member_id 以立即释放其内存租约。
            replaced_ids = [
                r["member_id"]
                for r in conn.execute(
                    "SELECT member_id FROM chat_members WHERE channel_id = ? AND seat = ? AND left_at IS NULL",
                    (channel_id, norm_seat),
                ).fetchall()
            ]
            if reject_occupied and requested_seat and replaced_ids:
                raise MeetingError(
                    ErrorCode.REQUEST_CONFLICT,
                    f"{norm_seat} 席已有在线成员，请指定其他空席或省略 --seat 自动分配。",
                    retryable=False,
                    http_status=409,
                )
            conn.execute(
                "UPDATE chat_members SET left_at = ?, leave_reason = 'REPLACED' WHERE channel_id = ? AND seat = ? AND left_at IS NULL",
                (now, channel_id, norm_seat),
            )
            # 新成员入驻空席时清空该席位全部历史 pending；原地 --replace 仅清旧 dissolve。
            self._clear_seat_pending(
                conn,
                channel_id,
                [norm_seat],
                dissolve_only=bool(replaced_ids),
            )
            if not replaced_ids:
                self._pending_floor.pop((channel_id, norm_seat), None)
            # 新会话从未确认的提醒开始重放。
            cur_seq = 0
            conn.execute(
                """
                INSERT INTO chat_members(
                    member_id, channel_id, seat, display_name, role_hint, adapter_type,
                    binding_hash, last_delivered_seq, empty_waits, last_seen, joined_at, spawned_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    member_id,
                    channel_id,
                    norm_seat,
                    name,
                    role_hint.strip(),
                    adapter_type or "cli",
                    b_hash,
                    cur_seq,
                    now,
                    now,
                    norm_spawned_by,
                ),
            )
            seq = self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                sender_seat=norm_seat,
                sender_name=name,
                content=f"{name}（{norm_seat} 席）已上线待命。",
                created_at=now,
            )
            seat_tags = self._load_seat_tags(conn, channel_id)
            ide_defaults = self._load_ide_defaults(conn)
            ide_tags_map = {name.lower(): tags for name, tags in ide_defaults.items()}
            host_seat = self._channel_host_seat(conn, channel_id)
            online = [
                {
                    "seat": r["seat"],
                    "display_name": r["display_name"],
                    "role_hint": r["role_hint"],
                    "is_host": r["seat"].strip().upper() == host_seat,
                    "tags": merge_effective_tags(
                        seat_tags.get(r["seat"], []),
                        match_ide_default_tags(r["display_name"], ide_tags_map),
                    )[0],
                }
                for r in conn.execute(
                    "SELECT seat, display_name, role_hint FROM chat_members WHERE channel_id = ? AND left_at IS NULL ORDER BY seat ASC",
                    (channel_id,),
                ).fetchall()
            ]
            self_tags = merge_effective_tags(
                seat_tags.get(norm_seat, []),
                match_ide_default_tags(name, ide_tags_map),
            )[0]
        for old_id in replaced_ids:
            self._release_member_state(old_id)
        try:
            await self._after_commit(channel_id)
        except (Exception, asyncio.CancelledError):
            if adapter_type == "managed_cli":
                await self.force_leave_member(channel_id=channel_id, member_id=member_id, reason="SPAWN_FAILED")
            raise
        return {
            "ok": True,
            "channel_id": channel_id,
            "member_id": member_id,
            "seat": norm_seat,
            "display_name": name,
            "is_host": norm_seat == host_seat,
            "host_seat": host_seat,
            "tags": self_tags,
            "binding": binding,
            "online_members": online,
            "next_step": "运行 am wait 待命。",
        }

    async def remove_member(
        self,
        *,
        member_id: str = "",
        channel_id: str = "",
        seat: str = "",
    ) -> dict[str, Any]:
        """移出指定成员并封锁该席位自动重连，直至管理员手动重新邀请或释放。"""
        norm_seat = (seat or "").strip().upper()
        if not member_id and not (channel_id and norm_seat):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "请提供 member_id 或 channel_id + seat。", http_status=400)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            if member_id:
                m = conn.execute("SELECT * FROM chat_members WHERE member_id = ?", (member_id,)).fetchone()
            else:
                m = conn.execute(
                    "SELECT * FROM chat_members WHERE channel_id = ? AND seat = ? AND left_at IS NULL",
                    (channel_id, norm_seat),
                ).fetchone()
            if m is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "成员不存在或已离席。", http_status=404)
            target_id = m["member_id"]
            if m["left_at"] is not None:
                if (m["leave_reason"] or "").upper() == "REMOVED":
                    return {
                        "ok": True,
                        "member_id": target_id,
                        "channel_id": m["channel_id"],
                        "seat": m["seat"],
                        "already_removed": True,
                    }
                raise MeetingError(
                    ErrorCode.REQUEST_CONFLICT,
                    "该成员会话已结束或已被替换，请刷新席位列表。",
                    http_status=409,
                )
            conn.execute(
                "UPDATE chat_members SET left_at = ?, leave_reason = 'REMOVED' WHERE member_id = ?",
                (now, target_id),
            )
            conn.execute(
                """
                INSERT INTO chat_removed_seats(
                    channel_id, seat, display_name, role_hint, removed_member_id,
                    status, invite_token_hash, removed_at, invited_at
                ) VALUES (?, ?, ?, ?, ?, 'REMOVED', NULL, ?, NULL)
                ON CONFLICT(channel_id, seat) DO UPDATE SET
                    display_name = excluded.display_name,
                    role_hint = excluded.role_hint,
                    removed_member_id = excluded.removed_member_id,
                    status = 'REMOVED',
                    invite_token_hash = NULL,
                    removed_at = excluded.removed_at,
                    invited_at = NULL
                """,
                (m["channel_id"], m["seat"], m["display_name"], m["role_hint"], target_id, now),
            )
            self._release_member_state(target_id)
            self._clear_seat_pending(conn, m["channel_id"], [m["seat"]], dissolve_only=False)
            self._append_msg(
                conn,
                channel_id=m["channel_id"],
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                content=f"已移出 {m['display_name']}（{m['seat']} 席），已禁止自动重连；如需恢复请在席位栏手动重新邀请或释放。",
                created_at=now,
            )
        await self._after_commit(m["channel_id"])
        return {
            "ok": True,
            "member_id": target_id,
            "channel_id": m["channel_id"],
            "seat": m["seat"],
            "removed": True,
        }

    async def reinvite_seat(self, *, channel_id: str, seat: str) -> dict[str, Any]:
        """为已移除或受保护席位生成一次性重新邀请凭证（重复调用会轮换旧凭证）。"""
        norm_seat = (seat or "").strip().upper()
        if not norm_seat:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "席位不能为空。", http_status=400)
        now = self.clock.now().isoformat()
        invite_code = generate_binding()
        invite_hash = hash_secret(invite_code)
        with self.db.write() as conn:
            ch = conn.execute(
                "SELECT channel_id, name FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if ch is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "聊天室不存在。", http_status=404)
            removed = conn.execute(
                "SELECT * FROM chat_removed_seats WHERE channel_id = ? AND seat = ?",
                (channel_id, norm_seat),
            ).fetchone()
            if removed is None:
                raise MeetingError(
                    ErrorCode.REQUEST_CONFLICT,
                    f"{norm_seat} 席当前未被移除或受保护，无需重新邀请。",
                    http_status=409,
                )
            conn.execute(
                "UPDATE chat_removed_seats SET invite_token_hash = ?, invited_at = ? WHERE channel_id = ? AND seat = ?",
                (invite_hash, now, channel_id, norm_seat),
            )
            self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                content=f"已为 {norm_seat} 席生成一次性重新邀请凭证，等待手动重新加入。",
                created_at=now,
            )
        await self._after_commit(channel_id)
        return {
            "ok": True,
            "channel_id": channel_id,
            "seat": norm_seat,
            "invite_code": invite_code,
            "join_prompt": (
                f"频道 {channel_id}-{ch['name']}讨论\n"
                f"请使用 ai-meeting-chat 技能加入 AI Meeting 频道 {channel_id}，指定 {norm_seat} 席，"
                f"携带 --invite {invite_code} 入席，随后在同一频道持续待命。"
            ),
        }

    async def release_removed_seat(self, *, channel_id: str, seat: str) -> dict[str, Any]:
        """彻底解除已移除席位的封锁，恢复为空席位。"""
        norm_seat = (seat or "").strip().upper()
        if not norm_seat:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "席位不能为空。", http_status=400)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            deleted = conn.execute(
                "DELETE FROM chat_removed_seats WHERE channel_id = ? AND seat = ?",
                (channel_id, norm_seat),
            ).rowcount
            if not deleted:
                return {"ok": True, "channel_id": channel_id, "seat": norm_seat, "released": False}
            self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                content=f"已释放 {norm_seat} 席锁定，恢复为空席。",
                created_at=now,
            )
        await self._after_commit(channel_id)
        return {"ok": True, "channel_id": channel_id, "seat": norm_seat, "released": True}

    async def leave_channel(self, *, channel_id: str = DEFAULT_CHANNEL_ID, binding: str) -> dict[str, Any]:
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            m = self._auth_member(conn, channel_id, binding)
            conn.execute(
                "UPDATE chat_members SET left_at = ?, leave_reason = 'LEFT' WHERE member_id = ?",
                (now, m["member_id"]),
            )
            # 受保护席位主动离开后仍需保留邀请入口，包括没有预设指令的 E 到 Z 席。
            conn.execute(
                """UPDATE chat_removed_seats
                   SET status = 'REMOVED', removed_member_id = ?, display_name = ?,
                       role_hint = ?, removed_at = ?, invite_token_hash = NULL, invited_at = NULL
                   WHERE channel_id = ? AND seat = ? AND status = 'PROTECTED'""",
                (m["member_id"], m["display_name"], m["role_hint"], now, channel_id, m["seat"]),
            )
            self._release_member_state(m["member_id"])
            self._clear_seat_pending(conn, channel_id, [m["seat"]], dissolve_only=False)
            seq = self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                sender_seat=m["seat"],
                sender_name=m["display_name"],
                content=f"{m['display_name']}（{m['seat']} 席）已下线离开聊天室。",
                created_at=now,
            )
        await self._after_commit(channel_id)
        return {
            "ok": True,
            "left": True,
            "seat": m["seat"],
            "next_step": "已离席，请停止调用 am wait，勿保持心跳。",
        }

    def touch_member(self, member_id: str) -> None:
        """刷新成员活跃时间，供托管 Worker 执行耗时任务期间保活。"""
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            conn.execute(
                "UPDATE chat_members SET last_seen = ? WHERE member_id = ? AND left_at IS NULL",
                (now, member_id),
            )

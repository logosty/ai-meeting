"""常驻多 AI 协作聊天室服务：持续心跳待命、人类总控意图路由与子任务线程状态机。"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import sqlite3
import string
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_meeting.application.notifier import RoomNotifier
from ai_meeting.application.security import generate_binding, hash_secret
from ai_meeting.clock import Clock, SystemClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.database import Database

DEFAULT_CHANNEL_ID = "lobby"
DEFAULT_CHANNEL_NAME = "主聊天室"
SEAT_TAG_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("职责", ("主要负责人", "执行主力", "辅助执行")),
    ("能力", ("能力顶尖", "能力强", "擅长常规任务")),
    ("额度", ("额度紧张", "额度充足", "额度近乎无限")),
)
PRESET_SEAT_TAGS: tuple[str, ...] = tuple(
    tag for _, group_tags in SEAT_TAG_GROUPS for tag in group_tags
)
MAX_SEAT_TAGS = 6
MAX_SEAT_TAG_LENGTH = 12
MAX_IDE_NAME_LENGTH = 40
FREE_DISCUSSION_MAX_BROADCASTS = 30
FREE_DISCUSSION_LIMIT_MAX = 200
_IDE_NAME_SEPARATORS: tuple[str, ...] = ("-", "_", " ", "（", "(", "/", ":")
_TAG_TO_GROUP: dict[str, str] = {
    tag: group_name for group_name, group_tags in SEAT_TAG_GROUPS for tag in group_tags
}

_REVIEW_RE = re.compile(r"(审核|审查|review|代码评审|检视代码|检查.*代码|看下.*代码|看看.*代码|排查.*代码)", re.IGNORECASE)
_DISCUSS_RE = re.compile(r"(主持人|当主持|来主持|牵头|商量|讨论|设计.*方案|制定.*方案|方案出来|头脑风暴|评估.*方案|出个方案|给个方案)", re.IGNORECASE)
_HOST_RE = re.compile(r"([A-Za-z])\s*(?:席位?|号席?)?\s*(?:你)?\s*(?:作为|来当|当|担任|做|是)\s*(?:主持人|主持|牵头)(?![人吗？?])", re.IGNORECASE)
_MENTION_RE = re.compile(r"(?:(?<![A-Za-z0-9_.+-])|(?<=@[A-Za-z]))@([A-Za-z][A-Za-z0-9_-]{0,15})(?![A-Za-z0-9_/-])|([A-Za-z])\s*席(?:位)?")
_PATH_RE = re.compile(r"(?:^|\s)((?:/|\./|\.\./)?[\w.\-/]+(?:\.(?:py|java|ts|tsx|js|jsx|vue|go|rs|sql|md|yml|yaml|json|xml|swift|sh)|/[\w.\-/]+))")


def _parse_dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _compute_chat_backoff(empty_waits: int, max_wait_seconds: int) -> int:
    """聊天室长轮询渐进退避梯队（偏向更长等待以大幅降低空等 Token 消耗）。"""
    ladder = (30, 45, 60, 60)
    idx = min(max(empty_waits, 0), len(ladder) - 1)
    return max(1, min(ladder[idx], max_wait_seconds))


def normalize_seat_tags(raw_tags: Any) -> list[str]:
    """校验并保序去重席位标签（最多 6 个，每个最多 12 字符，空数组表示清除）。"""
    if not isinstance(raw_tags, list):
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, "tags 必须为字符串数组。", http_status=400)
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        if not isinstance(item, str):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "标签必须为字符串。", http_status=400)
        tag = item.strip()
        if not tag:
            continue
        if len(tag) > MAX_SEAT_TAG_LENGTH:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"单个标签长度不能超过 {MAX_SEAT_TAG_LENGTH} 个字符。",
                http_status=400,
            )
        if tag in seen:
            continue
        seen.add(tag)
        tags.append(tag)
    if len(tags) > MAX_SEAT_TAGS:
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"每个席位最多设置 {MAX_SEAT_TAGS} 个标签。",
            http_status=400,
        )
    for group_name, group_tags in SEAT_TAG_GROUPS:
        matched = [tag for tag in tags if tag in group_tags]
        if len(matched) > 1:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"{group_name}标签不能同时设置：{'、'.join(matched)}。",
                http_status=400,
            )
    return tags


def normalize_ide_name(raw_name: Any) -> tuple[str, str]:
    """校验 IDE 名称并返回 (大小写不敏感 key, 规范展示名)。"""
    if not isinstance(raw_name, str):
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, "IDE 名称必须为字符串。", http_status=400)
    clean = raw_name.strip()
    if not clean:
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, "IDE 名称不能为空。", http_status=400)
    if len(clean) > MAX_IDE_NAME_LENGTH:
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"IDE 名称长度不能超过 {MAX_IDE_NAME_LENGTH} 个字符。",
            http_status=400,
        )
    return clean.lower(), clean


def match_ide_default_tags(display_name: str, ide_tags_by_key: dict[str, list[str]]) -> list[str]:
    """按精确匹配优先、分隔符前缀最长匹配次之，查找展示名对应的 IDE 默认标签。"""
    name_lower = (display_name or "").strip().lower()
    if not name_lower or not ide_tags_by_key:
        return []
    if name_lower in ide_tags_by_key:
        return list(ide_tags_by_key[name_lower])
    best_key = ""
    for ide_key in ide_tags_by_key:
        if (
            len(ide_key) > len(best_key)
            and name_lower.startswith(ide_key)
            and len(name_lower) > len(ide_key)
            and name_lower[len(ide_key)] in _IDE_NAME_SEPARATORS
        ):
            best_key = ide_key
    return list(ide_tags_by_key[best_key]) if best_key else []


def merge_effective_tags(
    preset_tags: list[str], ide_default_tags: list[str]
) -> tuple[list[str], list[str]]:
    """合并席位预设标签与 IDE 默认标签（冲突或超上限一律以预设为准），返回 (生效标签, 继承标签)。"""
    effective: list[str] = []
    inherited: list[str] = []
    seen: set[str] = set()
    used_groups: set[str] = set()

    for tag in preset_tags:
        if tag in seen:
            continue
        seen.add(tag)
        effective.append(tag)
        if tag in _TAG_TO_GROUP:
            used_groups.add(_TAG_TO_GROUP[tag])

    for tag in ide_default_tags:
        if len(effective) >= MAX_SEAT_TAGS:
            break
        if tag in seen:
            continue
        grp = _TAG_TO_GROUP.get(tag)
        if grp is not None and grp in used_groups:
            continue
        seen.add(tag)
        effective.append(tag)
        inherited.append(tag)
        if grp is not None:
            used_groups.add(grp)

    return effective, inherited


@dataclass(slots=True)
class _TaskLease:
    """进程内任务投递租约（重启自动清空，避免DB残留死锁）。"""

    member_id: str
    channel_id: str
    seat: str
    expires_at: float


@dataclass(slots=True)
class ParsedIntent:
    """从人类发言和显式模式参数中解析出的任务意图。"""

    kind: str  # QA | DISCUSS | REVIEW | BLIND
    host_seat: str | None
    participants: list[str]
    target_path: str


def _seat_mentions(text: str, *, at_only: bool = False) -> list[str]:
    """按出现顺序提取单字母席位，忽略代码注解等多字符名称。"""
    seats = []
    for match in _MENTION_RE.finditer(text):
        seat = match[1] or ("" if at_only else match[2])
        if len(seat) == 1:
            seats.append(seat.upper())
    return list(dict.fromkeys(seats))


def parse_user_intent(
    text: str,
    online_seats: list[str],
    *,
    explicit_mode: str = "auto",
    explicit_host: str | None = None,
    explicit_targets: list[str] | None = None,
    explicit_path: str = "",
    default_host: str | None = None,
) -> ParsedIntent:
    """结合自然语言规则与显式快捷参数，判断任务类型、主持人与参与席位。"""
    normalized_online = [s.upper() for s in online_seats]
    online_set = set(normalized_online)

    # 1. 解析 @提及 与席位指向
    mentioned = [seat for seat in _seat_mentions(text) if seat in online_set]

    # 2. 解析主持人
    host_seat: str | None = explicit_host.strip().upper() if explicit_host and explicit_host.strip() else None
    if not host_seat:
        hm = _HOST_RE.search(text)
        if hm:
            cand = hm.group(1).upper()
            if cand in online_set or not online_set:
                host_seat = cand
    if not host_seat and default_host:
        cand = default_host.strip().upper()
        if cand in online_set:
            host_seat = cand

    # 3. 解析模式
    mode = (explicit_mode or "auto").strip().lower()
    if mode in ("qa", "discuss", "review", "blind"):
        kind = mode.upper()
    elif _REVIEW_RE.search(text):
        kind = "REVIEW"
    elif _DISCUSS_RE.search(text):
        kind = "DISCUSS"
    else:
        kind = "QA"

    # 4. 解析目标代码路径
    target_path = (explicit_path or "").strip()
    if not target_path and kind == "REVIEW":
        pm = _PATH_RE.search(text)
        if pm:
            target_path = pm.group(1).strip()

    # 5. 解析参与席位
    if explicit_targets:
        participants = [t.strip().upper() for t in explicit_targets if t and t.strip()]
    elif directed := _seat_mentions(text, at_only=True):
        participants = directed
    elif kind == "QA" and mentioned:
        participants = mentioned
    elif kind in ("DISCUSS", "REVIEW", "BLIND") and len(mentioned) >= 2:
        participants = mentioned
    else:
        participants = list(normalized_online)

    # 讨论或审查模式下未显式指定主持人时，默认取第一个参与席位
    if kind in ("DISCUSS", "REVIEW") and not host_seat and participants:
        host_seat = participants[0]
    if host_seat and participants and host_seat not in participants:
        participants.insert(0, host_seat)

    return ParsedIntent(
        kind=kind,
        host_seat=host_seat,
        participants=participants,
        target_path=target_path,
    )


class ChatRoomService:
    """管理常驻聊天室、AI 在线心跳、人类派活与子任务线程的协调服务。"""

    def __init__(
        self,
        *,
        db: Database,
        config: AppConfig | None = None,
        clock: Clock | None = None,
        notifier: RoomNotifier | None = None,
    ) -> None:
        self.db = db
        self.config = config or AppConfig()
        self.clock = clock or SystemClock()
        self.notifier = notifier or RoomNotifier()
        self.max_wait_seconds = int(os.environ.get("AI_MEETING_CHAT_MAX_WAIT_SECONDS", "60"))
        self.max_empty_waits = int(os.environ.get("AI_MEETING_CHAT_MAX_EMPTY_WAITS", "60"))
        self.task_lease_seconds = max(1, int(os.environ.get("AI_MEETING_CHAT_TASK_LEASE_SECONDS", "300")))
        self.message_retry_seconds = max(1, int(os.environ.get("AI_MEETING_CHAT_MESSAGE_RETRY_SECONDS", "60")))
        self.free_discussion_max_broadcasts = max(
            1,
            min(
                FREE_DISCUSSION_LIMIT_MAX,
                int(
                    os.environ.get(
                        "AI_MEETING_FREE_DISCUSSION_MAX_BROADCASTS",
                        str(FREE_DISCUSSION_MAX_BROADCASTS),
                    )
                ),
            ),
        )
        self._task_leases: dict[str, _TaskLease] = {}
        self._msg_deliveries: dict[tuple[str, str, int], float] = {}
        # 追踪真实挂在 wait_next 上的连接数，用于准确区分在线待命与残留僵尸席位。
        self._active_waiters: dict[str, int] = {}
        # 记录每个 (channel_id, seat) 已确认无 pending 的最大 seq，避免扫描历史已确认消息。
        self._pending_floor: dict[tuple[str, str], int] = {}
        self.ensure_default_channel()

    def _now_ts(self) -> float:
        return self.clock.now().timestamp()

    def _release_task_leases(self, task_ids: list[str]) -> None:
        for tid in task_ids:
            self._task_leases.pop(tid, None)

    def _release_member_state(self, member_id: str) -> None:
        stale_tasks = [tid for tid, lease in self._task_leases.items() if lease.member_id == member_id]
        self._release_task_leases(stale_tasks)
        stale_msgs = [key for key in self._msg_deliveries if key[1] == member_id]
        for key in stale_msgs:
            self._msg_deliveries.pop(key, None)

    def _notify_key(self, channel_id: str) -> str:
        return f"chat:{channel_id}"

    async def _after_commit(self, channel_id: str) -> None:
        await self.notifier.notify(self._notify_key(channel_id))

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

    def list_channels(self, *, desktop: bool = False) -> list[dict[str, Any]]:
        self.ensure_default_channel()
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT channel_id, name, description, created_at, free_discussion, free_discussion_limit, next_seq FROM chat_channels ORDER BY created_at ASC"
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
                conn.execute(
                    """UPDATE chat_messages
                       SET meta_json = json_set(meta_json, '$.pending', json('[]'))
                       WHERE channel_id = ? AND seq <= ? AND visibility = 'PUBLIC'
                         AND msg_type = 'CHAT' AND thread_id IS NULL
                         AND COALESCE(json_extract(meta_json, '$.dissolve'), 0) != 1
                         AND json_array_length(meta_json, '$.pending') > 0""",
                    (channel_id, cursor),
                )
        if cursor > 0:
            for key in [k for k in self._msg_deliveries if k[0] == channel_id and k[2] <= cursor]:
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
            cur = conn.execute(
                """DELETE FROM chat_messages
                   WHERE channel_id = ? AND seq <= ?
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
        for key in [k for k in self._msg_deliveries if k[0] == channel_id and k[2] <= cursor]:
            del self._msg_deliveries[key]
        return {"ok": True, "deleted": deleted, "cleared_before_seq": 0}

    async def delete_channel(self, *, channel_id: str, created_at: str, latest_seq: int) -> dict[str, Any]:
        """删除指定的空闲频道及其关联记录。"""
        if channel_id == DEFAULT_CHANNEL_ID:
            raise MeetingError(ErrorCode.FORBIDDEN, "主聊天室不能删除。", http_status=409)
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
        seats = ChatRoomService._seats(conn, channel_id)
        for seat in seats:
            if seat not in occupied:
                return seat
        raise MeetingError(
            ErrorCode.REQUEST_CONFLICT,
            f"当前频道的 {len(seats)} 个席位已满，请增加席位或等待成员离席。",
            http_status=409,
        )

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

    async def contact_seat(
        self, *, binding: str, to_seat: str, content: str,
        channel_id: str = DEFAULT_CHANNEL_ID, delegate: bool = False,
    ) -> dict[str, Any]:
        """向同频道席位发送公开提醒，或委派一项单轮任务。"""
        body = content.strip()
        if not body:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "消息内容不能为空。", http_status=400)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            sender = self._auth_member(conn, channel_id, binding)
            seat = sender["seat"]
            targets = self._validate_targets([to_seat], list(self._online_members(conn, channel_id)))
            target = targets[0]
            if target == seat:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, "请指定其他席位。", http_status=400)
            thread_id = None
            if delegate:
                # 沿未完成的委派关系检查目标是否已在等待发送人。
                cycle = conn.execute(
                    """WITH RECURSIVE downstream(seat) AS (
                         SELECT ?
                         UNION
                         SELECT t.assignee_seat FROM downstream d
                         JOIN chat_threads h ON h.host_seat = d.seat
                         JOIN chat_thread_tasks t ON t.thread_id = h.thread_id AND t.round_num = h.round_num
                         WHERE h.channel_id = ? AND h.kind = 'DELEGATE' AND h.status = 'ACTIVE'
                           AND t.state IN ('PENDING', 'DELIVERED')
                       ) SELECT 1 FROM downstream WHERE seat = ? LIMIT 1""",
                    (target, channel_id, seat),
                ).fetchone()
                if cycle:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "委派会形成循环，请直接联系对方。", http_status=409)
                thread_id = f"th-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    """INSERT INTO chat_threads(
                        thread_id, channel_id, kind, topic, target_path, host_seat,
                        participants_json, phase, status, round_num, created_by, created_at
                    ) VALUES (?, ?, 'DELEGATE', ?, '', ?, ?, 'QA', 'ACTIVE', 1, ?, ?)""",
                    (thread_id, channel_id, body, seat, json.dumps(targets), seat, now),
                )
                self._create_task_in_tx(
                    conn, channel_id=channel_id, thread_id=thread_id, assignee_seat=target,
                    phase="QA", round_num=1, now=now,
                    prompt=(
                        f"{seat} 委派（授权范围内）处理 topic，提交后自动通知；"
                        "交付前先处理中途提醒；无默认截止或自动取消，受阻请直说。"
                    ),
                )
            seq = self._append_msg(
                conn, channel_id=channel_id, thread_id=thread_id, sender_type="AI",
                sender_seat=seat, sender_name=sender["display_name"], target_seats=targets,
                msg_type="DELEGATE" if delegate else "CHAT", content=body,
                meta={} if delegate else {"pending": targets}, created_at=now,
            )
        await self._after_commit(channel_id)
        return {
            "ok": True, "seq": seq, "thread_id": thread_id, "to_seat": target,
            "hint": "等待时可用 --skip 跳过父任务。"
                    if delegate else "已公开发送，仅目标收到提醒。",
        }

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

    async def wait_next(
        self,
        *,
        channel_id: str = DEFAULT_CHANNEL_ID,
        binding: str,
        wait_seconds: int | None = None,
        ack_seq: int | None = None,
        skip_task_id: str | None = None,
    ) -> dict[str, Any]:
        """常驻心跳长轮询：有任务立刻返回，无任务时返回超短 WAIT 响应以极致节省 Token。"""
        notify_key = self._notify_key(channel_id)
        started_at = time.monotonic()
        deadline: float | None = None
        pending_ack_seq = ack_seq
        tracked_member_id: str | None = None
        try:
            while True:
                # 查库前先取得通知事件，防止查库与等待之间的唤醒竞态
                token = self.notifier.current_token(notify_key)
                next_retry_at: float | None = None
                now_ts = self._now_ts()
                with self.db.write() as conn:
                    m, removed_resp = self._auth_member_or_removed(conn, channel_id, binding)
                    if removed_resp is not None:
                        return removed_resp
                    assert m is not None
                    if tracked_member_id is None:
                        tracked_member_id = m["member_id"]
                        self._active_waiters[tracked_member_id] = self._active_waiters.get(tracked_member_id, 0) + 1
                    now = self.clock.now().isoformat()
                    conn.execute(
                        "UPDATE chat_members SET last_seen = ? WHERE member_id = ?",
                        (now, m["member_id"]),
                    )
                    if deadline is None:
                        wait_s = (
                            _compute_chat_backoff(int(m["empty_waits"] or 0), self.max_wait_seconds)
                            if wait_seconds is None
                            else max(1, min(int(wait_seconds), self.max_wait_seconds))
                        )
                        deadline = started_at + wait_s

                    message, msg_retry_at = self._next_message(conn, channel_id, m, pending_ack_seq, now_ts)
                    if message:
                        conn.execute(
                            "UPDATE chat_members SET empty_waits = 0 WHERE member_id = ?",
                            (m["member_id"],),
                        )
                        return message
                    if msg_retry_at is not None:
                        next_retry_at = msg_retry_at

                    # 查找分配给本席位、未被有效租约占用的待处理任务
                    candidates = conn.execute(
                        """
                        SELECT t.*, th.kind AS thread_kind, th.topic AS thread_topic,
                               th.target_path AS thread_target_path, th.host_seat AS thread_host_seat,
                               th.participants_json AS thread_participants_json, th.phase AS thread_phase
                        FROM chat_thread_tasks t
                        JOIN chat_threads th ON th.thread_id = t.thread_id
                        WHERE t.channel_id = ? AND t.assignee_seat = ? AND th.status = 'ACTIVE'
                          AND t.state IN ('PENDING', 'DELIVERED')
                          AND t.phase = th.phase AND t.round_num = th.round_num
                          AND NOT (t.state = 'DELIVERED' AND t.task_id = COALESCE(?, ''))
                        ORDER BY t.created_at ASC
                        """,
                        (channel_id, m["seat"], skip_task_id),
                    ).fetchall()

                    task = None
                    for cand in candidates:
                        lease = self._task_leases.get(cand["task_id"])
                        if lease is None or now_ts >= lease.expires_at:
                            task = cand
                            self._task_leases[cand["task_id"]] = _TaskLease(
                                member_id=m["member_id"],
                                channel_id=channel_id,
                                seat=m["seat"],
                                expires_at=now_ts + self.task_lease_seconds,
                            )
                            break
                        if next_retry_at is None or lease.expires_at < next_retry_at:
                            next_retry_at = lease.expires_at

                    if task is not None:
                        redelivered = task["state"] == "DELIVERED"
                        conn.execute(
                            "UPDATE chat_thread_tasks SET state = 'DELIVERED' WHERE task_id = ?",
                            (task["task_id"],),
                        )
                        conn.execute(
                            "UPDATE chat_members SET empty_waits = 0 WHERE member_id = ?",
                            (m["member_id"],),
                        )
                        # 仅去掉原始派单与 topic 的重复，保留与原题同文的追问。
                        topic_text = task["thread_topic"]
                        ctx_rows = conn.execute(
                            """
                            SELECT seq, sender_type, sender_seat, sender_name, msg_type, content
                            FROM chat_messages
                            WHERE thread_id = ? AND visibility = 'PUBLIC' AND msg_type != 'TASK_DISPATCH'
                              AND NOT (content = ? AND (msg_type = 'DELEGATE' OR
                                  (sender_type = 'USER' AND json_type(meta_json, '$.intent_kind') IS NOT NULL)))
                            ORDER BY seq DESC LIMIT 15
                            """,
                            (task["thread_id"], topic_text),
                        ).fetchall()
                        # 长线程追问可能被后续意见挤出窗口，仍需让接收人看到本轮指令。
                        if task["round_num"] > 1 and not any(row["sender_type"] == "USER" for row in ctx_rows):
                            followup = conn.execute(
                                """SELECT seq, sender_type, sender_seat, sender_name, msg_type, content
                                   FROM chat_messages WHERE thread_id = ? AND visibility = 'PUBLIC'
                                   AND sender_type = 'USER' AND msg_type = 'CHAT'
                                   ORDER BY seq DESC LIMIT 1""",
                                (task["thread_id"],),
                            ).fetchone()
                            if followup:
                                ctx_rows.append(followup)
                        ctx_msgs: list[dict[str, Any]] = []
                        for r in reversed(ctx_rows):
                            ctx_msgs.append(
                                {
                                    "seq": r["seq"],
                                    "from": r["sender_name"] or r["sender_seat"] or r["sender_type"],
                                    "seat": r["sender_seat"],
                                    "type": r["msg_type"],
                                    "text": (
                                        "(本人已提交)"
                                        if r["sender_seat"] == m["seat"]
                                        and r["msg_type"] in ("OPINION", "REVIEW_FINDING")
                                        else r["content"]
                                    ),
                                }
                            )
                        suggested_type = (
                            "CONCLUSION"
                            if task["phase"] == "SYNTHESIZING"
                            else ("REVIEW_FINDING" if task["thread_kind"] == "REVIEW" and task["phase"] == "INDEPENDENT" else "OPINION")
                        )
                        return {
                            "ok": True,
                            "action": "TASK",
                            "channel_id": channel_id,
                            "thread_id": task["thread_id"],
                            "task_id": task["task_id"],
                            "redelivered": redelivered,
                            "kind": task["thread_kind"],
                            "phase": task["phase"],
                            "topic": topic_text,
                            "target_path": task["thread_target_path"],
                            "host_seat": task["thread_host_seat"],
                            "channel_host_seat": self._channel_host_seat(conn, channel_id),
                            "prompt": task["prompt"],
                            "context": ctx_msgs,
                            "reply_type": suggested_type,
                        }

                pending_ack_seq = None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_timeout = min(remaining, 25.0)
                if next_retry_at is not None:
                    retry_in = max(0.05, next_retry_at - self._now_ts())
                    wait_timeout = min(wait_timeout, retry_in)
                changed = await self.notifier.wait_for_change(notify_key, token, timeout=wait_timeout)
                if not changed:
                    if (
                        (next_retry_at is not None and self._now_ts() >= next_retry_at)
                        or wait_timeout >= 25.0
                    ) and time.monotonic() < deadline:
                        continue
                    break

            # 超时无任务：超精简心跳响应，最大限度省 Token
            with self.db.write() as conn:
                m, removed_resp = self._auth_member_or_removed(conn, channel_id, binding)
                if removed_resp is not None:
                    return removed_resp
                assert m is not None
                new_empty = int(m["empty_waits"] or 0) + 1
                conn.execute(
                    "UPDATE chat_members SET empty_waits = ? WHERE member_id = ?",
                    (0 if new_empty >= self.max_empty_waits else new_empty, m["member_id"]),
                )
                if new_empty >= self.max_empty_waits:
                    return {
                        "ok": True,
                        "action": "HOLD",
                        "n": new_empty,
                        "hint": "长期无任务，暂停并告知休眠。",
                    }
                next_w = _compute_chat_backoff(new_empty, self.max_wait_seconds)
                return {
                    "ok": True,
                    "action": "WAIT",
                    "w": next_w,
                    "n": new_empty,
                    "hint": f"续调 am wait(wait_seconds={next_w})，勿问用户。",
                }
        finally:
            if tracked_member_id is not None:
                count = self._active_waiters.get(tracked_member_id, 0) - 1
                if count > 0:
                    self._active_waiters[tracked_member_id] = count
                else:
                    self._active_waiters.pop(tracked_member_id, None)

    async def submit_reply(
        self,
        *,
        channel_id: str = DEFAULT_CHANNEL_ID,
        binding: str,
        content: str,
        thread_id: str | None = None,
        task_id: str | None = None,
        msg_type: str = "OPINION",
        conclusion: bool = False,
        ack_seq: int | None = None,
        suppress_broadcast: bool = False,
    ) -> dict[str, Any]:
        """在常驻聊天室或指定子任务线程提交回复，自动推进线程阶段并在结束后让全员回到待命。"""
        text = (content or "").strip()
        if task_id is not None and (not thread_id or not task_id.strip()):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "任务和线程标识不能为空。", http_status=400)
        if not text:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "回复内容不能为空。", http_status=400)
        norm_type = (msg_type or "OPINION").strip().upper()
        if conclusion:
            norm_type = "CONCLUSION"
        now = self.clock.now().isoformat()
        latest_seq: int | None = None
        next_phase = "IDLE"
        thread_done = False

        with self.db.write() as conn:
            m = self._auth_member(conn, channel_id, binding)
            self._ack_message(conn, channel_id, m, ack_seq)
            seat = m["seat"]
            name = m["display_name"]
            conn.execute(
                "UPDATE chat_members SET last_seen = ?, empty_waits = 0 WHERE member_id = ?",
                (now, m["member_id"]),
            )

            chat_extra: dict[str, Any] = {}
            reply_seq: int | None = None
            if not thread_id:
                chat_meta: dict[str, Any] = {}
                need_limit_notice = False
                fd_enabled, fd_limit = self._get_free_discussion_config(conn, channel_id)
                if norm_type == "PROGRESS":
                    # 进度只展示给用户，不消耗讨论额度，也不计入最终回复。
                    chat_extra = {"free_discussion": fd_enabled, "broadcasted": False}
                elif fd_enabled and suppress_broadcast:
                    chat_meta = {"free_discussion_wrapup": True}
                    chat_extra = {
                        "free_discussion": True,
                        "broadcasted": False,
                        "wrapup": True,
                    }
                elif fd_enabled:
                    other_seats = [s for s in self._online_members(conn, channel_id) if s != seat]
                    last_user_seq, fd_used = self._free_discussion_round_stats(conn, channel_id)
                    if other_seats:
                        if fd_used < fd_limit:
                            chat_meta = {
                                "pending": other_seats,
                                "free_discussion_broadcast": True,
                            }
                            chat_extra = {
                                "free_discussion": True,
                                "broadcasted": True,
                                "broadcast_used": fd_used + 1,
                                "broadcast_limit": fd_limit,
                            }
                        else:
                            chat_meta = {"free_discussion_limit_reached": True}
                            chat_extra = {
                                "free_discussion": True,
                                "broadcasted": False,
                                "broadcast_used": fd_used,
                                "broadcast_limit": fd_limit,
                                "reason": "FREE_DISCUSSION_LIMIT_REACHED",
                                "hint": (
                                    f"本轮自由讨论 AI 广播已达上限（{fd_used}/{fd_limit}），"
                                    "本条仅落历史记录未推给其他 AI，需等用户发新群聊重置额度。"
                                ),
                            }
                            noticed = conn.execute(
                                """SELECT 1 FROM chat_messages
                                   WHERE channel_id = ? AND seq > ?
                                     AND sender_type = 'SYSTEM' AND msg_type = 'SYSTEM'
                                     AND json_extract(meta_json, '$.free_discussion_limit_notice') = 1
                                   LIMIT 1""",
                                (channel_id, last_user_seq),
                            ).fetchone()
                            need_limit_notice = noticed is None
                    else:
                        chat_extra = {
                            "free_discussion": True,
                            "broadcasted": False,
                            "broadcast_used": fd_used,
                            "broadcast_limit": fd_limit,
                        }
                else:
                    chat_extra = {
                        "free_discussion": False,
                        "broadcasted": False,
                    }
                reply_seq = self._append_msg(
                    conn,
                    channel_id=channel_id,
                    thread_id=None,
                    sender_type="AI",
                    sender_seat=seat,
                    sender_name=name,
                    msg_type="PROGRESS" if norm_type == "PROGRESS" else "CHAT",
                    content=text,
                    meta=chat_meta,
                    created_at=now,
                )
                latest_seq = reply_seq
                if need_limit_notice:
                    latest_seq = self._append_msg(
                        conn,
                        channel_id=channel_id,
                        thread_id=None,
                        sender_type="SYSTEM",
                        msg_type="SYSTEM",
                        content=(
                            f"本轮自由讨论 AI 广播已达上限（{fd_limit} 条），"
                            "后续 AI 发言仅显示在历史记录不再互投；用户发送新群聊后自动重置额度。"
                        ),
                        meta={"free_discussion_limit_notice": True},
                        created_at=now,
                    )
            else:
                th = conn.execute(
                    "SELECT * FROM chat_threads WHERE thread_id = ? AND channel_id = ?",
                    (thread_id, channel_id),
                ).fetchone()
                if th is None:
                    raise MeetingError(ErrorCode.ROOM_NOT_FOUND, f"子任务线程 {thread_id} 不存在。", http_status=404)
                cur_phase = th["phase"]
                participants = json.loads(th["participants_json"])
                # 按原任务查回执，避免网络重试误领下一阶段。
                if task_id:
                    prior = conn.execute(
                        """SELECT content, meta_json FROM chat_messages
                           WHERE thread_id = ? AND sender_seat = ? AND sender_type = 'AI'
                           AND json_extract(meta_json, '$.task_id') = ?""",
                        (thread_id, seat, task_id),
                    ).fetchone()
                    if prior:
                        saved = json.loads(prior["meta_json"])
                        if prior["content"] != text or saved["submitted_type"] != norm_type:
                            raise MeetingError(ErrorCode.REQUEST_CONFLICT, "该任务已提交不同内容。", http_status=409)
                        return saved["receipt"]
                elif conn.execute(
                    """SELECT 1 FROM chat_messages WHERE thread_id = ? AND sender_seat = ?
                       AND sender_type = 'AI' AND content = ? LIMIT 1""",
                    (thread_id, seat, text),
                ).fetchone():
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "疑似重复提交，请携带本次 task_id 确认。", http_status=409)
                if th["status"] != "ACTIVE" or seat not in participants:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "线程已结束或当前席位未参与。", http_status=409)
                expected = "OPINION"
                if cur_phase == "SYNTHESIZING":
                    if seat != th["host_seat"]:
                        raise MeetingError(ErrorCode.REQUEST_CONFLICT, "仅主持人可总结。", http_status=409)
                    expected = "CONCLUSION"
                elif cur_phase == "INDEPENDENT" and th["kind"] == "REVIEW":
                    expected = "REVIEW_FINDING"
                if norm_type != expected:
                    raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"当前任务应提交 {expected}。", http_status=400)

                # 仅可提交已领取的任务，不能直接结算下一阶段待领任务。
                task = conn.execute(
                    """SELECT task_id FROM chat_thread_tasks
                       WHERE thread_id = ? AND assignee_seat = ? AND phase = ? AND round_num = ?
                         AND state = 'DELIVERED' AND (? IS NULL OR task_id = ?)""",
                    (thread_id, seat, cur_phase, th["round_num"], task_id, task_id),
                ).fetchone()
                if not task:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "任务已失效或未领取，请重新 am wait。", http_status=409)
                task_id = task["task_id"]
                # DELEGATE 交付前强制先看完并确认本轮派发后的中途提醒，避免忽略最新要求。
                if th["kind"] == "DELEGATE":
                    anchor_row = conn.execute(
                        """SELECT COALESCE(MAX(seq), 0) AS anchor_seq
                           FROM chat_messages
                           WHERE channel_id = ? AND thread_id = ?
                             AND (msg_type = 'DELEGATE' OR (sender_type = 'USER' AND msg_type = 'CHAT'))""",
                        (channel_id, thread_id),
                    ).fetchone()
                    anchor_seq = int(anchor_row["anchor_seq"]) if anchor_row else 0
                    pending_rows = conn.execute(
                        """SELECT seq, sender_seat, sender_type, content
                           FROM chat_messages
                           WHERE channel_id = ? AND seq > ? AND visibility = 'PUBLIC'
                             AND EXISTS (SELECT 1 FROM json_each(meta_json, '$.pending') WHERE value = ?)
                           ORDER BY seq ASC""",
                        (channel_id, anchor_seq, seat),
                    ).fetchall()
                    if pending_rows:
                        pending_seqs = [int(r["seq"]) for r in pending_rows]
                        for p_seq in pending_seqs:
                            self._msg_deliveries.pop((channel_id, m["member_id"], p_seq), None)
                        previews = [
                            f"#{r['seq']}({r['sender_seat'] or r['sender_type']}): {(r['content'] or '').strip()[:80]}"
                            for r in pending_rows[:5]
                        ]
                        seq_list = ", ".join(str(s) for s in pending_seqs)
                        more_txt = f"（仅展示前 5 条，共 {len(pending_rows)} 条）" if len(pending_rows) > 5 else ""
                        raise MeetingError(
                            ErrorCode.REQUEST_CONFLICT,
                            f"交付前尚有 {len(pending_rows)} 条中途提醒未处理（seq: {seq_list}）{more_txt}："
                            + "；".join(previews),
                            retryable=True,
                            recovery_action=(
                                f"请先调用 am wait（可传 --skip '{task_id}'）"
                                "逐条读取上述中途提醒，按最新要求调整后再重新调用 am reply 交付。"
                            ),
                            http_status=409,
                        )
                # 独立阶段多人参与或盲交模式先 PRIVATE 防剧透，交齐/揭晓后统一公开
                vis = (
                    "PRIVATE"
                    if (cur_phase == "INDEPENDENT" and (th["kind"] == "BLIND" or len(participants) >= 2))
                    else "PUBLIC"
                )
                is_result = th["kind"] == "DELEGATE" and cur_phase == "QA"
                latest_seq = self._append_msg(
                    conn,
                    channel_id=channel_id,
                    thread_id=thread_id,
                    sender_type="AI",
                    sender_seat=seat,
                    sender_name=name,
                    msg_type="RESULT" if is_result else norm_type,
                    target_seats=[th["host_seat"]] if is_result else None,
                    visibility=vis,
                    content=text,
                    created_at=now,
                )
                reply_seq = latest_seq
                conn.execute(
                    "UPDATE chat_thread_tasks SET state = 'DONE', completed_at = ? WHERE task_id = ?",
                    (now, task_id),
                )
                self._task_leases.pop(task_id, None)
                remaining = conn.execute(
                    """
                    SELECT COUNT(*) FROM chat_thread_tasks
                    WHERE thread_id = ? AND phase = ? AND round_num = ? AND state IN ('PENDING', 'DELIVERED')
                    """,
                    (thread_id, cur_phase, th["round_num"]),
                ).fetchone()[0]

                if remaining == 0:
                    if cur_phase == "QA":
                        conn.execute(
                            "UPDATE chat_threads SET phase = 'DONE', status = 'DONE', summary_md = ?, closed_at = ? WHERE thread_id = ?",
                            (text, now, thread_id),
                        )
                        dissolving = self._has_pending_dissolve(conn, channel_id)
                        qa_done_msg = (
                            f"{seat} 席已向 {th['host_seat']} 席交付结果。"
                            if th["kind"] == "DELEGATE"
                            else (
                                "本轮问答已完成；已收到下线指令的席位请执行 am leave 离席。"
                                if dissolving
                                else "本轮问答已完成，各席位继续保持心跳待命。"
                            )
                        )
                        latest_seq = self._append_msg(
                            conn,
                            channel_id=channel_id,
                            thread_id=thread_id,
                            sender_type="SYSTEM",
                            msg_type="SYSTEM",
                            content=qa_done_msg,
                            created_at=now,
                        )
                        next_phase = "DONE"
                        thread_done = True
                    elif cur_phase == "INDEPENDENT":
                        # 统一揭晓所有独立意见
                        conn.execute(
                            "UPDATE chat_messages SET visibility = 'PUBLIC' WHERE thread_id = ? AND visibility = 'PRIVATE'",
                            (thread_id,),
                        )
                        if th["kind"] == "BLIND":
                            summary_md, _ = self._build_blind_summary_in_tx(conn, thread_id)
                            conn.execute(
                                "UPDATE chat_threads SET phase = 'DONE', status = 'DONE', summary_md = ?, closed_at = ? WHERE thread_id = ?",
                                (summary_md, now, thread_id),
                            )
                            online_set = self._online_members(conn, channel_id)
                            online_participants = [s for s in participants if s in online_set]
                            latest_seq = self._append_msg(
                                conn,
                                channel_id=channel_id,
                                thread_id=thread_id,
                                sender_type="SYSTEM",
                                msg_type="SYSTEM",
                                content=f"全员盲交已收齐，现统一揭晓！\n\n{summary_md}",
                                meta={"pending": online_participants} if online_participants else {},
                                created_at=now,
                            )
                            next_phase = "DONE"
                            thread_done = True
                        else:
                            # 只读取发起人选定的流程，避免后续消息改变阶段安排。
                            skip_discussion = conn.execute(
                                """SELECT 1 FROM chat_messages WHERE thread_id = ? AND sender_type = 'USER'
                                   AND json_extract(meta_json, '$.cross_review') = 0 LIMIT 1""",
                                (thread_id,),
                            ).fetchone()
                            if len(participants) < 2:
                                conn.execute(
                                    "UPDATE chat_messages SET msg_type = 'CONCLUSION' WHERE channel_id = ? AND seq = ?",
                                    (channel_id, latest_seq),
                                )
                                conn.execute(
                                    "UPDATE chat_threads SET phase = 'DONE', status = 'DONE', summary_md = ?, closed_at = ? WHERE thread_id = ?",
                                    (text, now, thread_id),
                                )
                                next_phase = "DONE"
                                thread_done = True
                            elif not skip_discussion:
                                latest_seq = self._append_msg(
                                    conn,
                                    channel_id=channel_id,
                                    thread_id=thread_id,
                                    sender_type="SYSTEM",
                                    msg_type="SYSTEM",
                                    content="全部独立意见已提交并揭晓！进入交叉讨论阶段。",
                                    created_at=now,
                                )
                                conn.execute(
                                    "UPDATE chat_threads SET phase = 'DISCUSSION' WHERE thread_id = ?",
                                    (thread_id,),
                                )
                                host_label = th["host_seat"] or participants[0]
                                for p_seat in participants:
                                    prompt = (
                                        f"独立{'审查' if th['kind'] == 'REVIEW' else '提案'}已揭晓："
                                        f"结合 context 质疑、认可或收敛，待 {host_label} 汇总。"
                                    )
                                    self._create_task_in_tx(
                                        conn,
                                        thread_id=thread_id,
                                        channel_id=channel_id,
                                        assignee_seat=p_seat,
                                        phase="DISCUSSION",
                                        round_num=int(th["round_num"]),
                                        prompt=prompt,
                                        now=now,
                                    )
                                next_phase = "DISCUSSION"
                    if cur_phase == "DISCUSSION" or (
                        cur_phase == "INDEPENDENT"
                        and th["kind"] != "BLIND"
                        and len(participants) >= 2
                        and skip_discussion
                    ):
                        # 确定主持人（若原主持离线则取首个在线参与者）
                        online_set = self._online_members(conn, channel_id)
                        host_seat = th["host_seat"] if th["host_seat"] in online_set else (
                            next((s for s in participants if s in online_set), participants[0])
                        )
                        conn.execute(
                            "UPDATE chat_threads SET phase = 'SYNTHESIZING', host_seat = ? WHERE thread_id = ?",
                            (host_seat, thread_id),
                        )
                        self._create_task_in_tx(
                            conn,
                            thread_id=thread_id,
                            channel_id=channel_id,
                            assignee_seat=host_seat,
                            phase="SYNTHESIZING",
                            round_num=int(th["round_num"]),
                            prompt="意见已收齐：输出结论 Markdown（结论/依据或问题/分歧风险/下一步）。",
                            now=now,
                        )
                        latest_seq = self._append_msg(
                            conn,
                            channel_id=channel_id,
                            thread_id=thread_id,
                            sender_type="SYSTEM",
                            msg_type="SYSTEM",
                            content=f"各方意见已收齐，请主持人 {host_seat} 席汇总最终结论。",
                            created_at=now,
                        )
                        next_phase = "SYNTHESIZING"
                    elif cur_phase == "SYNTHESIZING":
                        conn.execute(
                            "UPDATE chat_threads SET phase = 'DONE', status = 'DONE', summary_md = ?, closed_at = ? WHERE thread_id = ?",
                            (text, now, thread_id),
                        )
                        dissolving = self._has_pending_dissolve(conn, channel_id)
                        synth_done_msg = (
                            "结论已发布，本任务完成；已收到下线指令的席位请执行 am leave 离席。"
                            if dissolving
                            else "结论已发布，本任务完成。"
                        )
                        latest_seq = self._append_msg(
                            conn,
                            channel_id=channel_id,
                            thread_id=thread_id,
                            sender_type="SYSTEM",
                            msg_type="SYSTEM",
                            content=synth_done_msg,
                            created_at=now,
                        )
                        next_phase = "DONE"
                        thread_done = True
                else:
                    next_phase = cur_phase

            dissolve_pending = self._has_pending_dissolve(conn, channel_id, seat=seat)
            receipt = {
                "ok": True,
                "seq": reply_seq if not thread_id else latest_seq,
                "thread_id": thread_id,
                "thread_phase": next_phase,
                "thread_done": thread_done,
                "next_step": (
                    "已收到结束下线通知，请立即执行 am leave 离席，勿再续调 am wait。"
                    if dissolve_pending
                    else "立即续调 am wait。"
                ),
            }
            if norm_type == "PROGRESS" and not thread_id and not dissolve_pending:
                receipt["next_step"] = "继续当前工作，托管席位完成后直接输出最终正文。"
            if dissolve_pending:
                receipt["dissolve_pending"] = True
            if not thread_id:
                receipt.update(chat_extra)
            if thread_id:
                meta = {"task_id": task_id, "submitted_type": norm_type, "receipt": receipt}
                if is_result:
                    meta["pending"] = [th["host_seat"]]
                conn.execute(
                    "UPDATE chat_messages SET meta_json = ? WHERE channel_id = ? AND seq = ?",
                    (json.dumps(meta, ensure_ascii=False), channel_id, reply_seq),
                )

        await self._after_commit(channel_id)
        return receipt

    def _create_task_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        thread_id: str,
        channel_id: str,
        assignee_seat: str,
        phase: str,
        round_num: int,
        prompt: str,
        now: str,
    ) -> str:
        task_id = f"ct-{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO chat_thread_tasks(
                task_id, thread_id, channel_id, assignee_seat, phase, round_num, state, prompt, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
            """,
            (task_id, thread_id, channel_id, assignee_seat, phase, round_num, prompt, now),
        )
        return task_id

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

    # ---------------- 人类总控端（Web / macOS App API） ----------------

    async def dissolve_channel(
        self, *, channel_id: str = DEFAULT_CHANNEL_ID, text: str = "", force: bool = False
    ) -> dict[str, Any]:
        """以用户身份向在线席位发送结束下线通知；force=True 时同时强制释放所有未离席成员。"""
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


    async def user_send(
        self,
        *,
        channel_id: str = DEFAULT_CHANNEL_ID,
        text: str,
        mode: str = "chat",
        cross_review: bool = True,
        host_seat: str | None = None,
        target_seats: list[str] | None = None,
        target_path: str = "",
    ) -> dict[str, Any]:
        """默认自由聊天，仅显式任务模式进入派发流程。"""
        body = (text or "").strip()
        if not body:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "消息内容不能为空。", http_status=400)
        now = self.clock.now().isoformat()
        mode = mode.strip().lower()
        # 仅完整的离席指令覆盖输入框保留的任务模式，保留用户选中的接收范围。
        leaving = re.fullmatch(r"(?:请)?(?:大家|全员|全部)?(?:下线|离席)[。！!]*", body) is not None
        if leaving:
            mode = "chat"
        if mode in ("chat", "auto", ""):
            with self.db.write() as conn:
                self._ensure_channel_in_tx(conn, channel_id)
                online = list(self._online_members(conn, channel_id))
                if target_seats:
                    targets = self._validate_targets(target_seats, online)
                else:
                    mentions = _seat_mentions(body, at_only=True)
                    # 未点名时默认提醒全体在线席位；显式 @ 了离线席位时保持空列表，避免误唤醒全员。
                    targets = [seat for seat in online if seat in mentions] if mentions else online
                seq = self._append_msg(
                    conn, channel_id=channel_id, sender_type="USER", sender_name="我",
                    msg_type="CHAT", target_seats=targets, content=body,
                    meta={"pending": targets, "dissolve": leaving}, created_at=now,
                )
            await self._after_commit(channel_id)
            return {"ok": True, "thread": None, "seq": seq, "notified": targets}
        if mode not in ("qa", "review", "discuss", "blind"):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "未知发送模式。", http_status=400)

        with self.db.write() as conn:
            self._ensure_channel_in_tx(conn, channel_id)
            members_by_seat = self._online_members(conn, channel_id)
            online_seats = list(members_by_seat)
            channel_host = self._channel_host_seat(conn, channel_id)
            if channel_host not in members_by_seat:
                channel_host = ""
            # 点名当前主持人执行任务、其他人离席时，单独通知非参与席位。
            others = []
            directed = re.fullmatch(
                r"@?([a-zA-Z])\s*(?:席)?[，, ]*你.+?[。！!，,；;\n]\s*(其他人(?:可以|请)?下线了?[。！!]*)",
                body, re.DOTALL,
            )
            host_only = (directed is not None and directed[1].upper() == channel_host and mode in ("qa", "discuss")
                    and not target_seats and not host_seat)
            if host_only and directed:
                target_seats = [channel_host]
                host_seat = channel_host
                others = [seat for seat in online_seats if seat != channel_host]
                body = body[:directed.start(2)].rstrip()
            has_mentions = bool(_seat_mentions(body))
            default_host: str | None = None
            if channel_host:
                if mode in ("discuss", "review"):
                    default_host = channel_host
                elif mode == "qa" and not target_seats and not has_mentions:
                    default_host = channel_host

            intent = parse_user_intent(
                body,
                online_seats,
                explicit_mode=mode,
                explicit_host=host_seat,
                explicit_targets=target_seats,
                explicit_path=target_path,
                default_host=default_host,
            )
            if intent.participants or target_seats or host_seat:
                intent.participants = self._validate_targets(intent.participants, online_seats)
            # 已指定频道主持人时，正常任务由主持人接收，再分配子任务并汇总结果。
            use_host_flow = (
                bool(channel_host)
                and intent.kind in ("QA", "DISCUSS", "REVIEW")
                and bool(intent.host_seat)
                and intent.host_seat in members_by_seat
            )
            user_seq = self._append_msg(
                conn,
                channel_id=channel_id,
                sender_type="USER",
                sender_name="我",
                msg_type="CHAT",
                target_seats=intent.participants,
                content=body,
                meta={"cross_review": cross_review, "intent_kind": intent.kind, "host_seat": intent.host_seat, "target_path": intent.target_path},
                created_at=now,
            )

            if others and directed:
                self._append_msg(
                    conn, channel_id=channel_id, sender_type="USER", sender_name="我",
                    msg_type="CHAT", target_seats=others, content=directed[2],
                    meta={"pending": others, "dissolve": True}, created_at=now,
                )

            if not intent.participants:
                latest_seq = self._append_msg(
                    conn,
                    channel_id=channel_id,
                    sender_type="SYSTEM",
                    msg_type="SYSTEM",
                    content="当前没有在线 AI 席位。请先在 IDE 中运行 am join 软件名。",
                    created_at=now,
                )
                return {
                    "ok": True,
                    "seq": user_seq,
                    "thread": None,
                    "warning": "当前没有在线 AI 席位",
                }

            thread_id = f"th-{uuid.uuid4().hex[:8]}"
            init_phase = "SYNTHESIZING" if use_host_flow else ("QA" if intent.kind == "QA" else "INDEPENDENT")
            conn.execute(
                """
                INSERT INTO chat_threads(
                    thread_id, channel_id, kind, topic, target_path, host_seat,
                    participants_json, phase, status, round_num, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 1, 'USER', ?)
                """,
                (
                    thread_id,
                    channel_id,
                    intent.kind,
                    body,
                    intent.target_path,
                    intent.host_seat,
                    json.dumps(intent.participants, ensure_ascii=False),
                    init_phase,
                    now,
                ),
            )
            # 把人类原始消息关联到新建线程
            conn.execute(
                "UPDATE chat_messages SET thread_id = ? WHERE channel_id = ? AND seq = ?",
                (thread_id, channel_id, user_seq),
            )

            kind_label = {
                "QA": "问答",
                "DISCUSS": "方案讨论",
                "REVIEW": "独立代码审查",
                "BLIND": "盲交揭晓",
            }[intent.kind]
            path_txt = f"，目标：{intent.target_path}" if intent.target_path else ""
            if use_host_flow:
                host_seat_target = intent.host_seat or intent.participants[0]
                latest_seq = self._append_msg(
                    conn,
                    channel_id=channel_id,
                    thread_id=thread_id,
                    sender_type="SYSTEM",
                    msg_type="TASK_DISPATCH",
                    content=(
                        f"已发起【{kind_label}】任务，主持人：{host_seat_target} 席接收并分配、汇总结果"
                        f"（参与席位：{'、'.join(intent.participants)}{path_txt}）。"
                    ),
                    created_at=now,
                )
                prompt = (
                    "你是主持人：接收本任务后通过 am contact 席位 内容 --delegate 将子任务分配给合适席位"
                    "（可先 am status 查看 tags），收齐全部 RESULT 后用 am reply 提交汇总结论"
                    "（结论/依据/风险/下一步）。"
                )
                if host_only:
                    prompt = "请独立完成本任务并用 am reply 提交结论。其他席位已另行通知离席，无需转达或委派。"
                self._create_task_in_tx(
                    conn,
                    thread_id=thread_id,
                    channel_id=channel_id,
                    assignee_seat=host_seat_target,
                    phase=init_phase,
                    round_num=1,
                    prompt=prompt,
                    now=now,
                )
            else:
                host_txt = f"，主持人：{intent.host_seat} 席" if intent.host_seat and intent.kind not in ("QA", "BLIND") else ""
                blind_suffix = "（交齐前互不可见）" if intent.kind == "BLIND" else ""
                latest_seq = self._append_msg(
                    conn,
                    channel_id=channel_id,
                    thread_id=thread_id,
                    sender_type="SYSTEM",
                    msg_type="TASK_DISPATCH",
                    content=f"已发起【{kind_label}】任务，参与席位：{'、'.join(intent.participants)}{host_txt}{path_txt}{blind_suffix}。",
                    created_at=now,
                )

                for p_seat in intent.participants:
                    if intent.kind == "REVIEW":
                        target_tip = "（见 target_path）" if intent.target_path else ""
                        prompt = f"独立审查 topic{target_tip}：按严重度/位置/影响/建议列清单；交齐前互不可见。"
                    elif intent.kind == "DISCUSS":
                        role_note = f"你主持({p_seat})" if p_seat == intent.host_seat else f"{intent.host_seat} 主持"
                        prompt = f"独立提案：针对 topic 给方案/依据/权衡（{role_note}）；交齐后揭晓讨论。"
                    elif intent.kind == "BLIND":
                        prompt = "盲交（密封提交）：针对 topic 作答，提交后暂时保密；全员交齐或管理员提前揭晓后统一公开，请传 msg_type='OPINION'。"
                    else:
                        prompt = "针对 topic 简洁回答。"

                    self._create_task_in_tx(
                        conn,
                        thread_id=thread_id,
                        channel_id=channel_id,
                        assignee_seat=p_seat,
                        phase=init_phase,
                        round_num=1,
                        prompt=prompt,
                        now=now,
                    )


        await self._after_commit(channel_id)
        return {
            "ok": True,
            "seq": user_seq,
            "thread": {
                "thread_id": thread_id,
                "kind": intent.kind,
                "host_seat": intent.host_seat,
                "participants": intent.participants,
                "target_path": intent.target_path,
                "phase": init_phase,
            },
        }

    async def thread_followup(
        self,
        *,
        thread_id: str,
        text: str,
        target_seats: list[str] | None = None,
    ) -> dict[str, Any]:
        """在指定线程下追问或推动新一轮讨论。"""
        body = (text or "").strip()
        if not body:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "追问内容不能为空。", http_status=400)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            th = conn.execute("SELECT * FROM chat_threads WHERE thread_id = ?", (thread_id,)).fetchone()
            if th is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "线程不存在。", http_status=404)
            channel_id = th["channel_id"]
            if th["status"] != "DONE":
                raise MeetingError(ErrorCode.REQUEST_CONFLICT, "仅已完成的线程可追问，请等待完成或另开任务。", http_status=409)
            online = list(self._online_members(conn, channel_id))
            requested = target_seats or json.loads(th["participants_json"])
            participants = self._validate_targets(requested, online)
            channel_host = self._channel_host_seat(conn, channel_id)
            th_host = (th["host_seat"] or "").strip().upper()
            # 追问沿用线程原主持人（显式选择优先）；原主持人不在线时再回落到频道主持人
            host = (
                (th_host if th_host in participants else "")
                or (channel_host if channel_host in participants else "")
                or participants[0]
            )
            host_flow = (
                bool(channel_host)
                and th["kind"] in ("QA", "DISCUSS", "REVIEW")
                and host in online
            )
            phase = "QA" if th["kind"] in ("DELEGATE", "QA") else "DISCUSSION"
            if host_flow:
                phase = "SYNTHESIZING"
            if th["kind"] == "DELEGATE":
                host = th["host_seat"]
            new_round = int(th["round_num"]) + 1
            conn.execute(
                """UPDATE chat_threads SET status = 'ACTIVE', phase = ?, round_num = ?,
                   participants_json = ?, host_seat = ?, summary_md = '', closed_at = NULL WHERE thread_id = ?""",
                (phase, new_round, json.dumps(participants), host, thread_id),
            )
            latest_seq = self._append_msg(
                conn,
                channel_id=channel_id,
                thread_id=thread_id,
                sender_type="USER",
                sender_name="我",
                msg_type="CHAT",
                target_seats=participants,
                content=body,
                created_at=now,
            )
            followup_prompt = (
                "你是主持人：回应 context 最新追问，必要时通过 am contact 席位 内容 --delegate 分配子任务，"
                "收齐 RESULT 后用 am reply 提交汇总结论。"
                if host_flow
                else "回应 context 最新追问。"
            )
            for p_seat in ([host] if host_flow else participants):
                self._create_task_in_tx(
                    conn,
                    thread_id=thread_id,
                    channel_id=channel_id,
                    assignee_seat=p_seat,
                    phase=phase,
                    round_num=new_round,
                    prompt=followup_prompt,
                    now=now,
                )
        await self._after_commit(channel_id)
        return {"ok": True, "thread_id": thread_id, "round_num": new_round, "participants": participants}

    async def cancel_thread(self, *, thread_id: str) -> dict[str, Any]:
        """终止进行中的子任务线程，让各席位回到待命状态。"""
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            th = conn.execute("SELECT * FROM chat_threads WHERE thread_id = ?", (thread_id,)).fetchone()
            if th is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "线程不存在。", http_status=404)
            channel_id = th["channel_id"]
            if th["status"] != "ACTIVE":
                raise MeetingError(ErrorCode.REQUEST_CONFLICT, "只能结束进行中的线程。", http_status=409)
            cancelled_ids = [
                r["task_id"]
                for r in conn.execute(
                    "SELECT task_id FROM chat_thread_tasks WHERE thread_id = ? AND state IN ('PENDING', 'DELIVERED')",
                    (thread_id,),
                ).fetchall()
            ]
            conn.execute(
                "UPDATE chat_thread_tasks SET state = 'CANCELLED' WHERE thread_id = ? AND state IN ('PENDING', 'DELIVERED')",
                (thread_id,),
            )
            self._release_task_leases(cancelled_ids)
            conn.execute(
                "UPDATE chat_threads SET status = 'CANCELLED', phase = 'DONE', closed_at = ? WHERE thread_id = ?",
                (now, thread_id),
            )
            dissolving = self._has_pending_dissolve(conn, channel_id)
            cancel_msg = (
                "已手动结束本任务；已收到下线指令的席位请执行 am leave 离席。"
                if dissolving
                else "已手动结束本任务，各席位继续保持心跳待命。"
            )
            seq = self._append_msg(
                conn,
                channel_id=channel_id,
                thread_id=thread_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                content=cancel_msg,
                created_at=now,
            )
        await self._after_commit(channel_id)
        return {"ok": True, "thread_id": thread_id, "status": "CANCELLED"}

    @staticmethod
    def _build_blind_summary_in_tx(
        conn: sqlite3.Connection,
        thread_id: str,
        *,
        pending_seats: list[str] | None = None,
    ) -> tuple[str, int]:
        """汇总盲交线程已提交内容，返回 (summary_md, revealed_count)。"""
        rows = conn.execute(
            """SELECT sender_seat, sender_name, content
               FROM chat_messages
               WHERE thread_id = ? AND sender_type = 'AI'
               ORDER BY seq ASC""",
            (thread_id,),
        ).fetchall()
        blocks: list[str] = []
        for r in rows:
            seat = r["sender_seat"] or "?"
            name = r["sender_name"] or f"{seat} 席"
            label = f"{seat} 席（{name}）" if name != f"{seat} 席" else f"{seat} 席"
            blocks.append(f"**{label}**：\n{r['content']}")
        if not blocks:
            blocks.append("（暂无已提交内容）")
        if pending_seats:
            blocks.append(f"未提交席位：{'、'.join(pending_seats)}")
        return "\n\n".join(blocks), len(rows)

    async def open_blind_thread(
        self,
        *,
        binding: str,
        topic: str,
        target_seats: list[str] | None = None,
        channel_id: str = DEFAULT_CHANNEL_ID,
    ) -> dict[str, Any]:
        """由在线 AI 发起一轮盲交（密封提交）线程，交齐或提前揭晓后统一公开。"""
        body = (topic or "").strip()
        if not body:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "盲交主题不能为空。", http_status=400)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            sender = self._auth_member(conn, channel_id, binding)
            host_seat = sender["seat"]
            members_by_seat = self._online_members(conn, channel_id)
            online_seats = list(members_by_seat)
            if target_seats:
                participants = self._validate_targets(target_seats, online_seats)
            else:
                participants = online_seats
            if not participants:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, "当前没有在线 AI 席位可参与盲交。", http_status=400)

            thread_id = f"th-{uuid.uuid4().hex[:8]}"
            conn.execute(
                """
                INSERT INTO chat_threads(
                    thread_id, channel_id, kind, topic, target_path, host_seat,
                    participants_json, phase, status, round_num, created_by, created_at
                ) VALUES (?, ?, 'BLIND', ?, '', ?, ?, 'INDEPENDENT', 'ACTIVE', 1, ?, ?)
                """,
                (
                    thread_id,
                    channel_id,
                    body,
                    host_seat,
                    json.dumps(participants, ensure_ascii=False),
                    host_seat,
                    now,
                ),
            )
            prompt = "盲交（密封提交）：针对 topic 作答，提交后暂时保密；全员交齐或管理员提前揭晓后统一公开，请传 msg_type='OPINION'。"
            latest_seq = self._append_msg(
                conn,
                channel_id=channel_id,
                thread_id=thread_id,
                sender_type="SYSTEM",
                msg_type="TASK_DISPATCH",
                content=f"已发起【盲交揭晓】任务，参与席位：{'、'.join(participants)}（交齐前互不可见）。",
                created_at=now,
            )
            for p_seat in participants:
                self._create_task_in_tx(
                    conn,
                    thread_id=thread_id,
                    channel_id=channel_id,
                    assignee_seat=p_seat,
                    phase="INDEPENDENT",
                    round_num=1,
                    prompt=prompt,
                    now=now,
                )


        await self._after_commit(channel_id)
        return {
            "ok": True,
            "channel_id": channel_id,
            "thread_id": thread_id,
            "kind": "BLIND",
            "host_seat": host_seat,
            "participants": participants,
            "phase": "INDEPENDENT",
            "seq": latest_seq,
        }

    async def reveal_blind_thread(
        self,
        *,
        thread_id: str,
        requester_seat: str | None = None,
        channel_id: str | None = None,
    ) -> dict[str, Any]:
        """提前揭晓进行中的盲交线程：翻为公开、取消未交任务并释放租约、通知在线参与席位。"""
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            th = conn.execute("SELECT * FROM chat_threads WHERE thread_id = ?", (thread_id,)).fetchone()
            if th is None or (channel_id is not None and th["channel_id"] != channel_id):
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "线程不存在。", http_status=404)
            if th["kind"] != "BLIND":
                raise MeetingError(ErrorCode.REQUEST_CONFLICT, "仅盲交线程支持提前揭晓。", http_status=409)
            if th["status"] != "ACTIVE":
                raise MeetingError(ErrorCode.REQUEST_CONFLICT, "仅进行中的盲交线程可提前揭晓。", http_status=409)
            if requester_seat is not None:
                norm_req = requester_seat.strip().upper()
                host = (th["host_seat"] or "").strip().upper()
                if not host or norm_req != host:
                    raise MeetingError(ErrorCode.FORBIDDEN, "仅该盲交线程的发起席可提前揭晓。", http_status=403)

            ch_id = th["channel_id"]
            participants = json.loads(th["participants_json"] or "[]")
            conn.execute(
                "UPDATE chat_messages SET visibility = 'PUBLIC' WHERE thread_id = ? AND visibility = 'PRIVATE'",
                (thread_id,),
            )
            unfinished = conn.execute(
                """SELECT task_id, assignee_seat
                   FROM chat_thread_tasks
                   WHERE thread_id = ? AND state IN ('PENDING', 'DELIVERED')
                   ORDER BY created_at ASC""",
                (thread_id,),
            ).fetchall()
            cancelled_ids = [r["task_id"] for r in unfinished]
            pending_seats = list(dict.fromkeys(r["assignee_seat"] for r in unfinished))
            if cancelled_ids:
                conn.execute(
                    "UPDATE chat_thread_tasks SET state = 'CANCELLED' WHERE thread_id = ? AND state IN ('PENDING', 'DELIVERED')",
                    (thread_id,),
                )
                self._release_task_leases(cancelled_ids)

            summary_md, revealed_count = self._build_blind_summary_in_tx(
                conn, thread_id, pending_seats=pending_seats
            )
            conn.execute(
                "UPDATE chat_threads SET phase = 'DONE', status = 'DONE', summary_md = ?, closed_at = ? WHERE thread_id = ?",
                (summary_md, now, thread_id),
            )
            online_set = self._online_members(conn, ch_id)
            online_participants = [s for s in participants if s in online_set]
            prefix = f"{requester_seat.strip().upper()} 席已提前揭晓盲交结果！" if requester_seat else "管理员已提前揭晓盲交结果！"
            seq = self._append_msg(
                conn,
                channel_id=ch_id,
                thread_id=thread_id,
                sender_type="SYSTEM",
                msg_type="SYSTEM",
                content=f"{prefix}\n\n{summary_md}",
                meta={"pending": online_participants} if online_participants else {},
                created_at=now,
            )

        await self._after_commit(ch_id)
        return {
            "ok": True,
            "thread_id": thread_id,
            "status": "DONE",
            "revealed_count": revealed_count,
            "pending_seats": pending_seats,
            "summary_md": summary_md,
        }

    async def reveal_blind_thread_by_member(
        self,
        *,
        binding: str,
        thread_id: str,
        channel_id: str = DEFAULT_CHANNEL_ID,
    ) -> dict[str, Any]:
        """由在线发起席调用的提前揭晓入口。"""
        with self.db.read() as conn:
            m = self._auth_member(conn, channel_id, binding)
            requester_seat = m["seat"]
        return await self.reveal_blind_thread(
            thread_id=thread_id, requester_seat=requester_seat, channel_id=channel_id
        )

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
                "SELECT thread_id, kind, phase, host_seat, topic FROM chat_threads "
                "WHERE channel_id = ? AND status = 'ACTIVE' ORDER BY created_at DESC",
                (channel_id,),
            ).fetchall()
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
                "threads": threads,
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
                }
                for t in st["threads"]
            ],
        }

    @staticmethod
    def _validate_directory(raw_path: str) -> str:
        """校验并规范化可选的本地工作区目录。"""
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return ""
        resolved = Path(cleaned).expanduser().resolve()
        if not resolved.is_dir():
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"目录不存在或不可访问：{resolved}",
                retryable=False,
                http_status=400,
            )
        return str(resolved)

    def set_channel_workspace(self, *, channel_id: str, workspace_path: str = "") -> dict[str, Any]:
        """设置或清空频道默认工作区目录。"""
        resolved = self._validate_directory(workspace_path)
        with self.db.write() as conn:
            self._ensure_channel_in_tx(conn, channel_id)
            conn.execute(
                "UPDATE chat_channels SET workspace_path = ? WHERE channel_id = ?",
                (resolved, channel_id),
            )
        return {"ok": True, "channel_id": channel_id, "workspace_path": resolved}

    def get_global_workspace(self) -> str:
        """读取全局默认工作区目录。"""
        with self.db.read() as conn:
            return self._read_global_workspace(conn)

    @staticmethod
    def _read_global_workspace(conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'default_workspace'").fetchone()
        return str(row["value"] or "") if row is not None else ""

    def set_global_workspace(self, *, workspace_path: str = "") -> dict[str, Any]:
        """设置或清空全局默认工作区目录。"""
        resolved = self._validate_directory(workspace_path)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO app_settings(key, value, updated_at)
                VALUES ('default_workspace', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (resolved, now),
            )
        return {"ok": True, "workspace_path": resolved}

    @staticmethod
    def _preset_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "preset_id": row["preset_id"],
            "name": row["name"],
            "tool": row["tool"],
            "model": row["model"],
            "effort": row["effort"],
            "display_name": row["display_name"],
            "default_cwd": row["default_cwd"],
            "sort_order": row["sort_order"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_cli_presets(self) -> list[dict[str, Any]]:
        """返回按排序排列的本机 CLI 启动预设列表。"""
        with self.db.read() as conn:
            return self._read_cli_presets(conn)

    def _read_cli_presets(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM cli_presets ORDER BY sort_order ASC, created_at ASC"
        ).fetchall()
        return [self._preset_row_to_dict(r) for r in rows]

    def get_cli_preset(self, preset_id: str) -> dict[str, Any] | None:
        """按 ID 获取单个 CLI 启动预设。"""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM cli_presets WHERE preset_id = ?",
                ((preset_id or "").strip(),),
            ).fetchone()
        return self._preset_row_to_dict(row) if row is not None else None

    def save_cli_preset(
        self,
        *,
        preset_id: str = "",
        name: str,
        tool: str = "agy",
        model: str,
        effort: str = "",
        display_name: str = "",
        default_cwd: str = "",
        sort_order: int = 100,
    ) -> dict[str, Any]:
        """新增或更新本机 CLI 启动预设。"""
        clean_name = (name or "").strip()
        clean_tool = (tool or "agy").strip().lower()
        clean_model = (model or "").strip()
        clean_effort = (effort or "").strip().lower()
        clean_display = (display_name or "").strip()
        if not clean_name:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "预设名称不能为空。", http_status=400)
        if len(clean_name) > 40:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "预设名称最多 40 个字符。", http_status=400)
        from ai_meeting.launcher.adapters import SUPPORTED_CLI_TOOLS

        if clean_tool not in SUPPORTED_CLI_TOOLS:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"暂不支持工具类型：{clean_tool}", http_status=400)
        if not clean_model:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "模型 ID 不能为空。", http_status=400)
        resolved_cwd = self._validate_directory(default_cwd)
        pid = (preset_id or "").strip() or f"{clean_tool}-{uuid.uuid4().hex[:8]}"
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO cli_presets(
                    preset_id, name, tool, model, effort, display_name, default_cwd,
                    sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(preset_id) DO UPDATE SET
                    name = excluded.name,
                    tool = excluded.tool,
                    model = excluded.model,
                    effort = excluded.effort,
                    display_name = excluded.display_name,
                    default_cwd = excluded.default_cwd,
                    sort_order = excluded.sort_order,
                    updated_at = excluded.updated_at
                """,
                (
                    pid, clean_name, clean_tool, clean_model, clean_effort,
                    clean_display, resolved_cwd, int(sort_order), now, now,
                ),
            )
            row = conn.execute("SELECT * FROM cli_presets WHERE preset_id = ?", (pid,)).fetchone()
        return {"ok": True, "preset": self._preset_row_to_dict(row)}

    def delete_cli_preset(self, *, preset_id: str) -> dict[str, Any]:
        """删除指定 CLI 启动预设。"""
        pid = (preset_id or "").strip()
        if not pid:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "preset_id 不能为空。", http_status=400)
        with self.db.write() as conn:
            cursor = conn.execute("DELETE FROM cli_presets WHERE preset_id = ?", (pid,))
            if cursor.rowcount == 0:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "预设不存在。", http_status=404)
        return {"ok": True, "preset_id": pid, "deleted": True}

    def touch_member(self, member_id: str) -> None:
        """刷新成员活跃时间，供托管 Worker 执行耗时任务期间保活。"""
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            conn.execute(
                "UPDATE chat_members SET last_seen = ? WHERE member_id = ? AND left_at IS NULL",
                (now, member_id),
            )

    def latest_channel_seq(self, channel_id: str) -> int:
        """返回频道已分配的最大序号，清理历史后仍可作为轮次游标。"""
        with self.db.read() as conn:
            return self._next_seq(conn, channel_id) - 1

    def is_task_active(self, task_id: str) -> bool:
        """判断任务及其所属线程当前是否仍处于有效进行中状态。"""
        tid = (task_id or "").strip()
        if not tid:
            return False
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT t.state, th.status
                FROM chat_thread_tasks t
                JOIN chat_threads th ON th.thread_id = t.thread_id
                WHERE t.task_id = ?
                """,
                (tid,),
            ).fetchone()
        if row is None:
            return False
        return row["status"] == "ACTIVE" and row["state"] in ("PENDING", "DELIVERED")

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
                    "SELECT state FROM chat_thread_tasks WHERE task_id = ?",
                    (active_task_id,),
                ).fetchone()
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
                              msg_type, target_seats_json, content, created_at
                       FROM chat_messages
                       WHERE channel_id = ? AND visibility = 'PUBLIC' AND seq > ?
                       ORDER BY seq DESC LIMIT ?""",
                    (channel_id, cleared_before, clamped_limit),
                ).fetchall()
                rows.reverse()
            else:
                rows = conn.execute(
                    """SELECT seq, thread_id, sender_type, sender_seat, sender_name,
                              msg_type, target_seats_json, content, created_at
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
            messages.append(
                {
                    "seq": int(r["seq"]),
                    "thread_id": r["thread_id"],
                    "from": r["sender_name"] or r["sender_seat"] or r["sender_type"],
                    "seat": r["sender_seat"],
                    "type": r["msg_type"],
                    "target_seats": targets,
                    "content": r["content"],
                    "created_at": r["created_at"],
                }
            )
        return {
            "ok": True,
            "channel_id": channel_id,
            "free_discussion": fd_enabled,
            "free_discussion_used": fd_used,
            "free_discussion_limit": fd_limit,
            "cleared_before_seq": cleared_before,
            "messages": messages,
        }

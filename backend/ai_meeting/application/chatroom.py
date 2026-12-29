"""常驻聊天室入口，统一管理共享状态、租约和长轮询。"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

from ai_meeting.application.notifier import RoomNotifier
from ai_meeting.application.room.channels import ChannelsMixin
from ai_meeting.application.room.delivery import DeliveryMixin
from ai_meeting.application.room.discussion import DiscussionMixin
from ai_meeting.application.room.intent import ParsedIntent, parse_user_intent
from ai_meeting.application.room.members import MembersMixin
from ai_meeting.application.room.queries import QueriesMixin
from ai_meeting.application.room.replies import RepliesMixin
from ai_meeting.application.room.rules import (
    DEFAULT_CHANNEL_ID,
    DEFAULT_CHANNEL_NAME,
    FREE_DISCUSSION_LIMIT_MAX,
    FREE_DISCUSSION_MAX_BROADCASTS,
    MAX_IDE_NAME_LENGTH,
    MAX_SEAT_TAGS,
    MAX_SEAT_TAG_LENGTH,
    PRESET_SEAT_TAGS,
    SEAT_TAG_GROUPS,
    match_ide_default_tags,
    merge_effective_tags,
    normalize_ide_name,
    normalize_seat_tags,
)
from ai_meeting.application.room.seats import SeatsMixin
from ai_meeting.application.room.scheduling import SchedulingMixin
from ai_meeting.application.room.settings import SettingsMixin
from ai_meeting.application.room.threads import ThreadsMixin
from ai_meeting.clock import Clock, SystemClock
from ai_meeting.config import AppConfig
from ai_meeting.storage.database import Database


__all__ = [
    "ChatRoomService",
    "DEFAULT_CHANNEL_ID",
    "DEFAULT_CHANNEL_NAME",
    "FREE_DISCUSSION_LIMIT_MAX",
    "FREE_DISCUSSION_MAX_BROADCASTS",
    "MAX_IDE_NAME_LENGTH",
    "MAX_SEAT_TAGS",
    "MAX_SEAT_TAG_LENGTH",
    "PRESET_SEAT_TAGS",
    "ParsedIntent",
    "SEAT_TAG_GROUPS",
    "match_ide_default_tags",
    "merge_effective_tags",
    "normalize_ide_name",
    "normalize_seat_tags",
    "parse_user_intent",
]


def _compute_chat_backoff(empty_waits: int, max_wait_seconds: int) -> int:
    """聊天室长轮询渐进退避梯队（偏向更长等待以大幅降低空等 Token 消耗）。"""
    ladder = (30, 45, 60, 60)
    idx = min(max(empty_waits, 0), len(ladder) - 1)
    return max(1, min(ladder[idx], max_wait_seconds))


@dataclass(slots=True)
class _TaskLease:
    """进程内任务投递租约（重启自动清空，避免DB残留死锁）。"""

    member_id: str
    channel_id: str
    seat: str
    expires_at: float


class ChatRoomService(
    SchedulingMixin,
    SeatsMixin,
    DiscussionMixin,
    DeliveryMixin,
    ChannelsMixin,
    MembersMixin,
    ThreadsMixin,
    RepliesMixin,
    QueriesMixin,
    SettingsMixin,
):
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
                          AND t.execution_state IN ('QUEUED', 'RUNNING')
                          AND t.phase = th.phase AND t.round_num = th.round_num
                          AND NOT (t.state = 'DELIVERED' AND t.task_id = COALESCE(?, ''))
                        ORDER BY t.priority_seq DESC, t.created_at ASC, t.rowid ASC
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
                            "UPDATE chat_thread_tasks SET state = 'DELIVERED', execution_state = 'RUNNING', priority_seq = 0 WHERE task_id = ?",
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

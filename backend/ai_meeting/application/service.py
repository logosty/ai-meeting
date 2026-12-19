"""AI Meeting 核心持久化协调服务。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ai_meeting.adapters.check_runner import run_whitelisted_check
from ai_meeting.adapters.git_snapshot import canonicalize_root, capture_stable_snapshot
from ai_meeting.application.discussion import advance_discussion_in_tx
from ai_meeting.application.notifier import RoomNotifier
from ai_meeting.application.report_renderer import build_facts_snapshot, render_report_markdown
from ai_meeting.application.review import advance_review_in_tx, evaluate_review_pass
from ai_meeting.application.security import generate_binding, hash_secret, payload_hash
from ai_meeting.clock import Clock, SystemClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import (
    CheckResultStatus,
    DiscussionTemplate,
    ErrorCode,
    EventVisibility,
    MeetingMode,
    MeetingOutcome,
    MeetingPhase,
    NextActionType,
    ParticipantState,
    RoomStatus,
    StartPolicy,
    TaskKind,
    TaskState,
    VoteChoice,
)
from ai_meeting.domain.errors import MeetingError
from ai_meeting.domain.schemas import get_payload_template, validate_task_payload
from ai_meeting.storage.database import Database
from ai_meeting.storage.repositories import (
    append_event,
    get_active_participants,
    get_room_row,
    get_seats,
)


_SKIP_NEXT_EVENT_TYPES = {"SEAT_JOINED", "SEAT_READY", "END_ACKED"}
_FOLD_SELF_EVENT_TYPES = {
    "CRITIQUE_SUBMITTED",
    "RESPOND_SUBMITTED",
    "RESOLVE_SUBMITTED",
    "ISSUE_RESOLVED",
    "SYNTHESIZE_SUBMITTED",
    "PROPOSAL_SYNTHESIZED",
    "IMPLEMENT_SUBMITTED",
    "ADDRESS_SUBMITTED",
    "REVIEW_SUBMITTED",
    "ARBITRATE_SUBMITTED",
    "ARBITRATION_SUBMITTED",
    "MEMBER_MESSAGE",
}


def _parse_dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _compute_backoff(empty_waits: int, max_wait_seconds: int) -> tuple[int, int]:
    """根据连续空等次数计算渐进长轮询等待秒数与 retry_after_ms。"""
    wait_ladder = (15, 25, 35, 45)
    retry_ladder = (500, 1000, 2000, 3000, 5000)
    idx_w = min(max(empty_waits, 0), len(wait_ladder) - 1)
    idx_r = min(max(empty_waits, 0), len(retry_ladder) - 1)
    wait_s = min(wait_ladder[idx_w], max_wait_seconds)
    return max(1, wait_s), retry_ladder[idx_r]


class MeetingService:
    """基于 SQLite 事务与内存异步通知的生产级会议协调服务。"""

    def __init__(
        self,
        config: AppConfig | None = None,
        clock: Clock | None = None,
        db: Database | None = None,
        after_commit_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config or AppConfig()
        self.config.ensure_dirs()
        self.clock = clock or SystemClock()
        self.db = db or Database(self.config.db_path)  # type: ignore[arg-type]
        self.notifier = RoomNotifier()
        self.after_commit_hook = after_commit_hook
        # 仅短期缓存 create/join 的本人响应（用于幂等重试返回本人 binding，不落明文到日志或事件）
        self._join_response_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._ws_listeners: list[Callable[[str, int], Any]] = []

    def register_ws_listener(self, cb: Callable[[str, int], Any]) -> None:
        self._ws_listeners.append(cb)

    def _envelope(self, data: dict[str, Any], room_version: int = 0) -> dict[str, Any]:
        return {
            "ok": True,
            "data": data,
            "room_version": room_version,
            "server_time": self.clock.now().isoformat(),
        }

    def _idempotency_ttl(self) -> str:
        return (self.clock.now() + timedelta(hours=24)).isoformat()

    async def _after_commit(self, room_id: str, latest_seq: int | None = None, op: str = "") -> None:
        if self.after_commit_hook is not None:
            self.after_commit_hook(op)
        await self.notifier.notify(room_id)
        if latest_seq is not None:
            for cb in list(self._ws_listeners):
                try:
                    cb(room_id, latest_seq)
                except Exception:
                    pass

    def _auth_participant(
        self, conn: sqlite3.Connection, room_id: str, binding: str
    ) -> tuple[sqlite3.Row, sqlite3.Row]:
        """校验参会凭据（撤销凭据优先于一切业务或幂等读取）。"""
        b_hash = hash_secret(binding)
        p = conn.execute(
            "SELECT * FROM participants WHERE room_id = ? AND binding_hash = ?",
            (room_id, b_hash),
        ).fetchone()
        if p is None or p["left_at"] is not None:
            raise MeetingError(
                ErrorCode.BINDING_INVALID,
                "参会凭据无效或已被撤销。",
                recovery_action="请停止重试并回到本机管理面板确认参会身份。",
                http_status=403,
            )
        room = get_room_row(conn, room_id)
        if room is None:
            raise MeetingError(
                ErrorCode.BINDING_INVALID,
                "会议不存在或凭据无效。",
                http_status=403,
            )
        return room, p

    def _check_idempotency(
        self,
        conn: sqlite3.Connection,
        principal_scope: str,
        request_id: str,
        req_body: dict[str, Any],
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT payload_hash, response_json FROM idempotency WHERE principal_scope = ? AND request_id = ?",
            (principal_scope, request_id),
        ).fetchone()
        if row is None:
            return None
        p_hash = payload_hash(req_body)
        if row["payload_hash"] != p_hash:
            raise MeetingError(
                ErrorCode.REQUEST_CONFLICT,
                "相同 request_id 不允许携带不同参数重复提交。",
                recovery_action="请使用新的 request_id 重新提交。",
                http_status=409,
            )
        return json.loads(row["response_json"])

    def _save_idempotency(
        self,
        conn: sqlite3.Connection,
        principal_scope: str,
        request_id: str,
        req_body: dict[str, Any],
        resp: dict[str, Any],
        room_id: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO idempotency(principal_scope, request_id, payload_hash, response_json, room_id, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                principal_scope,
                request_id,
                payload_hash(req_body),
                json.dumps(resp, ensure_ascii=False),
                room_id,
                self._idempotency_ttl(),
            ),
        )

    def _create_task_row(
        self,
        conn: sqlite3.Connection,
        *,
        room_id: str,
        assignee: str,
        stage_rev: int,
        kind: TaskKind,
        prompt: str,
        meta: dict[str, Any] | None = None,
    ) -> str:
        task_id = f"task-{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO tasks(task_id, room_id, assignee, stage_rev, kind, state, prompt, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                room_id,
                assignee,
                stage_rev,
                kind.value,
                TaskState.PENDING.value,
                prompt,
                json.dumps(meta or {}, ensure_ascii=False),
                self.clock.now().isoformat(),
            ),
        )
        return task_id

    def _finalize_and_close(
        self,
        conn: sqlite3.Connection,
        room_id: str,
        *,
        outcome: MeetingOutcome,
        reason: str,
        host_notes: dict[str, Any] | None = None,
    ) -> int:
        """生成不可变事实报告、写入 deliveries 并关闭会议。"""
        now = self.clock.now().isoformat()
        conn.execute(
            "UPDATE tasks SET state = ? WHERE room_id = ? AND state IN (?, ?)",
            (TaskState.CANCELLED.value, room_id, TaskState.PENDING.value, TaskState.LEASED.value),
        )
        conn.execute(
            """
            UPDATE rooms SET status = ?, phase = ?, outcome = ?, closed_at = ?, updated_at = ?, version = version + 1
            WHERE room_id = ?
            """,
            (RoomStatus.CLOSED.value, MeetingPhase.CLOSED.value, outcome.value, now, now, room_id),
        )
        room = get_room_row(conn, room_id)
        assert room is not None
        facts = build_facts_snapshot(conn, room)
        rendered_md = render_report_markdown(facts, host_notes)
        report_id = f"rpt-{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO reports(report_id, room_id, outcome, rendered_md, facts_json, host_notes_json, source_refs_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                room_id,
                outcome.value,
                rendered_md,
                json.dumps(facts, ensure_ascii=False),
                json.dumps(host_notes or {}, ensure_ascii=False),
                json.dumps((host_notes or {}).get("event_refs", []), ensure_ascii=False),
                now,
            ),
        )
        for p in get_active_participants(conn, room_id):
            conn.execute(
                """
                INSERT OR IGNORE INTO deliveries(report_id, participant_id, room_id, generated_at, display_status)
                VALUES (?, ?, ?, ?, 'GENERATED')
                """,
                (report_id, p["participant_id"], room_id, now),
            )
        # 释放该会议持有的写锁
        conn.execute("DELETE FROM workspace_locks WHERE room_id = ?", (room_id,))
        seq = append_event(
            conn,
            room_id=room_id,
            event_type="ROOM_CLOSED",
            actor="SYSTEM",
            content={"outcome": outcome.value, "reason": reason, "report_id": report_id},
            created_at=now,
            ref=report_id,
        )
        return seq

    def _enter_finalizing(
        self,
        conn: sqlite3.Connection,
        room_id: str,
        *,
        outcome: MeetingOutcome,
        reason: str,
    ) -> int:
        """进入 FINALIZING 阶段：冻结结果并派发主持席一次 REPORT 润色任务（60 秒超时由服务收尾）。"""
        now_dt = self.clock.now()
        now = now_dt.isoformat()
        deadline = (now_dt + timedelta(seconds=self.config.finalizing_timeout_seconds)).isoformat()
        conn.execute(
            "UPDATE tasks SET state = ? WHERE room_id = ? AND state IN (?, ?)",
            (TaskState.CANCELLED.value, room_id, TaskState.PENDING.value, TaskState.LEASED.value),
        )
        conn.execute(
            """
            UPDATE rooms
            SET status = ?, phase = ?, outcome = ?, stage_rev = stage_rev + 1,
                finalizing_deadline_at = ?, updated_at = ?, version = version + 1
            WHERE room_id = ?
            """,
            (
                RoomStatus.FINALIZING.value,
                MeetingPhase.FINALIZING.value,
                outcome.value,
                deadline,
                now,
                room_id,
            ),
        )
        room = get_room_row(conn, room_id)
        assert room is not None
        facts = build_facts_snapshot(conn, room)
        # 先落一份系统生成的草稿报告以便主持离线时面板也能立即可看
        report_id = f"rpt-{uuid.uuid4().hex[:10]}"
        rendered_md = render_report_markdown(facts, None)
        conn.execute(
            """
            INSERT INTO reports(report_id, room_id, outcome, rendered_md, facts_json, host_notes_json, source_refs_json, created_at)
            VALUES (?, ?, ?, ?, ?, '{}', '[]', ?)
            """,
            (report_id, room_id, outcome.value, rendered_md, json.dumps(facts, ensure_ascii=False), now),
        )
        self._create_task_row(
            conn,
            room_id=room_id,
            assignee=room["host_seat"],
            stage_rev=room["stage_rev"],
            kind=TaskKind.REPORT,
            prompt=(
                f"会议结论已判定为 {outcome.value}（{reason}）。"
                "请在 60 秒内提交 REPORT（summary, tradeoffs, risks, next_steps, event_refs）向用户汇报，"
                "禁止修改系统票数、结论判定或验证状态。"
            ),
            meta={"outcome": outcome.value, "draft_report_id": report_id},
        )
        return append_event(
            conn,
            room_id=room_id,
            event_type="FINALIZING_STARTED",
            actor="SYSTEM",
            content={"outcome": outcome.value, "reason": reason, "report_id": report_id},
            created_at=now,
            ref=report_id,
        )

    def _compute_active_elapsed(self, room: sqlite3.Row, now: datetime) -> float:
        elapsed = float(room["active_elapsed_sec"] or 0.0)
        if room["status"] in (RoomStatus.RUNNING.value, RoomStatus.FINALIZING.value):
            last_resumed = _parse_dt(room["last_resumed_at"])
            if last_resumed is not None and now > last_resumed:
                elapsed += (now - last_resumed).total_seconds()
        return elapsed

    def _check_and_enforce_deadlines(self, conn: sqlite3.Connection, room: sqlite3.Row) -> bool:
        """在写事务内检查绝对时限、活动预算、60秒 FINALIZING 超时与过期租约，返回是否有状态变化。"""
        if room["status"] == RoomStatus.CLOSED.value:
            return False
        now = self.clock.now()
        room_id = room["room_id"]
        abs_deadline = _parse_dt(room["absolute_deadline_at"])
        if abs_deadline and now >= abs_deadline:
            self._finalize_and_close(
                conn, room_id, outcome=MeetingOutcome.TIME_LIMIT, reason="达到 24 小时绝对时限。"
            )
            return True

        limits = json.loads(room["limits_json"] or "{}")
        budget_min = float(limits.get("active_budget_minutes", self.config.default_active_budget_minutes))
        if self._compute_active_elapsed(room, now) >= budget_min * 60.0:
            self._finalize_and_close(
                conn, room_id, outcome=MeetingOutcome.TIME_LIMIT, reason="达到活动时长预算上限。"
            )
            return True

        if room["status"] == RoomStatus.FINALIZING.value:
            fin_deadline = _parse_dt(room["finalizing_deadline_at"])
            if fin_deadline and now >= fin_deadline:
                outcome = MeetingOutcome(room["outcome"] or MeetingOutcome.STOPPED.value)
                self._finalize_and_close(
                    conn, room_id, outcome=outcome, reason="主持人 60 秒收尾超时，系统自动归档报告。"
                )
                return True

        # 过期租约处理
        leased = conn.execute(
            "SELECT * FROM tasks WHERE room_id = ? AND state = ?",
            (room_id, TaskState.LEASED.value),
        ).fetchall()
        changed = False
        for t in leased:
            exp = _parse_dt(t["expires_at"])
            if exp and now >= exp:
                # 若是代码写任务，租约过期置 UNKNOWN，禁止盲目重跑
                if t["kind"] in (TaskKind.IMPLEMENT.value, TaskKind.ADDRESS.value):
                    conn.execute(
                        "UPDATE tasks SET state = ?, unknown_reason = ? WHERE task_id = ?",
                        (TaskState.UNKNOWN.value, "写任务租约超时，需核对工作区后再恢复。", t["task_id"]),
                    )
                    conn.execute(
                        "UPDATE rooms SET status = ?, updated_at = ?, version = version + 1 WHERE room_id = ?",
                        (RoomStatus.NEEDS_USER.value, now.isoformat(), room_id),
                    )
                    append_event(
                        conn,
                        room_id=room_id,
                        event_type="LEASE_TIMEOUT_UNKNOWN",
                        actor="SYSTEM",
                        content={"task_id": t["task_id"], "seat": t["assignee"]},
                        created_at=now.isoformat(),
                    )
                else:
                    # 非写入任务退回 PENDING 等待重新领取
                    conn.execute(
                        "UPDATE tasks SET state = ?, lease_id = NULL, expires_at = NULL WHERE task_id = ?",
                        (TaskState.PENDING.value, t["task_id"]),
                    )
                    conn.execute(
                        "UPDATE participants SET state = ? WHERE room_id = ? AND seat = ? AND left_at IS NULL",
                        (ParticipantState.SUSPECT_OFFLINE.value, room_id, t["assignee"]),
                    )
                    append_event(
                        conn,
                        room_id=room_id,
                        event_type="TASK_LEASE_EXPIRED",
                        actor="SYSTEM",
                        content={"task_id": t["task_id"], "seat": t["assignee"]},
                        created_at=now.isoformat(),
                    )
                changed = True
        return changed

    async def recover_on_startup(self) -> list[str]:
        """服务启动时扫描非终态房间、过期租约与超时，返回发生恢复动作的 room_id。"""
        recovered: list[str] = []
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT * FROM rooms WHERE status != ?", (RoomStatus.CLOSED.value,)
            ).fetchall()
            for r in rows:
                if self._check_and_enforce_deadlines(conn, r):
                    recovered.append(r["room_id"])
            # 清理已关闭房间残留的写锁
            conn.execute(
                "DELETE FROM workspace_locks WHERE room_id IN (SELECT room_id FROM rooms WHERE status = ?)",
                (RoomStatus.CLOSED.value,),
            )
        for rid in recovered:
            await self.notifier.notify(rid)
        return recovered

    async def create_room(
        self,
        *,
        request_id: str,
        client_join_id: str,
        code: str,
        topic: str,
        mode: str = "discuss",
        template: str = "general",
        seats: list[dict[str, Any]] | None = None,
        self_seat: str = "A",
        start_policy: str = "all_ready",
        limits: dict[str, Any] | None = None,
        work_policy_ref: str | None = None,
        client_label: str = "",
    ) -> dict[str, Any]:
        req_body = {
            "client_join_id": client_join_id,
            "code": code,
            "topic": topic,
            "mode": mode,
            "template": template,
            "seats": seats,
            "self_seat": self_seat,
            "start_policy": start_policy,
            "limits": limits,
            "work_policy_ref": work_policy_ref,
        }
        seat_list = seats or [
            {"seat": "A", "role": "host"},
            {"seat": "B", "role": "reviewer"},
        ]
        if not (2 <= len(seat_list) <= 4):
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                "首版会议席位数必须在 2 至 4 席之间。",
                http_status=400,
            )
        seat_map = {s["seat"]: s.get("role", "member") for s in seat_list}
        if self_seat not in seat_map:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"self_seat {self_seat} 不在席位列表中。", http_status=400)

        scope = f"create:{client_join_id}"
        with self.db.write() as conn:
            cached = self._check_idempotency(conn, scope, request_id, req_body)
            if cached is not None:
                return cached

            existing = conn.execute(
                "SELECT room_id FROM rooms WHERE code = ? AND status != ?",
                (code, RoomStatus.CLOSED.value),
            ).fetchone()
            if existing is not None:
                raise MeetingError(
                    ErrorCode.ROOM_CODE_TAKEN,
                    f"会议短号 {code} 已被活动会议占用。",
                    recovery_action="请更换会议短号，或先结束既有会议。",
                    http_status=409,
                )

            now_dt = self.clock.now()
            now = now_dt.isoformat()
            room_id = str(uuid.uuid4())
            binding = generate_binding()
            participant_id = str(uuid.uuid4())
            abs_deadline = (now_dt + timedelta(hours=self.config.default_absolute_ttl_hours)).isoformat()
            limits_obj = {
                "active_budget_minutes": self.config.default_active_budget_minutes,
                "max_vote_rounds": self.config.max_vote_rounds,
                "max_review_rounds": self.config.max_review_rounds,
                **(limits or {}),
            }

            conn.execute(
                """
                INSERT INTO rooms(
                    room_id, code, topic, mode, template, start_policy, host_seat,
                    status, phase, limits_json, absolute_deadline_at, work_policy_ref,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    code,
                    topic,
                    MeetingMode(mode).value,
                    DiscussionTemplate(template).value,
                    StartPolicy(start_policy).value,
                    self_seat,
                    RoomStatus.LOBBY.value,
                    MeetingPhase.LOBBY.value,
                    json.dumps(limits_obj, ensure_ascii=False),
                    abs_deadline,
                    work_policy_ref,
                    now,
                    now,
                ),
            )
            for s in seat_list:
                conn.execute(
                    "INSERT INTO seats(room_id, seat, role, required) VALUES (?, ?, ?, ?)",
                    (room_id, s["seat"], s.get("role", "member"), 1 if s.get("required", True) else 0),
                )
            conn.execute(
                """
                INSERT INTO participants(
                    participant_id, room_id, seat, binding_hash, generation,
                    client_join_id, client_label, state, last_seen
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    participant_id,
                    room_id,
                    self_seat,
                    hash_secret(binding),
                    client_join_id,
                    client_label,
                    ParticipantState.REGISTERED.value,
                    now,
                ),
            )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="ROOM_CREATED",
                actor=self_seat,
                content={"code": code, "topic": topic, "mode": mode, "seats": seat_list},
                created_at=now,
            )
            missing = [s["seat"] for s in seat_list if s["seat"] != self_seat]
            resp = self._envelope(
                {
                    "room_id": room_id,
                    "code": code,
                    "topic": topic,
                    "mode": mode,
                    "seat": self_seat,
                    "role": seat_map[self_seat],
                    "participant_id": participant_id,
                    "binding": binding,
                    "status": RoomStatus.LOBBY.value,
                    "missing_seats": missing,
                    "next_step": "先调 meeting_ready，再循环调 meeting_next。",
                },
                room_version=1,
            )
            self._save_idempotency(conn, scope, request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, "create_room")
        return resp

    async def join_room(
        self,
        *,
        request_id: str,
        client_join_id: str,
        code: str,
        seat: str,
        client_label: str = "",
    ) -> dict[str, Any]:
        req_body = {"client_join_id": client_join_id, "code": code, "seat": seat}
        with self.db.write() as conn:
            room = conn.execute(
                "SELECT * FROM rooms WHERE code = ? AND status != ?",
                (code, RoomStatus.CLOSED.value),
            ).fetchone()
            if room is None:
                raise MeetingError(
                    ErrorCode.ROOM_NOT_FOUND,
                    f"未找到短号为 {code} 的活动会议。",
                    recovery_action="请核对会议短号或确认主持人已创建会议。",
                    http_status=404,
                )
            room_id = room["room_id"]
            scope = f"join:{room_id}:{client_join_id}"
            cached = self._check_idempotency(conn, scope, request_id, req_body)
            if cached is not None:
                return cached

            join_key = (room_id, client_join_id)
            existing_p = conn.execute(
                "SELECT * FROM participants WHERE room_id = ? AND client_join_id = ? AND left_at IS NULL",
                (room_id, client_join_id),
            ).fetchone()
            if existing_p is not None and join_key in self._join_response_cache:
                return self._join_response_cache[join_key]

            seat_row = conn.execute(
                "SELECT * FROM seats WHERE room_id = ? AND seat = ?", (room_id, seat)
            ).fetchone()
            if seat_row is None:
                raise MeetingError(
                    ErrorCode.ROOM_FULL,
                    f"席位 {seat} 不存在或本会无此空席。",
                    http_status=400,
                )
            occupied = conn.execute(
                "SELECT participant_id FROM participants WHERE room_id = ? AND seat = ? AND left_at IS NULL",
                (room_id, seat),
            ).fetchone()
            if occupied is not None:
                raise MeetingError(
                    ErrorCode.SEAT_TAKEN,
                    f"席位 {seat} 已被其他会话占用。",
                    recovery_action="请确认其他席位或由用户在管理面板换席。",
                    http_status=409,
                )

            now = self.clock.now().isoformat()
            binding = generate_binding()
            participant_id = str(uuid.uuid4())
            max_gen = conn.execute(
                "SELECT COALESCE(MAX(generation), 0) AS g FROM participants WHERE room_id = ? AND seat = ?",
                (room_id, seat),
            ).fetchone()["g"]
            conn.execute(
                """
                INSERT INTO participants(
                    participant_id, room_id, seat, binding_hash, generation,
                    client_join_id, client_label, state, last_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    participant_id,
                    room_id,
                    seat,
                    hash_secret(binding),
                    int(max_gen) + 1,
                    client_join_id,
                    client_label,
                    ParticipantState.REGISTERED.value,
                    now,
                ),
            )
            conn.execute(
                "UPDATE rooms SET version = version + 1, updated_at = ? WHERE room_id = ?",
                (now, room_id),
            )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="SEAT_JOINED",
                actor=seat,
                content={"seat": seat, "role": seat_row["role"]},
                created_at=now,
            )
            active_seats = {p["seat"] for p in get_active_participants(conn, room_id)}
            all_seats = [s["seat"] for s in get_seats(conn, room_id)]
            missing = [s for s in all_seats if s not in active_seats]
            new_ver = int(room["version"]) + 1
            resp = self._envelope(
                {
                    "room_id": room_id,
                    "code": code,
                    "topic": room["topic"],
                    "mode": room["mode"],
                    "seat": seat,
                    "role": seat_row["role"],
                    "participant_id": participant_id,
                    "binding": binding,
                    "status": room["status"],
                    "missing_seats": missing,
                    "next_step": "先调 meeting_ready，再循环调 meeting_next。",
                },
                room_version=new_ver,
            )
            self._join_response_cache[join_key] = resp
            self._save_idempotency(conn, scope, request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, "join_room")
        return resp

    def _start_meeting_in_tx(self, conn: sqlite3.Connection, room: sqlite3.Row) -> int:
        """在事务内从 LOBBY 启动会议并生成首阶段任务。"""
        now = self.clock.now().isoformat()
        room_id = room["room_id"]
        new_stage = int(room["stage_rev"]) + 1
        mode = MeetingMode(room["mode"])
        if mode in (MeetingMode.DISCUSS, MeetingMode.PIPELINE):
            phase = MeetingPhase.DRAFT
            conn.execute(
                """
                UPDATE rooms
                SET status = ?, phase = ?, stage_rev = ?, round_num = 1,
                    last_resumed_at = ?, updated_at = ?, version = version + 1
                WHERE room_id = ?
                """,
                (RoomStatus.RUNNING.value, phase.value, new_stage, now, now, room_id),
            )
            for s in get_seats(conn, room_id):
                self._create_task_row(
                    conn,
                    room_id=room_id,
                    assignee=s["seat"],
                    stage_rev=new_stage,
                    kind=TaskKind.DRAFT,
                    prompt=(
                        f"独立提案阶段：请围绕议题「{room['topic']}」独立提交 DRAFT。"
                        "揭晓前不可查看他人提案。"
                    ),
                    meta={"topic_rev": room["topic_rev"], "template": room["template"]},
                )
        else:
            phase = MeetingPhase.PREPARE
            conn.execute(
                """
                UPDATE rooms
                SET status = ?, phase = ?, stage_rev = ?, round_num = 1,
                    last_resumed_at = ?, updated_at = ?, version = version + 1
                WHERE room_id = ?
                """,
                (RoomStatus.RUNNING.value, phase.value, new_stage, now, now, room_id),
            )
        return append_event(
            conn,
            room_id=room_id,
            event_type="MEETING_STARTED",
            actor="SYSTEM",
            content={"phase": phase.value, "mode": mode.value},
            created_at=now,
        )

    async def ready(
        self,
        *,
        room_id: str,
        binding: str,
        request_id: str,
        topic_rev: int | None = None,
        roster_rev: int | None = None,
    ) -> dict[str, Any]:
        seq: int | None = None
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            req_body = {"room_id": room_id, "seat": p["seat"], "topic_rev": topic_rev, "roster_rev": roster_rev}
            cached = self._check_idempotency(conn, p["participant_id"], request_id, req_body)
            if cached is not None:
                return cached
            if room["status"] == RoomStatus.CLOSED.value:
                raise MeetingError(ErrorCode.ROOM_CLOSED, "会议已结束。", http_status=409)
            if topic_rev is not None and topic_rev != room["topic_rev"]:
                raise MeetingError(ErrorCode.STALE_STAGE, "议题版本已更新，请先查询最新状态后再就绪。", http_status=409)
            if roster_rev is not None and roster_rev != room["roster_rev"]:
                raise MeetingError(ErrorCode.STALE_STAGE, "成员名单已更新，请先查询最新状态后再就绪。", http_status=409)

            now = self.clock.now().isoformat()
            # 重置空等计数并更新就绪时间
            conn.execute(
                """
                UPDATE participants
                SET ready_at = COALESCE(ready_at, ?), state = ?, empty_waits = 0, last_seen = ?
                WHERE participant_id = ?
                """,
                (now, ParticipantState.READY.value, now, p["participant_id"]),
            )
            if p["ready_at"] is None:
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="SEAT_READY",
                    actor=p["seat"],
                    content={"seat": p["seat"]},
                    created_at=now,
                )

            seats = get_seats(conn, room_id)
            parts = {x["seat"]: x for x in get_active_participants(conn, room_id)}
            missing = [
                s["seat"]
                for s in seats
                if s["required"] and (s["seat"] not in parts or parts[s["seat"]]["ready_at"] is None)
            ]
            all_ready = len(missing) == 0
            if (
                room["status"] == RoomStatus.LOBBY.value
                and room["start_policy"] == StartPolicy.ALL_READY.value
                and all_ready
            ):
                seq = self._start_meeting_in_tx(conn, room)

            room = get_room_row(conn, room_id)
            assert room is not None
            resp = self._envelope(
                {
                    "room_id": room_id,
                    "seat": p["seat"],
                    "status": room["status"],
                    "phase": room["phase"],
                    "all_ready": all_ready,
                    "missing_seats": missing,
                },
                room_version=int(room["version"]),
            )
            self._save_idempotency(conn, p["participant_id"], request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, "ready")
        return resp

    async def control(
        self,
        *,
        room_id: str,
        binding: str,
        request_id: str,
        action: str,
        reason: str = "",
        seat: str | None = None,
        role: str = "member",
    ) -> dict[str, Any]:
        """主持席控制操作：start、pause、resume、invite（变更冻结成员/授权/终止须走管理接口）。"""
        seq: int | None = None
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            if p["seat"] != room["host_seat"]:
                raise MeetingError(ErrorCode.FORBIDDEN, "仅主持席位可执行 meeting_control。", http_status=403)
            req_body = {"action": action, "reason": reason, "seat": seat, "role": role}
            cached = self._check_idempotency(conn, p["participant_id"], request_id, req_body)
            if cached is not None:
                return cached

            now_dt = self.clock.now()
            now = now_dt.isoformat()
            if action == "start":
                if room["status"] != RoomStatus.LOBBY.value:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "会议已启动或已结束。", http_status=409)
                seats = get_seats(conn, room_id)
                parts = {x["seat"]: x for x in get_active_participants(conn, room_id)}
                missing = [
                    s["seat"]
                    for s in seats
                    if s["required"] and (s["seat"] not in parts or parts[s["seat"]]["ready_at"] is None)
                ]
                if missing:
                    raise MeetingError(
                        ErrorCode.NOT_READY,
                        f"尚有必需席位未就绪：{', '.join(missing)}",
                        recovery_action="请等待全部必需席位加入并就绪后再开始。",
                        http_status=409,
                    )
                seq = self._start_meeting_in_tx(conn, room)
            elif action == "pause":
                if room["status"] != RoomStatus.RUNNING.value:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "仅运行中的会议可暂停。", http_status=409)
                elapsed = self._compute_active_elapsed(room, now_dt)
                conn.execute(
                    """
                    UPDATE rooms
                    SET status = ?, active_elapsed_sec = ?, last_resumed_at = NULL,
                        stage_rev = stage_rev + 1, updated_at = ?, version = version + 1
                    WHERE room_id = ?
                    """,
                    (RoomStatus.PAUSED.value, elapsed, now, room_id),
                )
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="MEETING_PAUSED",
                    actor=p["seat"],
                    content={"reason": reason or "主持人暂停会议"},
                    created_at=now,
                )
            elif action == "resume":
                if room["status"] != RoomStatus.PAUSED.value:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "当前会议未处于暂停状态。", http_status=409)
                conn.execute(
                    """
                    UPDATE rooms
                    SET status = ?, last_resumed_at = ?, stage_rev = stage_rev + 1,
                        updated_at = ?, version = version + 1
                    WHERE room_id = ?
                    """,
                    (RoomStatus.RUNNING.value, now, now, room_id),
                )
                conn.execute(
                    "UPDATE tasks SET stage_rev = stage_rev + 1 WHERE room_id = ? AND state IN (?, ?)",
                    (room_id, TaskState.PENDING.value, TaskState.LEASED.value),
                )
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="MEETING_RESUMED",
                    actor=p["seat"],
                    content={"reason": reason or "主持人恢复会议"},
                    created_at=now,
                )
            elif action == "invite":
                if room["status"] != RoomStatus.LOBBY.value:
                    raise MeetingError(ErrorCode.FORBIDDEN, "仅候场阶段可新增候场席位。", http_status=403)
                if not seat:
                    raise MeetingError(ErrorCode.INVALID_PAYLOAD, "invite 需要指定 seat。", http_status=400)
                cnt = conn.execute("SELECT COUNT(*) FROM seats WHERE room_id = ?", (room_id,)).fetchone()[0]
                if cnt >= 4:
                    raise MeetingError(ErrorCode.ROOM_FULL, "会议席位已达上限（4 席）。", http_status=409)
                conn.execute(
                    "INSERT INTO seats(room_id, seat, role, required) VALUES (?, ?, ?, 1)",
                    (room_id, seat, role),
                )
                conn.execute(
                    "UPDATE rooms SET roster_rev = roster_rev + 1, updated_at = ?, version = version + 1 WHERE room_id = ?",
                    (now, room_id),
                )
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="SEAT_INVITED",
                    actor=p["seat"],
                    content={"seat": seat, "role": role},
                    created_at=now,
                )
            else:
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    f"不支持或需要管理权限的操作: {action}。授权、换席、裁决与终止请使用本机管理面板或 CLI。",
                    http_status=403,
                )

            room = get_room_row(conn, room_id)
            assert room is not None
            resp = self._envelope(
                {
                    "room_id": room_id,
                    "action": action,
                    "status": room["status"],
                    "phase": room["phase"],
                    "stage_rev": room["stage_rev"],
                },
                room_version=int(room["version"]),
            )
            self._save_idempotency(conn, p["participant_id"], request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, f"control:{action}")
        return resp

    async def status(self, *, room_id: str, binding: str) -> dict[str, Any]:
        with self.db.read() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            seats = get_seats(conn, room_id)
            parts = {x["seat"]: x for x in get_active_participants(conn, room_id)}
            now = self.clock.now()
            members = []
            missing = []
            for s in seats:
                seat_name = s["seat"]
                part = parts.get(seat_name)
                if part is None:
                    members.append({"seat": seat_name, "role": s["role"], "state": "UNJOINED"})
                    if s["required"]:
                        missing.append(seat_name)
                else:
                    st = part["state"]
                    last_seen = _parse_dt(part["last_seen"])
                    if st == ParticipantState.WAITING_MESSAGE.value and last_seen:
                        threshold = max(120, 3 * self.config.max_wait_seconds)
                        if (now - last_seen).total_seconds() > threshold:
                            st = ParticipantState.SUSPECT_OFFLINE.value
                    members.append(
                        {
                            "seat": seat_name,
                            "role": s["role"],
                            "state": st,
                            "last_seen": part["last_seen"],
                        }
                    )
                    if s["required"] and part["ready_at"] is None:
                        missing.append(seat_name)

            limits = json.loads(room["limits_json"] or "{}")
            budget_sec = float(limits.get("active_budget_minutes", self.config.default_active_budget_minutes)) * 60.0
            elapsed = self._compute_active_elapsed(room, now)
            return self._envelope(
                {
                    "room_id": room["room_id"],
                    "code": room["code"],
                    "topic": room["topic"],
                    "mode": room["mode"],
                    "status": room["status"],
                    "phase": room["phase"],
                    "topic_rev": room["topic_rev"],
                    "roster_rev": room["roster_rev"],
                    "stage_rev": room["stage_rev"],
                    "proposal_rev": room["proposal_rev"],
                    "review_rev": room["review_rev"],
                    "round_num": room["round_num"],
                    "outcome": room["outcome"],
                    "remaining_budget_sec": max(0, int(budget_sec - elapsed)),
                    "missing_seats": missing,
                    "members": members,
                    "recovery_hint": f"如需继续，请在原会话输入「继续 {room['code']} 会议」。",
                },
                room_version=int(room["version"]),
            )

    async def next_step(
        self,
        *,
        room_id: str,
        binding: str,
        wait_seconds: int | None = None,
        cursor: int | None = None,
    ) -> dict[str, Any]:
        for attempt in range(2):
            token = self.notifier.current_token(room_id)
            wait_s = self.config.default_wait_seconds
            with self.db.write() as conn:
                room, p = self._auth_participant(conn, room_id, binding)
                self._check_and_enforce_deadlines(conn, room)
                room = get_room_row(conn, room_id)
                assert room is not None
                if wait_seconds is None:
                    wait_s, _ = _compute_backoff(int(p["empty_waits"]), self.config.max_wait_seconds)
                else:
                    wait_s = max(1, min(int(wait_seconds), self.config.max_wait_seconds))
                now_dt = self.clock.now()
                now = now_dt.isoformat()
                conn.execute(
                    "UPDATE participants SET last_seen = ? WHERE participant_id = ?",
                    (now, p["participant_id"]),
                )

                if room["status"] == RoomStatus.CLOSED.value:
                    rpt = conn.execute(
                        "SELECT report_id, rendered_md FROM reports WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                        (room_id,),
                    ).fetchone()
                    full_md = rpt["rendered_md"] if rpt else ""
                    is_host = p["seat"] == room["host_seat"]
                    if is_host or len(full_md) <= 800:
                        delivered_md = full_md
                        truncated = False
                        inst = (
                            "已结束，report_md 为全文（勿重调 meeting_report）；汇报后调 meeting_ack_end 并停轮询。"
                            if is_host
                            else "已结束，确认结论后调 meeting_ack_end 并停轮询。"
                        )
                    else:
                        delivered_md = full_md[:800] + "\n\n...（已精简，全文调 meeting_report）"
                        truncated = True
                        inst = "已结束（摘要，全文调 meeting_report）；调 meeting_ack_end 后退出。"
                    return self._envelope(
                        {
                            "action": NextActionType.END.value,
                            "outcome": room["outcome"] or MeetingOutcome.STOPPED.value,
                            "report_id": rpt["report_id"] if rpt else None,
                            "report_md": delivered_md,
                            "report_truncated": truncated,
                            "instruction": inst,
                        },
                        room_version=int(room["version"]),
                    )

                if room["status"] in (RoomStatus.PAUSED.value, RoomStatus.NEEDS_USER.value):
                    return self._envelope(
                        {
                            "action": NextActionType.HOLD.value,
                            "reason": f"会议处于 {room['status']}，已停派发。",
                            "recovery_hint": f"恢复后输入「继续 {room['code']} 会议」。",
                        },
                        room_version=int(room["version"]),
                    )

                # 查找本席位当前有效任务（PENDING 或未过期 LEASED）
                task = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE room_id = ? AND assignee = ? AND stage_rev = ?
                      AND (state = ? OR (state = ? AND expires_at > ?))
                    ORDER BY created_at ASC LIMIT 1
                    """,
                    (
                        room_id,
                        p["seat"],
                        room["stage_rev"],
                        TaskState.PENDING.value,
                        TaskState.LEASED.value,
                        now,
                    ),
                ).fetchone()

                if task is not None:
                    lease_id = task["lease_id"]
                    if task["state"] == TaskState.PENDING.value:
                        lease_id = f"lease-{uuid.uuid4().hex[:10]}"
                        exp = (now_dt + timedelta(seconds=self.config.default_lease_seconds)).isoformat()
                        conn.execute(
                            "UPDATE tasks SET state = ?, lease_id = ?, expires_at = ? WHERE task_id = ?",
                            (TaskState.LEASED.value, lease_id, exp, task["task_id"]),
                        )
                    conn.execute(
                        "UPDATE participants SET state = ?, empty_waits = 0 WHERE participant_id = ?",
                        (ParticipantState.WORKING.value, p["participant_id"]),
                    )
                    effective_cursor = int(p["last_delivered_seq"] or 0) if cursor is None else int(cursor)
                    events = conn.execute(
                        """
                        SELECT seq, type, actor, content_json, created_at FROM events
                        WHERE room_id = ? AND visibility = 'PUBLIC' AND seq > ?
                        ORDER BY seq ASC LIMIT 50
                        """,
                        (room_id, effective_cursor),
                    ).fetchall()
                    ev_list: list[dict[str, Any]] = []
                    for e in events:
                        etype = e["type"]
                        if etype in _SKIP_NEXT_EVENT_TYPES:
                            continue
                        content_obj = json.loads(e["content_json"])
                        if e["actor"] == p["seat"] and etype in _FOLD_SELF_EVENT_TYPES:
                            if etype == "PROPOSAL_SYNTHESIZED" and isinstance(content_obj, dict):
                                content_obj = {
                                    "self_submitted": True,
                                    "proposal_rev": content_obj.get("proposal_rev"),
                                    "digest": content_obj.get("digest"),
                                    "open_issues": content_obj.get("open_issues", []),
                                }
                            else:
                                content_obj = {"self_submitted": True}
                        elif (
                            etype == "DRAFTS_REVEALED"
                            and isinstance(content_obj, dict)
                            and isinstance(content_obj.get("drafts"), dict)
                            and p["seat"] in content_obj["drafts"]
                        ):
                            drafts_copy = dict(content_obj["drafts"])
                            drafts_copy[p["seat"]] = {"self_draft_omitted": True}
                            content_obj = {**content_obj, "drafts": drafts_copy}
                        elif (
                            etype == "BALLOTS_REVEALED"
                            and isinstance(content_obj, dict)
                            and isinstance(content_obj.get("ballots"), list)
                        ):
                            # 折叠本人选票的长理由，保留表决 choice 与他人完整选票
                            ballots_folded = [
                                (
                                    {**{k: v for k, v in b.items() if k != "reason"}, "self_ballot_omitted": True}
                                    if isinstance(b, dict) and b.get("seat") == p["seat"]
                                    else b
                                )
                                for b in content_obj["ballots"]
                            ]
                            content_obj = {**content_obj, "ballots": ballots_folded}
                        ev_list.append(
                            {
                                "seq": e["seq"],
                                "type": etype,
                                "actor": e["actor"],
                                "content": content_obj,
                                "created_at": e["created_at"],
                            }
                        )
                    next_cur = int(events[-1]["seq"]) if events else effective_cursor
                    if next_cur > int(p["last_delivered_seq"] or 0):
                        conn.execute(
                            "UPDATE participants SET last_delivered_seq = ? WHERE participant_id = ?",
                            (next_cur, p["participant_id"]),
                        )
                    return self._envelope(
                        {
                            "action": NextActionType.TASK.value,
                            "task_id": task["task_id"],
                            "lease_id": lease_id,
                            "stage_rev": int(task["stage_rev"]),
                            "kind": task["kind"],
                            "prompt": task["prompt"],
                            "meta": json.loads(task["meta_json"] or "{}"),
                            "payload_template": get_payload_template(TaskKind(task["kind"]), room["template"]),
                            "events": ev_list,
                            "next_cursor": next_cur,
                            "constraints": "仅完成本任务，按 payload_template 调 meeting_submit，勿越权。",
                        },
                        room_version=int(room["version"]),
                    )

                if attempt == 0:
                    conn.execute(
                        "UPDATE participants SET state = ? WHERE participant_id = ?",
                        (ParticipantState.WAITING_MESSAGE.value, p["participant_id"]),
                    )

            if attempt == 0:
                changed = await self.notifier.wait_for_change(room_id, token, timeout=wait_s)
                if not changed:
                    break

        # 超时无任务：递增空等计数，超过上限则下发 HOLD
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            new_empty = int(p["empty_waits"]) + 1
            conn.execute(
                "UPDATE participants SET empty_waits = ? WHERE participant_id = ?",
                (new_empty, p["participant_id"]),
            )
            if new_empty >= self.config.max_empty_waits:
                return self._envelope(
                    {
                        "action": NextActionType.HOLD.value,
                        "reason": f"连续空等达上限（{new_empty}/{self.config.max_empty_waits}）。",
                        "recovery_hint": f"已停轮询，稍后输入「继续 {room['code']} 会议」。",
                    },
                    room_version=int(room["version"]),
                )
            next_wait_s, retry_ms = _compute_backoff(new_empty, self.config.max_wait_seconds)
            working_seats = [
                row["seat"]
                for row in conn.execute(
                    "SELECT seat FROM participants WHERE room_id = ? AND left_at IS NULL AND seat != ? AND (state = ? OR ready_at IS NULL) ORDER BY seat ASC",
                    (room_id, p["seat"], ParticipantState.WORKING.value),
                ).fetchall()
            ]
            wait_target_msg = (
                f"等 {','.join(working_seats)} 处理中，" if working_seats else "暂无任务，"
            )
            return self._envelope(
                {
                    "action": NextActionType.WAIT.value,
                    "retry_after_ms": retry_ms,
                    "recommended_wait_seconds": next_wait_s,
                    "empty_waits": new_empty,
                    "max_empty_waits": self.config.max_empty_waits,
                    "waiting_for": working_seats,
                    "hint": f"{wait_target_msg}继续调 meeting_next(wait_seconds={next_wait_s})，勿问用户。",
                },
                room_version=int(room["version"]),
            )

    async def renew(
        self,
        *,
        room_id: str,
        binding: str,
        request_id: str,
        task_id: str,
        lease_id: str,
        extend_seconds: int = 180,
    ) -> dict[str, Any]:
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            req_body = {"task_id": task_id, "lease_id": lease_id, "extend_seconds": extend_seconds}
            cached = self._check_idempotency(conn, p["participant_id"], request_id, req_body)
            if cached is not None:
                return cached
            if room["status"] == RoomStatus.CLOSED.value:
                raise MeetingError(ErrorCode.ROOM_CLOSED, "会议已结束。", http_status=409)
            task = conn.execute("SELECT * FROM tasks WHERE task_id = ? AND room_id = ?", (task_id, room_id)).fetchone()
            if task is None or task["assignee"] != p["seat"]:
                raise MeetingError(ErrorCode.FORBIDDEN, "任务不存在或不属于当前席位。", http_status=403)
            if task["state"] != TaskState.LEASED.value or task["lease_id"] != lease_id:
                raise MeetingError(ErrorCode.LEASE_EXPIRED, "任务租约无效或已过期。", http_status=409)

            ext = max(30, min(int(extend_seconds), self.config.default_lease_seconds))
            new_exp = (self.clock.now() + timedelta(seconds=ext)).isoformat()
            conn.execute("UPDATE tasks SET expires_at = ? WHERE task_id = ?", (new_exp, task_id))
            conn.execute(
                "UPDATE participants SET last_seen = ? WHERE participant_id = ?",
                (self.clock.now().isoformat(), p["participant_id"]),
            )
            resp = self._envelope(
                {"task_id": task_id, "lease_id": lease_id, "expires_at": new_exp},
                room_version=int(room["version"]),
            )
            self._save_idempotency(conn, p["participant_id"], request_id, req_body, resp, room_id=room_id)
            return resp

    async def submit(
        self,
        *,
        room_id: str,
        binding: str,
        request_id: str,
        task_id: str,
        lease_id: str,
        stage_rev: int,
        kind: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        seq: int | None = None
        with self.db.write() as conn:
            # 1. 先校验凭据（撤销凭据优先于读取历史回执）
            room, p = self._auth_participant(conn, room_id, binding)
            req_body = {
                "task_id": task_id,
                "lease_id": lease_id,
                "stage_rev": stage_rev,
                "kind": kind,
                "payload": payload,
            }
            # 2. 查幂等表（同键同参直接返回原回执，同键异参 REQUEST_CONFLICT）
            cached = self._check_idempotency(conn, p["participant_id"], request_id, req_body)
            if cached is not None:
                return cached

            self._check_and_enforce_deadlines(conn, room)
            room = get_room_row(conn, room_id)
            assert room is not None
            if room["status"] == RoomStatus.CLOSED.value:
                raise MeetingError(ErrorCode.ROOM_CLOSED, "会议已结束，不再接受提交。", http_status=409)
            if room["status"] in (RoomStatus.PAUSED.value, RoomStatus.NEEDS_USER.value):
                raise MeetingError(
                    ErrorCode.STALE_STAGE,
                    f"会议处于 {room['status']} 状态，拒绝迟到提交。",
                    http_status=409,
                )
            if stage_rev != int(room["stage_rev"]):
                raise MeetingError(ErrorCode.STALE_STAGE, "阶段版本已变更，请重新领取任务。", http_status=409)

            task = conn.execute("SELECT * FROM tasks WHERE task_id = ? AND room_id = ?", (task_id, room_id)).fetchone()
            if task is None or task["assignee"] != p["seat"]:
                raise MeetingError(ErrorCode.FORBIDDEN, "任务不存在或不属于当前席位。", http_status=403)
            if task["state"] == TaskState.COMPLETED.value:
                raise MeetingError(ErrorCode.REQUEST_CONFLICT, "该任务已完成，不能重复提交。", http_status=409)
            if task["state"] != TaskState.LEASED.value or task["lease_id"] != lease_id:
                raise MeetingError(ErrorCode.LEASE_EXPIRED, "任务租约已失效或未领取。", http_status=409)
            if task["kind"] != kind:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"任务类型不匹配，期望 {task['kind']}。", http_status=400)

            validated_payload = validate_task_payload(TaskKind(kind), payload, self.config.max_payload_bytes)
            now = self.clock.now().isoformat()
            receipt_id = f"rcpt-{uuid.uuid4().hex[:10]}"

            conn.execute("UPDATE tasks SET state = ? WHERE task_id = ?", (TaskState.COMPLETED.value, task_id))
            conn.execute(
                """
                INSERT INTO receipts(receipt_id, room_id, task_id, participant_id, result_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (receipt_id, room_id, task_id, p["participant_id"], json.dumps(validated_payload, ensure_ascii=False), now),
            )
            conn.execute(
                "UPDATE participants SET state = ?, last_seen = ? WHERE participant_id = ?",
                (ParticipantState.WAITING_MESSAGE.value, now, p["participant_id"]),
            )
            conn.execute(
                "UPDATE rooms SET version = version + 1, updated_at = ? WHERE room_id = ?",
                (now, room_id),
            )

            seq = self._advance_state_in_tx(conn, room, p, TaskKind(kind), validated_payload, now)
            room = get_room_row(conn, room_id)
            assert room is not None
            resp = self._envelope(
                {
                    "receipt_id": receipt_id,
                    "task_id": task_id,
                    "seq": seq,
                    "phase": room["phase"],
                    "status": room["status"],
                    "next_action": "继续调 meeting_next。",
                },
                room_version=int(room["version"]),
            )
            self._save_idempotency(conn, p["participant_id"], request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, f"submit:{kind}")
        # 代码审查模式自动推进：SNAPSHOT -> 自动采快照并派发 REVIEW；VERIFY -> 自动跑白名单检查
        auto_phase = resp["data"].get("phase")
        auto_status = resp["data"].get("status")
        if auto_status == RoomStatus.RUNNING.value and auto_phase == MeetingPhase.SNAPSHOT.value:
            await self.capture_snapshot_and_start_review(room_id=room_id)
            self._refresh_submit_resp(room_id, p["participant_id"], request_id, req_body, resp)
        elif auto_status == RoomStatus.RUNNING.value and auto_phase == MeetingPhase.VERIFY.value:
            with self.db.read() as conn:
                rm = get_room_row(conn, room_id)
                pol = self._load_room_policy_in_tx(conn, rm) if rm is not None else None
            if pol and (pol.get("required_checks") or []):
                await self.run_verification_checks(room_id=room_id)
                self._refresh_submit_resp(room_id, p["participant_id"], request_id, req_body, resp)
        return resp

    def _refresh_submit_resp(
        self,
        room_id: str,
        participant_id: str,
        request_id: str,
        req_body: dict[str, Any],
        resp: dict[str, Any],
    ) -> None:
        """在自动推进快照或验证后同步刷新提交回执与幂等缓存。"""
        with self.db.write() as conn:
            latest_room = get_room_row(conn, room_id)
            if latest_room is None:
                return
            resp["data"]["phase"] = latest_room["phase"]
            resp["data"]["status"] = latest_room["status"]
            resp["room_version"] = int(latest_room["version"])
            self._save_idempotency(conn, participant_id, request_id, req_body, resp, room_id=room_id)

    def _advance_state_in_tx(
        self,
        conn: sqlite3.Connection,
        room: sqlite3.Row,
        participant: sqlite3.Row,
        kind: TaskKind,
        payload: dict[str, Any],
        now: str,
    ) -> int:
        """在事务内保存业务对象并评估阶段屏障推进。"""
        room_id = room["room_id"]
        seat = participant["seat"]

        if kind == TaskKind.REPORT:
            event_refs = payload.get("event_refs") or []
            if event_refs:
                existing_seqs = {
                    r["seq"]
                    for r in conn.execute(
                        "SELECT seq FROM events WHERE room_id = ? AND visibility = 'PUBLIC'", (room_id,)
                    ).fetchall()
                }
                for ref in event_refs:
                    if ref not in existing_seqs:
                        raise MeetingError(
                            ErrorCode.INVALID_PAYLOAD,
                            f"报告引用的公开事件编号 #{ref} 不存在。",
                            http_status=400,
                        )
            outcome = MeetingOutcome(room["outcome"] or MeetingOutcome.CONSENSUS.value)
            return self._finalize_and_close(
                conn,
                room_id,
                outcome=outcome,
                reason="主持人已提交最终报告。",
                host_notes=payload,
            )

        if kind in (
            TaskKind.DRAFT,
            TaskKind.CRITIQUE,
            TaskKind.RESPOND,
            TaskKind.RESOLVE,
            TaskKind.SYNTHESIZE,
            TaskKind.VOTE,
        ):
            return advance_discussion_in_tx(self, conn, room, seat, kind, payload, now)

        if kind in (TaskKind.IMPLEMENT, TaskKind.ADDRESS, TaskKind.REVIEW, TaskKind.ARBITRATE):
            policy = self._load_room_policy_in_tx(conn, room)
            return advance_review_in_tx(self, conn, room, seat, kind, payload, now, policy)

        return append_event(
            conn,
            room_id=room_id,
            event_type=f"TASK_{kind.value}",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content=payload,
            created_at=now,
        )

    async def post_message(
        self,
        *,
        room_id: str,
        binding: str,
        request_id: str,
        text: str,
        target_seat: str | None = None,
        reply_to: int | None = None,
    ) -> dict[str, Any]:
        seq: int | None = None
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            req_body = {"text": text, "target_seat": target_seat, "reply_to": reply_to}
            cached = self._check_idempotency(conn, p["participant_id"], request_id, req_body)
            if cached is not None:
                return cached
            if room["status"] == RoomStatus.CLOSED.value:
                raise MeetingError(ErrorCode.ROOM_CLOSED, "会议已结束。", http_status=409)
            if room["phase"] == MeetingPhase.DRAFT.value:
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    "独立提案阶段禁止自由广播消息，请通过 DRAFT 提交独立方案。",
                    http_status=403,
                )
            now = self.clock.now().isoformat()
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="MEMBER_MESSAGE",
                actor=p["seat"],
                visibility=EventVisibility.PUBLIC.value,
                target_seat=target_seat,
                reply_to=reply_to,
                content={"text": text},
                created_at=now,
            )
            conn.execute(
                "UPDATE participants SET last_seen = ? WHERE participant_id = ?",
                (now, p["participant_id"]),
            )
            resp = self._envelope({"seq": seq, "room_id": room_id}, room_version=int(room["version"]))
            self._save_idempotency(conn, p["participant_id"], request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, "message")
        return resp

    async def history(
        self,
        *,
        room_id: str,
        binding: str,
        after_seq: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        lim = max(1, min(int(limit), 100))
        with self.db.read() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            rows = conn.execute(
                """
                SELECT seq, type, actor, target_seat, reply_to, content_json, ref, created_at
                FROM events
                WHERE room_id = ? AND seq > ? AND (visibility = 'PUBLIC' OR actor = ?)
                ORDER BY seq ASC LIMIT ?
                """,
                (room_id, after_seq, p["seat"], lim),
            ).fetchall()
            items = [
                {
                    "seq": r["seq"],
                    "type": r["type"],
                    "actor": r["actor"],
                    "target_seat": r["target_seat"],
                    "reply_to": r["reply_to"],
                    "content": json.loads(r["content_json"]),
                    "ref": r["ref"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
            next_cursor = items[-1]["seq"] if items else after_seq
            return self._envelope(
                {"events": items, "next_cursor": next_cursor},
                room_version=int(room["version"]),
            )

    async def get_report(
        self,
        *,
        room_id: str,
        binding: str,
        report_id: str | None = None,
        include_facts: bool = False,
    ) -> dict[str, Any]:
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            if report_id:
                rpt = conn.execute(
                    "SELECT * FROM reports WHERE room_id = ? AND report_id = ?", (room_id, report_id)
                ).fetchone()
            else:
                rpt = conn.execute(
                    "SELECT * FROM reports WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", (room_id,)
                ).fetchone()
            if rpt is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "当前尚未生成报告。", http_status=404)
            now = self.clock.now().isoformat()
            conn.execute(
                "UPDATE deliveries SET claimed_at = COALESCE(claimed_at, ?), display_status = CASE WHEN display_status = 'GENERATED' THEN 'CLAIMED' ELSE display_status END WHERE report_id = ? AND participant_id = ?",
                (now, rpt["report_id"], p["participant_id"]),
            )
            data: dict[str, Any] = {
                "report_id": rpt["report_id"],
                "outcome": rpt["outcome"],
                "rendered_md": rpt["rendered_md"],
                "created_at": rpt["created_at"],
            }
            if include_facts:
                data["facts"] = json.loads(rpt["facts_json"])
            return self._envelope(data, room_version=int(room["version"]))

    async def leave(
        self,
        *,
        room_id: str,
        binding: str,
        request_id: str,
        reason: str = "",
    ) -> dict[str, Any]:
        seq: int | None = None
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            req_body = {"reason": reason}
            cached = self._check_idempotency(conn, p["participant_id"], request_id, req_body)
            if cached is not None:
                return cached
            now_dt = self.clock.now()
            now = now_dt.isoformat()
            conn.execute(
                "UPDATE participants SET left_at = ?, state = ? WHERE participant_id = ?",
                (now, ParticipantState.LEFT.value, p["participant_id"]),
            )
            seat_row = conn.execute(
                "SELECT required FROM seats WHERE room_id = ? AND seat = ?", (room_id, p["seat"])
            ).fetchone()
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="SEAT_LEFT",
                actor=p["seat"],
                content={"seat": p["seat"], "reason": reason},
                created_at=now,
            )
            # 非终态关键席离开触发 PAUSED
            if (
                seat_row
                and seat_row["required"]
                and room["status"] in (RoomStatus.RUNNING.value, RoomStatus.LOBBY.value)
            ):
                elapsed = self._compute_active_elapsed(room, now_dt)
                conn.execute(
                    """
                    UPDATE rooms
                    SET status = ?, active_elapsed_sec = ?, last_resumed_at = NULL,
                        stage_rev = stage_rev + 1, updated_at = ?, version = version + 1
                    WHERE room_id = ?
                    """,
                    (RoomStatus.PAUSED.value, elapsed, now, room_id),
                )
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="MEETING_PAUSED",
                    actor="SYSTEM",
                    content={"reason": f"关键席位 {p['seat']} 已离开，会议暂停等待换席或恢复。"},
                    created_at=now,
                )
            room = get_room_row(conn, room_id)
            assert room is not None
            resp = self._envelope(
                {"room_id": room_id, "seat": p["seat"], "left": True, "status": room["status"]},
                room_version=int(room["version"]),
            )
            self._save_idempotency(conn, p["participant_id"], request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, "leave")
        return resp

    async def ack_end(
        self,
        *,
        room_id: str,
        binding: str,
        request_id: str,
        report_id: str | None = None,
        display_status: str = "displayed",
    ) -> dict[str, Any]:
        seq: int | None = None
        with self.db.write() as conn:
            room, p = self._auth_participant(conn, room_id, binding)
            req_body = {"report_id": report_id, "display_status": display_status}
            cached = self._check_idempotency(conn, p["participant_id"], request_id, req_body)
            if cached is not None:
                return cached
            now = self.clock.now().isoformat()
            conn.execute(
                "UPDATE participants SET state = ?, last_seen = ? WHERE participant_id = ?",
                (ParticipantState.LEFT.value, now, p["participant_id"]),
            )
            if report_id:
                conn.execute(
                    "UPDATE deliveries SET ack_at = ?, display_status = ? WHERE report_id = ? AND participant_id = ?",
                    (now, display_status, report_id, p["participant_id"]),
                )
            else:
                conn.execute(
                    "UPDATE deliveries SET ack_at = ?, display_status = ? WHERE room_id = ? AND participant_id = ?",
                    (now, display_status, room_id, p["participant_id"]),
                )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="END_ACKED",
                actor=p["seat"],
                content={"display_status": display_status},
                created_at=now,
            )
            resp = self._envelope(
                {
                    "room_id": room_id,
                    "seat": p["seat"],
                    "acknowledged": True,
                    "stop_polling": True,
                },
                room_version=int(room["version"]),
            )
            self._save_idempotency(conn, p["participant_id"], request_id, req_body, resp, room_id=room_id)
        await self._after_commit(room_id, seq, "ack_end")
        return resp

    # ---------------- 管理端高权限操作（禁止 MCP 聊天直接调用） ----------------

    async def admin_replace_seat(
        self,
        *,
        room_id: str,
        seat: str,
        reason: str = "用户确认换席",
    ) -> dict[str, Any]:
        seq: int | None = None
        with self.db.write() as conn:
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            if room["status"] == RoomStatus.CLOSED.value:
                raise MeetingError(ErrorCode.ROOM_CLOSED, "已结束会议不可换席。", http_status=409)
            now_dt = self.clock.now()
            now = now_dt.isoformat()
            # 撤销旧身份并使未完成投票失效
            conn.execute(
                "UPDATE participants SET left_at = ?, state = ? WHERE room_id = ? AND seat = ? AND left_at IS NULL",
                (now, ParticipantState.LEFT.value, room_id, seat),
            )
            conn.execute(
                "UPDATE tasks SET state = ? WHERE room_id = ? AND assignee = ? AND state IN (?, ?)",
                (TaskState.CANCELLED.value, room_id, seat, TaskState.PENDING.value, TaskState.LEASED.value),
            )
            elapsed = self._compute_active_elapsed(room, now_dt)
            conn.execute(
                """
                UPDATE rooms
                SET status = ?, roster_rev = roster_rev + 1, stage_rev = stage_rev + 1,
                    active_elapsed_sec = ?, last_resumed_at = NULL, updated_at = ?, version = version + 1
                WHERE room_id = ?
                """,
                (RoomStatus.PAUSED.value, elapsed, now, room_id),
            )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="SEAT_REPLACED",
                actor="ADMIN",
                content={"seat": seat, "reason": reason},
                created_at=now,
            )
            room = get_room_row(conn, room_id)
            assert room is not None
            res = {
                "room_id": room_id,
                "seat": seat,
                "roster_rev": room["roster_rev"],
                "status": room["status"],
                "version": room["version"],
            }
        await self._after_commit(room_id, seq, "admin_replace_seat")
        return res

    async def admin_stop_room(self, *, room_id: str, reason: str = "用户终止会议") -> dict[str, Any]:
        seq: int | None = None
        with self.db.write() as conn:
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            if room["status"] == RoomStatus.CLOSED.value:
                return {"room_id": room_id, "status": RoomStatus.CLOSED.value, "outcome": room["outcome"]}
            seq = self._finalize_and_close(
                conn, room_id, outcome=MeetingOutcome.STOPPED, reason=reason
            )
            room = get_room_row(conn, room_id)
            assert room is not None
            res = {"room_id": room_id, "status": room["status"], "outcome": room["outcome"]}
        await self._after_commit(room_id, seq, "admin_stop_room")
        return res

    async def admin_note(self, *, room_id: str, text: str) -> dict[str, Any]:
        """用户普通插话：追加公开上下文，在下一任务显示，不使旧票失效。"""
        with self.db.write() as conn:
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            if room["status"] == RoomStatus.CLOSED.value:
                raise MeetingError(ErrorCode.ROOM_CLOSED, "会议已结束。", http_status=409)
            now = self.clock.now().isoformat()
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="USER_NOTE",
                actor="USER",
                visibility=EventVisibility.PUBLIC.value,
                content={"text": text},
                created_at=now,
            )
            conn.execute("UPDATE rooms SET updated_at = ?, version = version + 1 WHERE room_id = ?", (now, room_id))
            room = get_room_row(conn, room_id)
            assert room is not None
            res = {"room_id": room_id, "seq": seq, "topic_rev": room["topic_rev"], "version": room["version"]}
        await self._after_commit(room_id, seq, "admin_note")
        return res

    async def admin_revise_topic(self, *, room_id: str, new_topic: str, reason: str = "") -> dict[str, Any]:
        """用户修订议题/约束：topic_rev 加一，旧表决和受影响授权失效，回到 DRAFT。"""
        with self.db.write() as conn:
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            if room["status"] == RoomStatus.CLOSED.value:
                raise MeetingError(ErrorCode.ROOM_CLOSED, "会议已结束。", http_status=409)
            now = self.clock.now().isoformat()
            new_topic_rev = int(room["topic_rev"]) + 1
            new_stage = int(room["stage_rev"]) + 1
            conn.execute(
                "UPDATE tasks SET state = ? WHERE room_id = ? AND state IN (?, ?)",
                (TaskState.CANCELLED.value, room_id, TaskState.PENDING.value, TaskState.LEASED.value),
            )
            conn.execute(
                "UPDATE authorizations SET active = 0 WHERE room_id = ?",
                (room_id,),
            )
            conn.execute(
                """
                UPDATE rooms
                SET topic = ?, topic_rev = ?, stage_rev = ?, phase = ?,
                    vote_round = 0, stagnation_count = 0, last_progress_fingerprint = '',
                    updated_at = ?, version = version + 1
                WHERE room_id = ?
                """,
                (new_topic, new_topic_rev, new_stage, MeetingPhase.DRAFT.value, now, room_id),
            )
            if room["status"] == RoomStatus.RUNNING.value:
                for s in get_seats(conn, room_id):
                    self._create_task_row(
                        conn,
                        room_id=room_id,
                        assignee=s["seat"],
                        stage_rev=new_stage,
                        kind=TaskKind.DRAFT,
                        prompt=f"议题已修订为「{new_topic}」（topic_rev={new_topic_rev}），请重新独立提交 DRAFT。",
                        meta={"topic_rev": new_topic_rev},
                    )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="TOPIC_REVISED",
                actor="USER",
                visibility=EventVisibility.PUBLIC.value,
                content={"topic": new_topic, "topic_rev": new_topic_rev, "reason": reason},
                created_at=now,
            )
            room = get_room_row(conn, room_id)
            assert room is not None
            res = {
                "room_id": room_id,
                "topic_rev": new_topic_rev,
                "stage_rev": new_stage,
                "version": room["version"],
            }
        await self._after_commit(room_id, seq, "admin_revise_topic")
        return res

    # ---------------- 项目策略、授权、写锁、快照与验证闭环 ----------------

    def _load_room_policy_in_tx(self, conn: sqlite3.Connection, room: sqlite3.Row) -> dict[str, Any]:
        ref = room["work_policy_ref"]
        if not ref:
            return {}
        row = conn.execute("SELECT config_json FROM policies WHERE policy_id = ?", (ref,)).fetchone()
        if row is None:
            return {}
        return json.loads(row["config_json"])

    def upsert_policy(self, policy_id: str, config: dict[str, Any]) -> dict[str, Any]:
        dev = config.get("developer_seat", "A")
        revs = config.get("reviewer_seats") or []
        if dev in revs:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                "角色分离校验失败：developer_seat 不能同时担任 reviewer_seats。",
                http_status=400,
            )
        arb = config.get("arbiter_seat")
        if arb and (arb == dev or arb in revs):
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                "角色分离校验失败：arbiter_seat 必须独立于开发者与审查者。",
                http_status=400,
            )
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO policies(policy_id, config_json, version, updated_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(policy_id) DO UPDATE SET
                    config_json = excluded.config_json,
                    version = policies.version + 1,
                    updated_at = excluded.updated_at
                """,
                (policy_id, json.dumps(config, ensure_ascii=False), now),
            )
            row = conn.execute("SELECT * FROM policies WHERE policy_id = ?", (policy_id,)).fetchone()
            assert row is not None
            return {"policy_id": policy_id, "version": row["version"], "config": config}

    def list_policies(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT policy_id, config_json, version, updated_at FROM policies ORDER BY policy_id").fetchall()
            return [
                {"policy_id": r["policy_id"], "version": r["version"], "config": json.loads(r["config_json"]), "updated_at": r["updated_at"]}
                for r in rows
            ]

    def delete_policy(self, policy_id: str) -> dict[str, Any]:
        """删除未绑定到进行中会议的项目策略。"""
        with self.db.write() as conn:
            existing = conn.execute("SELECT policy_id FROM policies WHERE policy_id = ?", (policy_id,)).fetchone()
            if existing is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, f"策略 {policy_id} 不存在。", http_status=404)
            in_use = conn.execute(
                "SELECT code FROM rooms WHERE work_policy_ref = ? AND status != ?",
                (policy_id, RoomStatus.CLOSED.value),
            ).fetchone()
            if in_use is not None:
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    f"策略 {policy_id} 正被进行中的会议 #{in_use['code']} 使用，无法删除。",
                    http_status=409,
                )
            conn.execute("DELETE FROM policies WHERE policy_id = ?", (policy_id,))
        return {"deleted": True, "policy_id": policy_id}

    def _acquire_write_lock_in_tx(
        self, conn: sqlite3.Connection, room_id: str, canonical_root: str, holder_seat: str, now: str
    ) -> None:
        existing = conn.execute(
            "SELECT room_id, holder_seat FROM workspace_locks WHERE canonical_root = ?",
            (canonical_root,),
        ).fetchone()
        if existing is not None and existing["room_id"] != room_id:
            raise MeetingError(
                ErrorCode.WORKSPACE_BUSY,
                f"工作目录 {canonical_root} 正被另一场会议 ({existing['room_id']}) 持有写锁。",
                recovery_action="请等待另一场写入会议结束或释放写锁后再试。",
                http_status=409,
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO workspace_locks(canonical_root, room_id, holder_seat, acquired_at)
            VALUES (?, ?, ?, ?)
            """,
            (canonical_root, room_id, holder_seat, now),
        )

    async def admin_authorize(
        self,
        *,
        room_id: str,
        work_policy_ref: str,
        granted_by: str = "USER",
        enter_implement_now: bool = False,
    ) -> dict[str, Any]:
        """用户批准项目写入范围与验证配置，绑定到当前版本并获取单写者目录锁。"""
        with self.db.write() as conn:
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            prow = conn.execute("SELECT config_json FROM policies WHERE policy_id = ?", (work_policy_ref,)).fetchone()
            if prow is None:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"未找到项目策略 {work_policy_ref}。", http_status=400)
            policy = json.loads(prow["config_json"])
            root = str(canonicalize_root(policy["project_root"]))
            dev_seat = policy.get("developer_seat", room["host_seat"])
            now = self.clock.now().isoformat()

            self._acquire_write_lock_in_tx(conn, room_id, root, dev_seat, now)
            auth_id = f"auth-{uuid.uuid4().hex[:10]}"
            conn.execute("UPDATE authorizations SET active = 0 WHERE room_id = ?", (room_id,))
            conn.execute(
                """
                INSERT INTO authorizations(
                    auth_id, room_id, topic_rev, proposal_rev, work_policy_ref,
                    canonical_root, allowed_paths_json, required_checks_json, granted_by, active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    auth_id,
                    room_id,
                    room["topic_rev"],
                    room["proposal_rev"],
                    work_policy_ref,
                    root,
                    json.dumps(policy.get("allowed_paths", []), ensure_ascii=False),
                    json.dumps(policy.get("required_checks", []), ensure_ascii=False),
                    granted_by,
                    now,
                ),
            )
            conn.execute(
                "UPDATE rooms SET work_policy_ref = ?, updated_at = ?, version = version + 1 WHERE room_id = ?",
                (work_policy_ref, now, room_id),
            )
            if enter_implement_now and room["status"] in (RoomStatus.RUNNING.value, RoomStatus.NEEDS_USER.value):
                new_stage = int(room["stage_rev"]) + 1
                conn.execute(
                    "UPDATE rooms SET status = ?, phase = ?, stage_rev = ?, last_resumed_at = COALESCE(last_resumed_at, ?) WHERE room_id = ?",
                    (RoomStatus.RUNNING.value, MeetingPhase.IMPLEMENT.value, new_stage, now, room_id),
                )
                self._create_task_row(
                    conn,
                    room_id=room_id,
                    assignee=dev_seat,
                    stage_rev=new_stage,
                    kind=TaskKind.IMPLEMENT,
                    prompt=f"已获得写入授权（范围：{policy.get('allowed_paths', [])}），请实施代码修改并提交 IMPLEMENT。",
                    meta={"work_policy_ref": work_policy_ref, "allowed_paths": policy.get("allowed_paths", [])},
                )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="WRITE_AUTHORIZED",
                actor=granted_by,
                content={"auth_id": auth_id, "work_policy_ref": work_policy_ref, "canonical_root": root},
                created_at=now,
            )
            res = {"auth_id": auth_id, "room_id": room_id, "canonical_root": root, "work_policy_ref": work_policy_ref}
        await self._after_commit(room_id, seq, "admin_authorize")
        return res

    def _handle_pipeline_after_consensus(self, conn: sqlite3.Connection, room_id: str, now: str) -> int:
        """串行模式（pipeline）：共识后先落盘讨论报告，核对有效预授权后决定转入 IMPLEMENT 或 NEEDS_USER。"""
        room = get_room_row(conn, room_id)
        assert room is not None
        facts = build_facts_snapshot(conn, room)
        rendered_md = render_report_markdown(facts, None)
        rpt_id = f"rpt-disc-{uuid.uuid4().hex[:8]}"
        conn.execute(
            """
            INSERT INTO reports(report_id, room_id, outcome, rendered_md, facts_json, host_notes_json, source_refs_json, created_at)
            VALUES (?, ?, ?, ?, ?, '{}', '[]', ?)
            """,
            (rpt_id, room_id, MeetingOutcome.CONSENSUS.value, rendered_md, json.dumps(facts, ensure_ascii=False), now),
        )
        auth = conn.execute(
            """
            SELECT * FROM authorizations
            WHERE room_id = ? AND active = 1 AND topic_rev = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (room_id, room["topic_rev"]),
        ).fetchone()
        if auth is None:
            conn.execute(
                "UPDATE rooms SET status = ?, stage_rev = stage_rev + 1, updated_at = ? WHERE room_id = ?",
                (RoomStatus.NEEDS_USER.value, now, room_id),
            )
            return append_event(
                conn,
                room_id=room_id,
                event_type="PIPELINE_NEEDS_AUTHORIZATION",
                actor="SYSTEM",
                content={"reason": "讨论已达成共识，但缺少有效的写入范围预授权，等待用户批准。"},
                created_at=now,
            )

        policy = self._load_room_policy_in_tx(conn, room)
        dev_seat = policy.get("developer_seat", room["host_seat"])
        self._acquire_write_lock_in_tx(conn, room_id, auth["canonical_root"], dev_seat, now)
        new_stage = int(room["stage_rev"]) + 1
        conn.execute(
            "UPDATE rooms SET status = ?, phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
            (RoomStatus.RUNNING.value, MeetingPhase.IMPLEMENT.value, new_stage, now, room_id),
        )
        self._create_task_row(
            conn,
            room_id=room_id,
            assignee=dev_seat,
            stage_rev=new_stage,
            kind=TaskKind.IMPLEMENT,
            prompt="方案共识已落盘且预授权有效，请按约定范围实施开发并提交 IMPLEMENT。",
            meta={"work_policy_ref": auth["work_policy_ref"], "allowed_paths": policy.get("allowed_paths", [])},
        )
        return append_event(
            conn,
            room_id=room_id,
            event_type="PIPELINE_ENTERED_IMPLEMENT",
            actor="SYSTEM",
            content={"developer_seat": dev_seat, "work_policy_ref": auth["work_policy_ref"]},
            created_at=now,
        )

    async def capture_snapshot_and_start_review(
        self,
        *,
        room_id: str,
        baseline_commit: str | None = None,
    ) -> dict[str, Any]:
        """采集稳定代码快照并派发 REVIEW 任务给全部指定审查者。"""
        with self.db.write() as conn:
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            policy = self._load_room_policy_in_tx(conn, room)
            if not policy:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, "会议未关联项目策略。", http_status=400)
            readonly_dir = self.config.snapshots_dir / room_id
            snap = capture_stable_snapshot(
                policy["project_root"],
                baseline_commit=baseline_commit or policy.get("baseline"),
                allowed_paths=policy.get("allowed_paths", []),
                readonly_copy_dir=readonly_dir,
            )
            # 幂等保护：若已基于相同快照处于 REVIEW 且存在活跃 REVIEW 任务，直接返回避免重复派发
            latest_snap = conn.execute(
                "SELECT snapshot_id, scope_complete FROM snapshots WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (room_id,),
            ).fetchone()
            active_rev_cnt = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state IN (?, ?)",
                (room_id, room["stage_rev"], TaskKind.REVIEW.value, TaskState.PENDING.value, TaskState.LEASED.value),
            ).fetchone()[0]
            if (
                room["phase"] == MeetingPhase.REVIEW.value
                and active_rev_cnt > 0
                and latest_snap is not None
                and latest_snap["snapshot_id"] == snap.snapshot_id
                and bool(latest_snap["scope_complete"])
            ):
                return {
                    "snapshot_id": snap.snapshot_id,
                    "scope_complete": True,
                    "review_rev": int(room["review_rev"]),
                    "already_active": True,
                }
            now = self.clock.now().isoformat()
            conn.execute(
                """
                INSERT OR REPLACE INTO snapshots(
                    room_id, snapshot_id, baseline_commit, head_commit, scope_complete, manifest_json, unreadable_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    snap.snapshot_id,
                    snap.baseline_commit,
                    snap.head_commit,
                    1 if snap.scope_complete else 0,
                    json.dumps(snap.manifest, ensure_ascii=False),
                    json.dumps(snap.unreadable_or_blocked, ensure_ascii=False),
                    now,
                ),
            )
            if not snap.scope_complete:
                conn.execute(
                    "UPDATE rooms SET status = ?, updated_at = ?, version = version + 1 WHERE room_id = ?",
                    (RoomStatus.NEEDS_USER.value, now, room_id),
                )
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="SNAPSHOT_INCOMPLETE",
                    actor="SYSTEM",
                    content={"snapshot_id": snap.snapshot_id, "blocked": snap.unreadable_or_blocked},
                    created_at=now,
                )
                res = {"snapshot_id": snap.snapshot_id, "scope_complete": False, "blocked": snap.unreadable_or_blocked}
            else:
                new_stage = int(room["stage_rev"]) + 1
                new_rev = int(room["review_rev"]) + 1
                conn.execute(
                    "UPDATE rooms SET status = ?, phase = ?, stage_rev = ?, review_rev = ?, updated_at = ?, version = version + 1 WHERE room_id = ?",
                    (RoomStatus.RUNNING.value, MeetingPhase.REVIEW.value, new_stage, new_rev, now, room_id),
                )
                open_issues = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM issues WHERE room_id = ? AND issue_id LIKE 'F%' ORDER BY issue_id ASC",
                        (room_id,),
                    ).fetchall()
                ]
                for rev_seat in policy.get("reviewer_seats", []):
                    self._create_task_row(
                        conn,
                        room_id=room_id,
                        assignee=rev_seat,
                        stage_rev=new_stage,
                        kind=TaskKind.REVIEW,
                        prompt=f"请基于只读快照 {snap.snapshot_id[:12]}（review_rev={new_rev}）进行独立代码审查。",
                        meta={
                            "snapshot_id": snap.snapshot_id,
                            "review_rev": new_rev,
                            "baseline_commit": snap.baseline_commit,
                            "manifest": snap.manifest,
                            "open_issues": open_issues,
                            "readonly_copy": str(readonly_dir / snap.snapshot_id),
                        },
                    )
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="SNAPSHOT_CAPTURED",
                    actor="SYSTEM",
                    content={"snapshot_id": snap.snapshot_id, "review_rev": new_rev, "files": len(snap.manifest)},
                    created_at=now,
                )
                res = {"snapshot_id": snap.snapshot_id, "scope_complete": True, "review_rev": new_rev}
        await self._after_commit(room_id, seq, "capture_snapshot")
        return res

    async def run_verification_checks(self, *, room_id: str) -> dict[str, Any]:
        """运行策略中预配置的全部 required_checks，记录 VERIFIED 证据并重新评估 REVIEW_PASS。"""
        with self.db.read() as conn:
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            policy = self._load_room_policy_in_tx(conn, room)
            snap = conn.execute(
                "SELECT * FROM snapshots WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (room_id,),
            ).fetchone()
            if not policy or snap is None:
                raise MeetingError(ErrorCode.EVIDENCE_REQUIRED, "缺少项目策略或代码快照，无法执行验证。", http_status=409)

        req_checks = policy.get("required_checks") or []
        checks_cfg = policy.get("checks") or {}
        if not req_checks:
            raise MeetingError(ErrorCode.EVIDENCE_REQUIRED, "未配置 required_checks，不能标记验证通过。", http_status=409)

        outcomes = []
        for cid in req_checks:
            cfg = checks_cfg.get(cid)
            if not cfg:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"检查项 {cid} 未配置可执行参数。", http_status=400)
            started = self.clock.now().isoformat()
            out = run_whitelisted_check(
                project_root=policy["project_root"],
                check_id=cid,
                check_cfg=cfg,
                expected_snapshot_id=snap["snapshot_id"],
                baseline_commit=snap["baseline_commit"],
                allowed_paths=policy.get("allowed_paths", []),
            )
            finished = self.clock.now().isoformat()
            outcomes.append((started, finished, out))

        with self.db.write() as conn:
            room = get_room_row(conn, room_id)
            assert room is not None
            now = self.clock.now().isoformat()
            for started, finished, out in outcomes:
                conn.execute(
                    """
                    INSERT INTO checks(
                        check_run_id, room_id, snapshot_id, check_id, source, status,
                        exit_code, started_at, finished_at, summary_text, config_digest
                    ) VALUES (?, ?, ?, ?, 'VERIFIED', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"chk-{uuid.uuid4().hex[:10]}",
                        room_id,
                        out.snapshot_id,
                        out.check_id,
                        out.status.value,
                        out.exit_code,
                        started,
                        finished,
                        out.summary_text,
                        out.config_digest,
                    ),
                )
            # 再次核对工作区实时快照未在审批后发生漂移
            current = capture_stable_snapshot(
                policy["project_root"],
                baseline_commit=snap["baseline_commit"],
                allowed_paths=policy.get("allowed_paths", []),
            )
            passed, reasons = evaluate_review_pass(
                conn, room, policy, current_snapshot_id=current.snapshot_id
            )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="VERIFICATION_RECORDED",
                actor="SYSTEM",
                content={
                    "snapshot_id": snap["snapshot_id"],
                    "passed": passed,
                    "reasons": reasons,
                    "checks": [{"check_id": o.check_id, "status": o.status.value} for _, _, o in outcomes],
                },
                created_at=now,
            )
            if passed:
                if room["status"] not in (RoomStatus.FINALIZING.value, RoomStatus.CLOSED.value):
                    seq = self._enter_finalizing(
                        conn, room_id, outcome=MeetingOutcome.REVIEW_PASS, reason="全部必需验证通过且审查已批准。"
                    )
            elif any(o.status in (CheckResultStatus.FAIL, CheckResultStatus.SKIPPED, CheckResultStatus.STALE) for _, _, o in outcomes):
                # 验证失败或过期则回到 ADDRESS（若已有活跃 ADDRESS 任务则不重复创建）
                has_active_addr = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state IN (?, ?)",
                    (room_id, room["stage_rev"], TaskKind.ADDRESS.value, TaskState.PENDING.value, TaskState.LEASED.value),
                ).fetchone()[0]
                if room["phase"] != MeetingPhase.ADDRESS.value or has_active_addr == 0:
                    new_stage = int(room["stage_rev"]) + 1
                    dev_seat = policy.get("developer_seat", room["host_seat"])
                    conn.execute(
                        "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                        (MeetingPhase.ADDRESS.value, new_stage, now, room_id),
                    )
                    self._create_task_row(
                        conn,
                        room_id=room_id,
                        assignee=dev_seat,
                        stage_rev=new_stage,
                        kind=TaskKind.ADDRESS,
                        prompt=f"验证未通过（{'；'.join(reasons)}），请修复后重新提交。",
                        meta={"reasons": reasons},
                    )
            res = {
                "passed": passed,
                "reasons": reasons,
                "checks": [{"check_id": o.check_id, "status": o.status.value, "exit_code": o.exit_code} for _, _, o in outcomes],
            }
        await self._after_commit(room_id, seq, "run_checks")
        return res

    # ---------------- 管理面板专用只读视图与控制接口（严格隔离私有草案与 binding） ----------------

    def _derive_block_reason(
        self, conn: sqlite3.Connection, room: sqlite3.Row, seats: list[sqlite3.Row], parts: dict[str, sqlite3.Row]
    ) -> str:
        now = self.clock.now()
        st = room["status"]
        if st == RoomStatus.CLOSED.value:
            return f"已结束（{room['outcome'] or 'STOPPED'}）"
        if st == RoomStatus.LOBBY.value:
            missing = [s["seat"] for s in seats if s["seat"] not in parts]
            if missing:
                return f"等待 {'、'.join(missing)} 加入"
            unready = [s["seat"] for s in seats if s["seat"] in parts and parts[s["seat"]]["ready_at"] is None]
            if unready:
                return f"等待 {'、'.join(unready)} 确认就绪"
            return "全部就绪，等待主持人开始"
        if st == RoomStatus.NEEDS_USER.value:
            return "等待用户批准写入、仲裁或核对工作区"
        if st == RoomStatus.PAUSED.value:
            return "会议已暂停，等待恢复或换席"
        threshold = max(120, 3 * self.config.max_wait_seconds)
        for s in seats:
            p = parts.get(s["seat"])
            if p is not None and p["last_seen"]:
                ls = _parse_dt(p["last_seen"])
                if ls and (now - ls).total_seconds() > threshold:
                    return f"{s['seat']} 的工具调用已停止（最后活跃 {int((now - ls).total_seconds())} 秒前）"
        return f"进行中：{room['phase']}"

    def admin_list_rooms(self) -> list[dict[str, Any]]:
        now = self.clock.now()
        with self.db.read() as conn:
            rooms = conn.execute("SELECT * FROM rooms ORDER BY created_at DESC LIMIT 100").fetchall()
            out: list[dict[str, Any]] = []
            for r in rooms:
                rid = r["room_id"]
                seats = get_seats(conn, rid)
                parts = {x["seat"]: x for x in get_active_participants(conn, rid)}
                limits = json.loads(r["limits_json"] or "{}")
                budget_sec = float(limits.get("active_budget_minutes", self.config.default_active_budget_minutes)) * 60.0
                elapsed = self._compute_active_elapsed(r, now)
                out.append(
                    {
                        "room_id": rid,
                        "code": r["code"],
                        "topic": r["topic"],
                        "mode": r["mode"],
                        "template": r["template"],
                        "status": r["status"],
                        "phase": r["phase"],
                        "outcome": r["outcome"],
                        "version": r["version"],
                        "round_num": r["round_num"],
                        "vote_round": r["vote_round"],
                        "review_round": r["review_round"],
                        "remaining_budget_sec": max(0, int(budget_sec - elapsed)),
                        "block_reason": self._derive_block_reason(conn, r, seats, parts),
                        "updated_at": r["updated_at"],
                        "seats": [
                            {
                                "seat": s["seat"],
                                "role": s["role"],
                                "state": parts[s["seat"]]["state"] if s["seat"] in parts else "UNJOINED",
                            }
                            for s in seats
                        ],
                    }
                )
            return out

    def admin_get_room_detail(self, room_id: str) -> dict[str, Any]:
        now = self.clock.now()
        with self.db.read() as conn:
            r = get_room_row(conn, room_id)
            if r is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            seats = get_seats(conn, room_id)
            parts = {x["seat"]: x for x in get_active_participants(conn, room_id)}
            threshold = max(120, 3 * self.config.max_wait_seconds)
            member_details = []
            receipt_counts = {
                row["participant_id"]: int(row["cnt"])
                for row in conn.execute(
                    "SELECT participant_id, COUNT(*) AS cnt FROM receipts WHERE room_id = ? GROUP BY participant_id",
                    (room_id,),
                ).fetchall()
            }
            total_empty_waits = 0
            for s in seats:
                p = parts.get(s["seat"])
                if p is None:
                    member_details.append(
                        {
                            "seat": s["seat"],
                            "role": s["role"],
                            "state": "UNJOINED",
                            "empty_waits": 0,
                            "submissions_count": 0,
                            "offline_hint": "",
                        }
                    )
                else:
                    ls = _parse_dt(p["last_seen"])
                    idle_s = int((now - ls).total_seconds()) if ls else 0
                    st = p["state"]
                    hint = ""
                    if idle_s > threshold and r["status"] == RoomStatus.RUNNING.value:
                        st = ParticipantState.SUSPECT_OFFLINE.value
                        label = p["client_label"] or "IDE"
                        hint = f"{s['seat']} 最后一次请求在 {idle_s} 秒前。请在原 {label} 会话输入「继续 {r['code']} 会议」。如果该会话已关闭，请在这里确认换席。"
                    ew = int(p["empty_waits"] or 0)
                    total_empty_waits += ew
                    member_details.append(
                        {
                            "seat": s["seat"],
                            "role": s["role"],
                            "state": st,
                            "client_label": p["client_label"],
                            "last_seen": p["last_seen"],
                            "idle_seconds": idle_s,
                            "empty_waits": ew,
                            "submissions_count": receipt_counts.get(p["participant_id"], 0),
                            "offline_hint": hint,
                        }
                    )

            proposals = [
                {
                    "topic_rev": p["topic_rev"],
                    "proposal_rev": p["proposal_rev"],
                    "digest": p["digest"],
                    "body": json.loads(p["body_json"]),
                    "created_at": p["created_at"],
                }
                for p in conn.execute(
                    "SELECT * FROM proposals WHERE room_id = ? AND visibility = 'PUBLIC' ORDER BY topic_rev ASC, proposal_rev ASC",
                    (room_id,),
                ).fetchall()
            ]
            # 只返回已公开的表决记录；未公开阶段仅统计已投人数
            public_ballots = [
                {
                    "topic_rev": b["topic_rev"],
                    "proposal_rev": b["proposal_rev"],
                    "vote_round": b["vote_round"],
                    "seat": b["seat"],
                    "choice": b["choice"],
                    "reason": b["reason"],
                    "conditions": json.loads(b["conditions_json"]),
                }
                for b in conn.execute(
                    "SELECT * FROM ballots WHERE room_id = ? AND visibility = 'PUBLIC' ORDER BY vote_round ASC, seat ASC",
                    (room_id,),
                ).fetchall()
            ]
            issues = [
                dict(i)
                for i in conn.execute("SELECT * FROM issues WHERE room_id = ? ORDER BY issue_id ASC", (room_id,)).fetchall()
            ]
            checks = [
                dict(c)
                for c in conn.execute("SELECT * FROM checks WHERE room_id = ? ORDER BY started_at ASC", (room_id,)).fetchall()
            ]
            rpt = conn.execute(
                "SELECT report_id, outcome, rendered_md, created_at FROM reports WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (room_id,),
            ).fetchone()
            limits = json.loads(r["limits_json"] or "{}")
            budget_sec = float(limits.get("active_budget_minutes", self.config.default_active_budget_minutes)) * 60.0
            elapsed = self._compute_active_elapsed(r, now)
            latest_seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM events WHERE room_id = ? AND visibility = 'PUBLIC'", (room_id,)).fetchone()
            ev_count_row = conn.execute("SELECT COUNT(*) AS cnt FROM events WHERE room_id = ? AND visibility = 'PUBLIC'", (room_id,)).fetchone()
            tasks_total_row = conn.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE room_id = ?", (room_id,)).fetchone()
            tasks_done_row = conn.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE room_id = ? AND state = ?", (room_id, TaskState.COMPLETED.value)).fetchone()
            created_dt = _parse_dt(r["created_at"])
            end_dt = _parse_dt(r["closed_at"]) or now
            duration_sec = max(0, int((end_dt - created_dt).total_seconds())) if created_dt else 0
            return {
                "room_id": r["room_id"],
                "code": r["code"],
                "topic": r["topic"],
                "mode": r["mode"],
                "template": r["template"],
                "status": r["status"],
                "phase": r["phase"],
                "outcome": r["outcome"],
                "topic_rev": r["topic_rev"],
                "roster_rev": r["roster_rev"],
                "stage_rev": r["stage_rev"],
                "proposal_rev": r["proposal_rev"],
                "review_rev": r["review_rev"],
                "round_num": r["round_num"],
                "vote_round": r["vote_round"],
                "review_round": r["review_round"],
                "version": r["version"],
                "work_policy_ref": r["work_policy_ref"],
                "remaining_budget_sec": max(0, int(budget_sec - elapsed)),
                "block_reason": self._derive_block_reason(conn, r, seats, parts),
                "latest_seq": int(latest_seq_row["m"]),
                "members": member_details,
                "proposals": proposals,
                "ballots": public_ballots,
                "issues": issues,
                "checks": checks,
                "report": dict(rpt) if rpt else None,
                "stats": {
                    "created_at": r["created_at"],
                    "closed_at": r["closed_at"],
                    "duration_sec": duration_sec,
                    "public_events_count": int(ev_count_row["cnt"]),
                    "tasks_total": int(tasks_total_row["cnt"]),
                    "tasks_completed": int(tasks_done_row["cnt"]),
                    "total_empty_waits": total_empty_waits,
                },
            }

    def admin_get_events(self, room_id: str, after_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            if get_room_row(conn, room_id) is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            rows = conn.execute(
                """
                SELECT seq, type, actor, target_seat, reply_to, content_json, ref, created_at
                FROM events
                WHERE room_id = ? AND visibility = 'PUBLIC' AND seq > ?
                ORDER BY seq ASC LIMIT ?
                """,
                (room_id, after_seq, max(1, min(int(limit), 200))),
            ).fetchall()
            return [
                {
                    "seq": row["seq"],
                    "type": row["type"],
                    "actor": row["actor"],
                    "target_seat": row["target_seat"],
                    "reply_to": row["reply_to"],
                    "content": json.loads(row["content_json"]),
                    "ref": row["ref"],
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    def admin_get_report_md(self, room_id: str) -> str:
        with self.db.read() as conn:
            if get_room_row(conn, room_id) is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            rpt = conn.execute(
                "SELECT rendered_md FROM reports WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (room_id,),
            ).fetchone()
            if rpt is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "该会议尚未生成报告。", http_status=404)
            return rpt["rendered_md"]

    async def admin_create_room_wizard(
        self,
        *,
        code: str,
        topic: str,
        mode: str = "discuss",
        template: str = "general",
        seats: list[dict[str, Any]] | None = None,
        start_policy: str = "all_ready",
        work_policy_ref: str | None = None,
    ) -> dict[str, Any]:
        """从管理面板新建候场会议（不占用任何 AI 席位），生成逐席自然语言指令。"""
        seat_list = seats or [{"seat": "A", "role": "host"}, {"seat": "B", "role": "architect"}]
        if not (2 <= len(seat_list) <= 4):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "席位数必须在 2 至 4 席之间。", http_status=400)
        with self.db.write() as conn:
            existing = conn.execute(
                "SELECT room_id FROM rooms WHERE code = ? AND status != ?", (code, RoomStatus.CLOSED.value)
            ).fetchone()
            if existing is not None:
                raise MeetingError(ErrorCode.ROOM_CODE_TAKEN, f"会议短号 {code} 已被占用。", http_status=409)
            now_dt = self.clock.now()
            now = now_dt.isoformat()
            room_id = str(uuid.uuid4())
            abs_deadline = (now_dt + timedelta(hours=self.config.default_absolute_ttl_hours)).isoformat()
            limits_obj = {
                "active_budget_minutes": self.config.default_active_budget_minutes,
                "max_vote_rounds": self.config.max_vote_rounds,
                "max_review_rounds": self.config.max_review_rounds,
            }
            conn.execute(
                """
                INSERT INTO rooms(
                    room_id, code, topic, mode, template, start_policy, host_seat,
                    status, phase, limits_json, absolute_deadline_at, work_policy_ref, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    code,
                    topic,
                    MeetingMode(mode).value,
                    DiscussionTemplate(template).value,
                    StartPolicy(start_policy).value,
                    seat_list[0]["seat"],
                    RoomStatus.LOBBY.value,
                    MeetingPhase.LOBBY.value,
                    json.dumps(limits_obj, ensure_ascii=False),
                    abs_deadline,
                    work_policy_ref,
                    now,
                    now,
                ),
            )
            for s in seat_list:
                conn.execute(
                    "INSERT INTO seats(room_id, seat, role, required) VALUES (?, ?, ?, 1)",
                    (room_id, s["seat"], s.get("role", "member")),
                )
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="ROOM_CREATED",
                actor="ADMIN",
                content={"code": code, "topic": topic, "mode": mode, "seats": seat_list},
                created_at=now,
            )
        await self._after_commit(room_id, seq, "admin_create")
        prompts = {
            s["seat"]: (
                f"加入 {code} 会议的 {s['seat']} 席（角色：{s.get('role', 'member')}），"
                f"议题：{topic}。加入后调用 meeting_ready，并循环调用 meeting_next 直到结束。"
            )
            for s in seat_list
        }
        return {"room_id": room_id, "code": code, "prompts": prompts}

    async def admin_action(
        self,
        *,
        room_id: str,
        action: str,
        request_id: str,
        expected_version: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """统一管理动作入口（带 expected_version 乐观锁冲突检测与幂等）。"""
        body = payload or {}
        with self.db.write() as conn:
            cached = self._check_idempotency(conn, f"admin:{room_id}", request_id, {"action": action, **body})
            if cached is not None:
                return cached
            room = get_room_row(conn, room_id)
            if room is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            if expected_version is not None and int(room["version"]) != int(expected_version):
                raise MeetingError(
                    ErrorCode.VERSION_CONFLICT,
                    f"会议版本已变更为 v{room['version']}（预期 v{expected_version}），请刷新后重试。",
                    http_status=409,
                )

        if action == "note":
            res = await self.admin_note(room_id=room_id, text=str(body.get("text", "")))
        elif action == "revise_topic":
            res = await self.admin_revise_topic(
                room_id=room_id, new_topic=str(body.get("topic", "")), reason=str(body.get("reason", ""))
            )
        elif action == "pause":
            with self.db.write() as conn:
                room = get_room_row(conn, room_id)
                assert room is not None
                now_dt = self.clock.now()
                now = now_dt.isoformat()
                elapsed = self._compute_active_elapsed(room, now_dt)
                conn.execute(
                    "UPDATE rooms SET status = ?, active_elapsed_sec = ?, last_resumed_at = NULL, stage_rev = stage_rev + 1, updated_at = ?, version = version + 1 WHERE room_id = ?",
                    (RoomStatus.PAUSED.value, elapsed, now, room_id),
                )
                seq = append_event(
                    conn, room_id=room_id, event_type="MEETING_PAUSED", actor="USER",
                    content={"reason": body.get("reason", "用户在面板暂停")}, created_at=now,
                )
            await self._after_commit(room_id, seq, "admin_pause")
            res = {"room_id": room_id, "status": RoomStatus.PAUSED.value}
        elif action == "resume":
            with self.db.write() as conn:
                now = self.clock.now().isoformat()
                conn.execute(
                    "UPDATE rooms SET status = ?, last_resumed_at = ?, stage_rev = stage_rev + 1, updated_at = ?, version = version + 1 WHERE room_id = ?",
                    (RoomStatus.RUNNING.value, now, now, room_id),
                )
                conn.execute(
                    "UPDATE tasks SET stage_rev = stage_rev + 1 WHERE room_id = ? AND state IN (?, ?)",
                    (room_id, TaskState.PENDING.value, TaskState.LEASED.value),
                )
                seq = append_event(
                    conn, room_id=room_id, event_type="MEETING_RESUMED", actor="USER",
                    content={"reason": body.get("reason", "用户在面板恢复")}, created_at=now,
                )
            await self._after_commit(room_id, seq, "admin_resume")
            res = {"room_id": room_id, "status": RoomStatus.RUNNING.value}
        elif action == "authorize":
            res = await self.admin_authorize(
                room_id=room_id,
                work_policy_ref=str(body.get("work_policy_ref", "")),
                enter_implement_now=bool(body.get("enter_implement_now", False)),
            )
        elif action == "replace_seat":
            res = await self.admin_replace_seat(
                room_id=room_id, seat=str(body.get("seat", "")), reason=str(body.get("reason", "用户确认换席"))
            )
        elif action == "decide":
            with self.db.write() as conn:
                now = self.clock.now().isoformat()
                decision = str(body.get("decision", "USER_DECISION"))
                reason = str(body.get("reason", ""))
                seq = append_event(
                    conn,
                    room_id=room_id,
                    event_type="USER_DECISION",
                    actor="USER",
                    content={"decision": decision, "reason": reason},
                    created_at=now,
                )
                if body.get("close_room"):
                    seq = self._finalize_and_close(
                        conn, room_id, outcome=MeetingOutcome.USER_DECISION, reason=reason or decision
                    )
                else:
                    conn.execute("UPDATE rooms SET updated_at = ?, version = version + 1 WHERE room_id = ?", (now, room_id))
            await self._after_commit(room_id, seq, "admin_decide")
            res = {"room_id": room_id, "decision": decision}
        elif action == "capture_snapshot":
            res = await self.capture_snapshot_and_start_review(room_id=room_id)
        elif action == "run_checks":
            res = await self.run_verification_checks(room_id=room_id)
        elif action == "stop":
            res = await self.admin_stop_room(room_id=room_id, reason=str(body.get("reason", "用户在面板终止")))
        else:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"未知管理动作: {action}", http_status=400)

        with self.db.write() as conn:
            self._save_idempotency(conn, f"admin:{room_id}", request_id, {"action": action, **body}, res, room_id=room_id)
        return res

    def admin_delete_room(self, room_id: str) -> dict[str, Any]:
        """仅允许删除终态（CLOSED）会议，彻底清理正文、凭据摘要、幂等缓存及快照副本。"""
        import shutil

        with self.db.write() as conn:
            r = get_room_row(conn, room_id)
            if r is None:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "会议不存在。", http_status=404)
            if r["status"] != RoomStatus.CLOSED.value:
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    "仅允许删除已结束（CLOSED）的会议。",
                    recovery_action="请先终止会议后再删除。",
                    http_status=409,
                )
            conn.execute("DELETE FROM idempotency WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM rooms WHERE room_id = ?", (room_id,))
        snap_dir = self.config.snapshots_dir / room_id
        if snap_dir.exists():
            shutil.rmtree(snap_dir, ignore_errors=True)
        return {"deleted": True, "room_id": room_id}

    def doctor_report(self) -> dict[str, Any]:
        """输出脱敏的系统自检报告。"""
        from ai_meeting import __version__

        with self.db.read() as conn:
            migs = [r["version"] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
            active_cnt = conn.execute("SELECT COUNT(*) FROM rooms WHERE status != 'CLOSED'").fetchone()[0]
            lock_cnt = conn.execute("SELECT COUNT(*) FROM workspace_locks").fetchone()[0]
            last_seen = conn.execute("SELECT MAX(last_seen) FROM participants").fetchone()[0]
            pol_cnt = conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
        return {
            "ok": True,
            "version": __version__,
            "host": self.config.host,
            "port": self.config.port,
            "db_path": str(self.config.db_path),
            "migrations": migs,
            "active_rooms": active_cnt,
            "workspace_locks": lock_cnt,
            "policies_count": pol_cnt,
            "last_client_handshake": last_seen,
            "transports": ["streamable_http", "stdio_bridge"],
        }


MinimalMeetingService = MeetingService

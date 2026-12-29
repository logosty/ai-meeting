"""派发任务、席位协作与线程控制。"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from typing import Any

from ai_meeting.application.room.delegations import DelegationsMixin
from ai_meeting.application.room.intent import _seat_mentions, parse_user_intent
from ai_meeting.application.room.rules import DEFAULT_CHANNEL_ID
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class ThreadsMixin(DelegationsMixin):
    """派发任务、席位协作与线程控制。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    async def contact_seat(
        self, *, binding: str, to_seat: str, content: str,
        channel_id: str = DEFAULT_CHANNEL_ID, delegate: bool = False, parent_task_id: str = "",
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
                if parent_task_id:
                    self._wait_for_child(conn, channel_id, seat, parent_task_id)
                # 沿未完成的委派关系检查目标是否已在等待发送人。
                cycle = conn.execute(
                    """WITH RECURSIVE downstream(seat) AS (
                         SELECT ?
                         UNION
                         SELECT t.assignee_seat FROM downstream d
                         JOIN chat_threads h ON h.host_seat = d.seat
                         JOIN chat_thread_tasks t ON t.thread_id = h.thread_id AND t.round_num = h.round_num
                         WHERE h.channel_id = ? AND h.kind = 'DELEGATE' AND h.status = 'ACTIVE'
                           AND t.state IN ('PENDING', 'DELIVERED') AND t.execution_state != 'FAILED'
                       ) SELECT 1 FROM downstream WHERE seat = ? LIMIT 1""",
                    (target, channel_id, seat),
                ).fetchone()
                if cycle:
                    raise MeetingError(ErrorCode.REQUEST_CONFLICT, "委派会形成循环，请直接联系对方。", http_status=409)
                thread_id = f"th-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    """INSERT INTO chat_threads(
                        thread_id, channel_id, kind, topic, target_path, host_seat,
                        participants_json, phase, status, round_num, created_by, created_at, parent_task_id
                    ) VALUES (?, ?, 'DELEGATE', ?, '', ?, ?, 'QA', 'ACTIVE', 1, ?, ?, ?)""",
                    (thread_id, channel_id, body, seat, json.dumps(targets), seat, now, parent_task_id),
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
        strategy: str = "queue",
    ) -> dict[str, Any]:
        """默认自由聊天，仅显式任务模式进入派发流程。"""
        body = (text or "").strip()
        if not body:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "消息内容不能为空。", http_status=400)
        now = self.clock.now().isoformat()
        mode = mode.strip().lower()
        # 仅完整的离席指令覆盖输入框保留的任务模式，保留用户选中的接收范围。
        leaving = re.fullmatch(r"(?:请)?(?:大家|全员|全部)?(?:下线|离席)[。！!]*", body) is not None
        if strategy not in ("queue", "append", "priority", "replace"):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "未知调度策略。")
        if leaving:
            mode, strategy = "chat", "queue"
        elif strategy == "append":
            if not target_seats or len(target_seats) != 1:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, "追加要求需指定一个正在执行任务的席位。")
            mode = "chat"
        elif mode in ("chat", "auto", "") and strategy != "queue":
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "优先执行或替换任务请选择任务模式。")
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
                    meta={"pending": [] if strategy == "append" else targets, "dissolve": leaving}, created_at=now,
                )
                if strategy == "append":
                    self._schedule_in_tx(conn, channel_id, targets, strategy, seq, now, text=body)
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

            if strategy != "queue":
                seats = [host_seat_target] if use_host_flow else intent.participants
                self._schedule_in_tx(conn, channel_id, seats, strategy, user_seq, now, thread_id=thread_id)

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
            self._cancel_tree_in_tx(conn, thread_id, now)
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

    def is_task_active(self, task_id: str) -> bool:
        """判断任务及其所属线程当前是否仍处于有效进行中状态。"""
        tid = (task_id or "").strip()
        if not tid:
            return False
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT t.state, t.execution_state, th.status
                FROM chat_thread_tasks t
                JOIN chat_threads th ON th.thread_id = t.thread_id
                WHERE t.task_id = ?
                """,
                (tid,),
            ).fetchone()
        if row is None:
            return False
        return row["status"] == "ACTIVE" and row["execution_state"] in ("QUEUED", "RUNNING", "WAITING", "INTERRUPTING")

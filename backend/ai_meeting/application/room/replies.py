"""席位回复、任务交卷和线程阶段推进。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from ai_meeting.application.room.rules import DEFAULT_CHANNEL_ID
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class RepliesMixin:
    """席位回复、任务交卷和线程阶段推进。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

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
        usage: dict[str, Any] | None = None,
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
                if isinstance(usage, dict) and usage:
                    chat_meta["usage"] = dict(usage)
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
                    raise MeetingError(ErrorCode.TASK_INACTIVE, "线程已结束或当前席位未参与。", http_status=409)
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
                         AND state = 'DELIVERED' AND execution_state = 'RUNNING' AND (? IS NULL OR task_id = ?)""",
                    (thread_id, seat, cur_phase, th["round_num"], task_id, task_id),
                ).fetchone()
                if not task:
                    raise MeetingError(ErrorCode.TASK_INACTIVE, "任务已失效或未领取，请重新 am wait。", http_status=409)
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
                            ErrorCode.REMINDERS_PENDING,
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
                if isinstance(usage, dict) and usage:
                    meta["usage"] = dict(usage)
                if is_result and self._record_child_outcome(conn, th, text):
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

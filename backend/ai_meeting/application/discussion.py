"""讨论阶段调度引擎（D05）：DRAFT -> 揭晓 -> CRITIQUE -> RESPOND -> RESOLVE -> SYNTHESIZE -> VOTE -> 共识/停滞/上限。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any

from ai_meeting.domain.enums import (
    DiscussionTemplate,
    ErrorCode,
    EventVisibility,
    IssuePriority,
    IssueState,
    MeetingOutcome,
    MeetingPhase,
    TaskKind,
    TaskState,
    VoteChoice,
)
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.repositories import append_event, get_seats


def _next_discussion_issue_id(conn: sqlite3.Connection, room_id: str) -> str:
    rows = conn.execute("SELECT issue_id FROM issues WHERE room_id = ?", (room_id,)).fetchall()
    nums = []
    for r in rows:
        iid = r["issue_id"]
        if iid.startswith("D") and iid[1:].isdigit():
            nums.append(int(iid[1:]))
    return f"D{(max(nums) if nums else 0) + 1}"


def _open_discussion_issues(conn: sqlite3.Connection, room_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT issue_id, owner, priority, state, path, impact, suggestion
        FROM issues
        WHERE room_id = ? AND issue_id LIKE 'D%' AND state IN (?, ?, ?)
        ORDER BY issue_id ASC
        """,
        (room_id, IssueState.OPEN.value, IssueState.REOPENED.value, IssueState.PENDING_RECHECK.value),
    ).fetchall()
    return [dict(r) for r in rows]


def _compute_progress_fingerprint(
    proposal_digest: str,
    issues: list[dict[str, Any]],
    ballots: list[sqlite3.Row],
    evidence_refs: list[str],
) -> str:
    """构建结构化进展指纹（D05）：选项摘要 + 问题处置 + 证据引用 + 票型变化。"""
    fp_obj = {
        "proposal_digest": proposal_digest,
        "issues": [(i["issue_id"], i["state"]) for i in issues],
        "ballots": [(b["seat"], b["choice"], sorted(json.loads(b["conditions_json"]))) for b in ballots],
        "evidence_refs": sorted(set(evidence_refs)),
    }
    return hashlib.sha256(
        json.dumps(fp_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def advance_discussion_in_tx(
    service: Any,
    conn: sqlite3.Connection,
    room: sqlite3.Row,
    seat: str,
    kind: TaskKind,
    payload: dict[str, Any],
    now: str,
) -> int:
    """在事务内推进讨论阶段状态机。"""
    room_id = room["room_id"]

    if kind == TaskKind.DRAFT:
        if room["template"] == DiscussionTemplate.TROUBLESHOOTING.value:
            if payload.get("facts") is None or payload.get("hypotheses") is None or payload.get("unverified") is None:
                raise MeetingError(
                    ErrorCode.INVALID_PAYLOAD,
                    "联合排查模板要求 DRAFT 明确区分 facts（事实）、hypotheses（假设）和 unverified（未做验证）。",
                    http_status=400,
                )
        conn.execute(
            """
            INSERT OR REPLACE INTO drafts(room_id, topic_rev, roster_rev, seat, body_json, visibility, created_at)
            VALUES (?, ?, ?, ?, ?, 'PRIVATE', ?)
            """,
            (room_id, room["topic_rev"], room["roster_rev"], seat, json.dumps(payload, ensure_ascii=False), now),
        )
        seq = append_event(
            conn,
            room_id=room_id,
            event_type="DRAFT_SUBMITTED",
            actor=seat,
            visibility=EventVisibility.PRIVATE.value,
            content=payload,
            created_at=now,
        )
        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state != ?",
            (room_id, room["stage_rev"], TaskKind.DRAFT.value, TaskState.COMPLETED.value),
        ).fetchone()[0]
        if pending_cnt == 0:
            conn.execute(
                "UPDATE drafts SET visibility = 'PUBLIC' WHERE room_id = ? AND topic_rev = ? AND roster_rev = ?",
                (room_id, room["topic_rev"], room["roster_rev"]),
            )
            draft_rows = conn.execute(
                "SELECT seat, body_json FROM drafts WHERE room_id = ? AND topic_rev = ? AND roster_rev = ? ORDER BY seat ASC",
                (room_id, room["topic_rev"], room["roster_rev"]),
            ).fetchall()
            revealed = {d["seat"]: json.loads(d["body_json"]) for d in draft_rows}
            seq = append_event(
                conn,
                room_id=room_id,
                event_type="DRAFTS_REVEALED",
                actor="SYSTEM",
                visibility=EventVisibility.PUBLIC.value,
                content={"drafts": revealed},
                created_at=now,
            )
            new_stage = int(room["stage_rev"]) + 1
            conn.execute(
                "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                (MeetingPhase.CRITIQUE.value, new_stage, now, room_id),
            )
            seat_names = [s["seat"] for s in get_seats(conn, room_id)]
            for idx, sname in enumerate(seat_names):
                target = seat_names[(idx + 1) % len(seat_names)]
                service._create_task_row(
                    conn,
                    room_id=room_id,
                    assignee=sname,
                    stage_rev=new_stage,
                    kind=TaskKind.CRITIQUE,
                    prompt=f"全部独立提案已揭晓（见事件 #{seq}），请重点评估 {target} 席的方案（也可给出有依据的认可或提出异议）。",
                    meta={"assigned_target": target, "drafts_event_seq": seq},
                )
        return seq

    if kind == TaskKind.CRITIQUE:
        created_issues: list[dict[str, Any]] = []
        for item in payload["assessments"]:
            if item.get("blocking") or item.get("issue_id"):
                iid = item.get("issue_id") or _next_discussion_issue_id(conn, room_id)
                prio = IssuePriority.P1.value if item.get("blocking") else IssuePriority.P2.value
                # target_seat 为被质疑席位，owner 为原提出者 seat
                conn.execute(
                    """
                    INSERT OR REPLACE INTO issues(
                        room_id, issue_id, owner, priority, state, path, symbol_or_line,
                        trigger_cond, impact, evidence, suggestion, source_rev, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        room_id,
                        iid,
                        seat,
                        prio,
                        IssueState.OPEN.value,
                        item["target_seat"],
                        "",
                        item.get("impact") or item["assessment"],
                        item.get("basis", ""),
                        item["assessment"],
                        int(room["topic_rev"]),
                        now,
                        now,
                    ),
                )
                created_issues.append({"issue_id": iid, "target_seat": item["target_seat"], "owner": seat})

        seq = append_event(
            conn,
            room_id=room_id,
            event_type="CRITIQUE_SUBMITTED",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content={**payload, "created_issues": created_issues},
            created_at=now,
        )
        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state != ?",
            (room_id, room["stage_rev"], TaskKind.CRITIQUE.value, TaskState.COMPLETED.value),
        ).fetchone()[0]
        if pending_cnt == 0:
            open_issues = _open_discussion_issues(conn, room_id)
            new_stage = int(room["stage_rev"]) + 1
            if open_issues:
                # 派发 RESPOND 给被质疑席位（按 path 记录的目标席位分组）
                by_target: dict[str, list[dict[str, Any]]] = {}
                for iss in open_issues:
                    by_target.setdefault(iss["path"], []).append(iss)
                conn.execute(
                    "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                    (MeetingPhase.RESPOND.value, new_stage, now, room_id),
                )
                for target_seat, iss_list in by_target.items():
                    service._create_task_row(
                        conn,
                        room_id=room_id,
                        assignee=target_seat,
                        stage_rev=new_stage,
                        kind=TaskKind.RESPOND,
                        prompt=f"请回应针对你方提案的 {len(iss_list)} 条问题（接受、反驳、补证或延后）。",
                        meta={"issues": iss_list},
                    )
            else:
                # 无问题时直接跳过 RESPOND / RESOLVE 进入 SYNTHESIZE
                conn.execute(
                    "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                    (MeetingPhase.SYNTHESIZE.value, new_stage, now, room_id),
                )
                service._create_task_row(
                    conn,
                    room_id=room_id,
                    assignee=room["host_seat"],
                    stage_rev=new_stage,
                    kind=TaskKind.SYNTHESIZE,
                    prompt="互评无阻塞异议，请主持人综合形成候选方案版本（SYNTHESIZE）。",
                )
        return seq

    if kind == TaskKind.RESPOND:
        for resp_item in payload["responses"]:
            iid = resp_item["issue_id"]
            iss = conn.execute(
                "SELECT * FROM issues WHERE room_id = ? AND issue_id = ?", (room_id, iid)
            ).fetchone()
            if iss is None:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"问题 {iid} 不存在。", http_status=400)
            conn.execute(
                "UPDATE issues SET state = ?, updated_at = ? WHERE room_id = ? AND issue_id = ?",
                (IssueState.PENDING_RECHECK.value, now, room_id, iid),
            )
            conn.execute(
                """
                INSERT INTO issue_events(id, room_id, issue_id, seq, actor, action, content_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"iev-{uuid.uuid4().hex[:12]}",
                    room_id,
                    iid,
                    0,
                    seat,
                    resp_item["action"],
                    json.dumps(resp_item, ensure_ascii=False),
                    now,
                ),
            )
        seq = append_event(
            conn,
            room_id=room_id,
            event_type="RESPOND_SUBMITTED",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content=payload,
            created_at=now,
        )
        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state != ?",
            (room_id, room["stage_rev"], TaskKind.RESPOND.value, TaskState.COMPLETED.value),
        ).fetchone()[0]
        if pending_cnt == 0:
            recheck_rows = conn.execute(
                "SELECT * FROM issues WHERE room_id = ? AND issue_id LIKE 'D%' AND state = ? ORDER BY issue_id ASC",
                (room_id, IssueState.PENDING_RECHECK.value),
            ).fetchall()
            new_stage = int(room["stage_rev"]) + 1
            if recheck_rows:
                conn.execute(
                    "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                    (MeetingPhase.RESOLVE.value, new_stage, now, room_id),
                )
                # 按提出者 (owner) 合并为一个批量 RESOLVE 任务，避免同人重复多轮轮询
                by_owner: dict[str, list[str]] = {}
                for iss in recheck_rows:
                    by_owner.setdefault(iss["owner"], []).append(iss["issue_id"])
                for owner_seat, iids in by_owner.items():
                    if len(iids) == 1:
                        prompt_txt = f"请原提问者核实问题 {iids[0]} 的回应并决定 CLOSE 或 KEEP_OPEN。"
                    else:
                        prompt_txt = (
                            f"请原提问者一次性核实问题 {', '.join(iids)} 的回应，"
                            "使用 resolutions 列表（每项含 issue_id, decision, reason）批量提交 CLOSE 或 KEEP_OPEN。"
                        )
                    service._create_task_row(
                        conn,
                        room_id=room_id,
                        assignee=owner_seat,
                        stage_rev=new_stage,
                        kind=TaskKind.RESOLVE,
                        prompt=prompt_txt,
                        meta={"issue_ids": iids},
                    )
            else:
                conn.execute(
                    "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                    (MeetingPhase.SYNTHESIZE.value, new_stage, now, room_id),
                )
                service._create_task_row(
                    conn,
                    room_id=room_id,
                    assignee=room["host_seat"],
                    stage_rev=new_stage,
                    kind=TaskKind.SYNTHESIZE,
                    prompt="回应已完成，请主持人综合形成候选方案版本（SYNTHESIZE）。",
                )
        return seq

    if kind == TaskKind.RESOLVE:
        items = payload.get("resolutions") or [
            {"issue_id": payload["issue_id"], "decision": payload["decision"], "reason": payload["reason"]}
        ]
        for item in items:
            iid = item["issue_id"]
            iss = conn.execute("SELECT * FROM issues WHERE room_id = ? AND issue_id = ?", (room_id, iid)).fetchone()
            if iss is None or iss["owner"] != seat:
                raise MeetingError(ErrorCode.FORBIDDEN, f"仅原提出者可确认关闭或保留问题 {iid}。", http_status=403)
            new_state = IssueState.CONFIRMED_FIXED.value if item["decision"] == "CLOSE" else IssueState.OPEN.value
            conn.execute(
                "UPDATE issues SET state = ?, updated_at = ? WHERE room_id = ? AND issue_id = ?",
                (new_state, now, room_id, iid),
            )
        seq = append_event(
            conn,
            room_id=room_id,
            event_type="ISSUE_RESOLVED",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content=payload,
            created_at=now,
        )
        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state != ?",
            (room_id, room["stage_rev"], TaskKind.RESOLVE.value, TaskState.COMPLETED.value),
        ).fetchone()[0]
        if pending_cnt == 0:
            open_issues = _open_discussion_issues(conn, room_id)
            new_stage = int(room["stage_rev"]) + 1
            conn.execute(
                "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                (MeetingPhase.SYNTHESIZE.value, new_stage, now, room_id),
            )
            service._create_task_row(
                conn,
                room_id=room_id,
                assignee=room["host_seat"],
                stage_rev=new_stage,
                kind=TaskKind.SYNTHESIZE,
                prompt="请主持人综合全部意见及未决问题，形成候选方案版本（SYNTHESIZE）。",
                meta={"open_issue_ids": [i["issue_id"] for i in open_issues]},
            )
        return seq

    if kind == TaskKind.SYNTHESIZE:
        new_prop_rev = int(room["proposal_rev"]) + 1
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        conn.execute(
            """
            INSERT INTO proposals(room_id, topic_rev, proposal_rev, digest, body_json, visibility, author_seat, created_at)
            VALUES (?, ?, ?, ?, ?, 'PUBLIC', ?, ?)
            """,
            (room_id, room["topic_rev"], new_prop_rev, digest, json.dumps(payload, ensure_ascii=False), seat, now),
        )
        new_stage = int(room["stage_rev"]) + 1
        new_vote_round = int(room["vote_round"]) + 1
        conn.execute(
            "UPDATE rooms SET phase = ?, proposal_rev = ?, stage_rev = ?, vote_round = ?, updated_at = ? WHERE room_id = ?",
            (MeetingPhase.VOTE.value, new_prop_rev, new_stage, new_vote_round, now, room_id),
        )
        open_issues = _open_discussion_issues(conn, room_id)
        seq = append_event(
            conn,
            room_id=room_id,
            event_type="PROPOSAL_SYNTHESIZED",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content={"proposal_rev": new_prop_rev, "digest": digest, "proposal": payload, "open_issues": open_issues},
            created_at=now,
        )
        for s in get_seats(conn, room_id):
            service._create_task_row(
                conn,
                room_id=room_id,
                assignee=s["seat"],
                stage_rev=new_stage,
                kind=TaskKind.VOTE,
                prompt=f"请对候选方案 v{new_prop_rev} (digest={digest}) 进行表决。",
                meta={
                    "proposal_rev": new_prop_rev,
                    "digest": digest,
                    "vote_round": new_vote_round,
                    "open_issue_ids": [i["issue_id"] for i in open_issues],
                },
            )
        return seq

    if kind == TaskKind.VOTE:
        if int(payload["proposal_rev"]) != int(room["proposal_rev"]):
            raise MeetingError(ErrorCode.STALE_PROPOSAL, "投票针对的候选版本已过期。", http_status=409)
        prop = conn.execute(
            "SELECT digest FROM proposals WHERE room_id = ? AND topic_rev = ? AND proposal_rev = ?",
            (room_id, room["topic_rev"], room["proposal_rev"]),
        ).fetchone()
        if prop is None or prop["digest"] != payload["digest"]:
            raise MeetingError(ErrorCode.STALE_PROPOSAL, "候选方案摘要不匹配。", http_status=409)
        if payload["choice"] == VoteChoice.AGREE_WITH_CONDITIONS.value and not payload.get("conditions"):
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                "选择 AGREE_WITH_CONDITIONS 必须提供具体的 conditions 列表。",
                http_status=400,
            )

        conn.execute(
            """
            INSERT OR REPLACE INTO ballots(
                room_id, topic_rev, proposal_rev, vote_round, seat, choice, reason, conditions_json, visibility, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PRIVATE', ?)
            """,
            (
                room_id,
                room["topic_rev"],
                room["proposal_rev"],
                room["vote_round"],
                seat,
                payload["choice"],
                payload["reason"],
                json.dumps(payload.get("conditions", []), ensure_ascii=False),
                now,
            ),
        )
        seq = append_event(
            conn,
            room_id=room_id,
            event_type="BALLOT_CAST",
            actor=seat,
            visibility=EventVisibility.PRIVATE.value,
            content={"seat": seat, "vote_round": room["vote_round"]},
            created_at=now,
        )
        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state != ?",
            (room_id, room["stage_rev"], TaskKind.VOTE.value, TaskState.COMPLETED.value),
        ).fetchone()[0]
        if pending_cnt == 0:
            conn.execute(
                "UPDATE ballots SET visibility = 'PUBLIC' WHERE room_id = ? AND topic_rev = ? AND proposal_rev = ? AND vote_round = ?",
                (room_id, room["topic_rev"], room["proposal_rev"], room["vote_round"]),
            )
            ballots = conn.execute(
                "SELECT seat, choice, reason, conditions_json FROM ballots WHERE room_id = ? AND topic_rev = ? AND proposal_rev = ? AND vote_round = ? ORDER BY seat ASC",
                (room_id, room["topic_rev"], room["proposal_rev"], room["vote_round"]),
            ).fetchall()
            open_issues = _open_discussion_issues(conn, room_id)
            blocking_open = [i for i in open_issues if i["priority"] in (IssuePriority.P0.value, IssuePriority.P1.value)]
            all_agree = all(b["choice"] == VoteChoice.AGREE.value for b in ballots) and len(blocking_open) == 0

            seq = append_event(
                conn,
                room_id=room_id,
                event_type="BALLOTS_REVEALED",
                actor="SYSTEM",
                visibility=EventVisibility.PUBLIC.value,
                content={
                    "vote_round": room["vote_round"],
                    "ballots": [dict(b) for b in ballots],
                    "blocking_open_issues": [i["issue_id"] for i in blocking_open],
                },
                created_at=now,
            )

            # 1. 先判断是否达成一致
            if all_agree:
                if room["mode"] == "pipeline":
                    return service._handle_pipeline_after_consensus(conn, room_id, now)
                return service._enter_finalizing(
                    conn, room_id, outcome=MeetingOutcome.CONSENSUS, reason="全员明确 AGREE 且无未决阻塞项。"
                )

            # 2. 再检查第 6 轮上限
            limits = json.loads(room["limits_json"] or "{}")
            max_rounds = int(limits.get("max_vote_rounds", service.config.max_vote_rounds))
            if int(room["vote_round"]) >= max_rounds:
                return service._enter_finalizing(
                    conn, room_id, outcome=MeetingOutcome.NO_CONSENSUS, reason="达到表决轮次上限仍未达成一致。"
                )

            # 3. 检查结构化进展指纹（连续 2 轮无进展则停止）
            fp = _compute_progress_fingerprint(prop["digest"], open_issues, ballots, [])
            last_fp = room["last_progress_fingerprint"] or ""
            stagnation = int(room["stagnation_count"] or 0)
            if last_fp and fp == last_fp:
                stagnation += 1
            else:
                stagnation = 0
            conn.execute(
                "UPDATE rooms SET last_progress_fingerprint = ?, stagnation_count = ? WHERE room_id = ?",
                (fp, stagnation, room_id),
            )
            if stagnation >= 2:
                return service._enter_finalizing(
                    conn, room_id, outcome=MeetingOutcome.NO_CONSENSUS, reason="连续 2 轮表决无新增实质进展，停止讨论。"
                )

            # 4. 退回 SYNTHESIZE 形成下一版
            new_stage = int(room["stage_rev"]) + 1
            conn.execute(
                "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                (MeetingPhase.SYNTHESIZE.value, new_stage, now, room_id),
            )
            service._create_task_row(
                conn,
                room_id=room_id,
                assignee=room["host_seat"],
                stage_rev=new_stage,
                kind=TaskKind.SYNTHESIZE,
                prompt=f"未达成全员 AGREE（见事件 #{seq}），请主持人根据各席意见与条件修订候选方案。",
                meta={"ballots_event_seq": seq, "open_issue_ids": [i["issue_id"] for i in open_issues]},
            )
        return seq

    return append_event(
        conn,
        room_id=room_id,
        event_type=f"TASK_{kind.value}",
        actor=seat,
        visibility=EventVisibility.PUBLIC.value,
        content=payload,
        created_at=now,
    )

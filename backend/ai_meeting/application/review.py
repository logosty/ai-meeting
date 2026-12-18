"""代码审查、修复、反驳、仲裁与严格通过判定引擎（D06）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any

from ai_meeting.adapters.check_runner import compute_check_config_digest
from ai_meeting.domain.enums import (
    CheckResultStatus,
    DeveloperReplyAction,
    ErrorCode,
    EventVisibility,
    IssuePriority,
    IssueState,
    MeetingOutcome,
    MeetingPhase,
    ReviewDecision,
    ReviewerDecisionAction,
    RoomStatus,
    TaskKind,
    TaskState,
)
from ai_meeting.domain.errors import MeetingError
from ai_meeting.storage.repositories import append_event


def _next_review_issue_id(conn: sqlite3.Connection, room_id: str) -> str:
    rows = conn.execute("SELECT issue_id FROM issues WHERE room_id = ?", (room_id,)).fetchall()
    nums = []
    for r in rows:
        iid = r["issue_id"]
        if iid.startswith("F") and iid[1:].isdigit():
            nums.append(int(iid[1:]))
    return f"F{(max(nums) if nums else 0) + 1}"


def evaluate_review_pass(
    conn: sqlite3.Connection,
    room: sqlite3.Row,
    policy: dict[str, Any],
    *,
    current_snapshot_id: str | None = None,
) -> tuple[bool, list[str]]:
    """严格评估 D06 REVIEW_PASS 全部必要条件，返回 (是否通过, 阻塞原因列表)。"""
    room_id = room["room_id"]
    reasons: list[str] = []

    snap = conn.execute(
        "SELECT * FROM snapshots WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (room_id,),
    ).fetchone()
    if snap is None:
        return False, ["尚无代码快照"]
    if not snap["scope_complete"]:
        reasons.append("代码快照范围不完整（存在未合并/越界/超限或不可读文件）")
    if current_snapshot_id is not None and current_snapshot_id != snap["snapshot_id"]:
        reasons.append("工作区代码已偏离已审查快照")

    reviewers = policy.get("reviewer_seats") or []
    if not reviewers:
        reasons.append("未配置必需审查者")
    else:
        for rev_seat in reviewers:
            app_row = conn.execute(
                """
                SELECT decision FROM approvals
                WHERE room_id = ? AND review_rev = ? AND snapshot_id = ? AND reviewer = ?
                """,
                (room_id, room["review_rev"], snap["snapshot_id"], rev_seat),
            ).fetchone()
            if app_row is None or app_row["decision"] != ReviewDecision.APPROVE.value:
                reasons.append(f"审查者 {rev_seat} 尚未批准当前快照与审查轮次")

    issues = conn.execute(
        "SELECT * FROM issues WHERE room_id = ? AND issue_id LIKE 'F%' ORDER BY issue_id ASC",
        (room_id,),
    ).fetchall()
    for iss in issues:
        st = iss["state"]
        if st not in (
            IssueState.CONFIRMED_FIXED.value,
            IssueState.WITHDRAWN.value,
            IssueState.ACCEPTED_DEFER.value,
        ):
            reasons.append(f"问题 {iss['issue_id']} ({iss['priority']}) 尚未关闭（当前 {st}）")
        if iss["priority"] in (IssuePriority.P0.value, IssuePriority.P1.value) and st == IssueState.ACCEPTED_DEFER.value:
            reasons.append(f"阻塞级别 {iss['priority']} 问题 {iss['issue_id']} 禁止延后")

    required_checks = policy.get("required_checks") or []
    checks_cfg = policy.get("checks") or {}
    if not required_checks:
        reasons.append("未配置必需验证检查项（required_checks 为空）")
    else:
        for cid in required_checks:
            cfg = checks_cfg.get(cid)
            if not cfg:
                reasons.append(f"检查项 {cid} 缺少可执行配置")
                continue
            cfg_digest = compute_check_config_digest(cfg)
            chk = conn.execute(
                """
                SELECT status, source FROM checks
                WHERE room_id = ? AND snapshot_id = ? AND check_id = ? AND config_digest = ?
                ORDER BY started_at DESC, rowid DESC LIMIT 1
                """,
                (room_id, snap["snapshot_id"], cid, cfg_digest),
            ).fetchone()
            if chk is None:
                reasons.append(f"检查项 {cid} 在当前快照下尚未执行")
            elif chk["source"] != "VERIFIED" or chk["status"] != CheckResultStatus.PASS.value:
                reasons.append(f"检查项 {cid} 未通过实测验证（source={chk['source']}, status={chk['status']}）")

    return len(reasons) == 0, reasons


def advance_review_in_tx(
    service: Any,
    conn: sqlite3.Connection,
    room: sqlite3.Row,
    seat: str,
    kind: TaskKind,
    payload: dict[str, Any],
    now: str,
    policy: dict[str, Any],
) -> int:
    """在事务内推进代码审查、修复、反驳与仲裁状态机。"""
    room_id = room["room_id"]
    developer_seat = policy.get("developer_seat", room["host_seat"])
    reviewer_seats = policy.get("reviewer_seats") or []
    arbiter_seat = policy.get("arbiter_seat")

    if kind in (TaskKind.IMPLEMENT, TaskKind.ADDRESS):
        if seat != developer_seat:
            raise MeetingError(ErrorCode.FORBIDDEN, f"仅开发者 {developer_seat} 可提交 {kind.value}。", http_status=403)
        if seat in reviewer_seats:
            raise MeetingError(ErrorCode.FORBIDDEN, "审查者不能同时担任本轮开发者。", http_status=403)

        # 处理开发者对审查问题的逐条回应（仅置 PENDING_RECHECK，不能自闭问题）
        for rep in payload.get("replies", []):
            iid = rep["issue_id"]
            iss = conn.execute("SELECT * FROM issues WHERE room_id = ? AND issue_id = ?", (room_id, iid)).fetchone()
            if iss is None:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"问题 {iid} 不存在。", http_status=400)
            if rep["action"] == DeveloperReplyAction.DEFER.value and iss["priority"] in (
                IssuePriority.P0.value,
                IssuePriority.P1.value,
            ):
                raise MeetingError(
                    ErrorCode.INVALID_PAYLOAD,
                    f"{iss['priority']} 级别问题 {iid} 禁止申请延后（DEFER）。",
                    http_status=400,
                )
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
                    rep["action"],
                    json.dumps(rep, ensure_ascii=False),
                    now,
                ),
            )

        seq = append_event(
            conn,
            room_id=room_id,
            event_type=f"{kind.value}_SUBMITTED",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content=payload,
            created_at=now,
        )
        # 进入 SNAPSHOT 采集（由服务端调用 capture_and_start_review 或测试触发）
        new_stage = int(room["stage_rev"]) + 1
        conn.execute(
            "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
            (MeetingPhase.SNAPSHOT.value, new_stage, now, room_id),
        )
        return seq

    if kind == TaskKind.REVIEW:
        if seat not in reviewer_seats:
            raise MeetingError(ErrorCode.FORBIDDEN, f"席位 {seat} 不是指定审查者。", http_status=403)
        latest_snap = conn.execute(
            "SELECT * FROM snapshots WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (room_id,),
        ).fetchone()
        if latest_snap is None or payload["snapshot_id"] != latest_snap["snapshot_id"]:
            raise MeetingError(ErrorCode.STALE_SNAPSHOT, "审查针对的代码快照已过期。", http_status=409)
        if int(payload["review_rev"]) != int(room["review_rev"]):
            raise MeetingError(ErrorCode.STALE_STAGE, "审查轮次版本号不匹配。", http_status=409)

        # 1. 记录对已有问题的处置
        arbitrate_issues: list[dict[str, Any]] = []
        for disp in payload.get("dispositions", []):
            iid = disp["issue_id"]
            iss = conn.execute("SELECT * FROM issues WHERE room_id = ? AND issue_id = ?", (room_id, iid)).fetchone()
            if iss is None:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"问题 {iid} 不存在。", http_status=400)
            if iss["owner"] != seat:
                raise MeetingError(ErrorCode.FORBIDDEN, f"仅原提出者 {iss['owner']} 可处置问题 {iid}。", http_status=403)
            act = disp["action"]
            if act == ReviewerDecisionAction.ACCEPTED_DEFER.value and iss["priority"] in (
                IssuePriority.P0.value,
                IssuePriority.P1.value,
            ):
                raise MeetingError(
                    ErrorCode.INVALID_PAYLOAD,
                    f"{iss['priority']} 级别问题 {iid} 禁止 ACCEPTED_DEFER。",
                    http_status=400,
                )
            if act == ReviewerDecisionAction.REOPEN.value:
                # 检查上一次开发者动作是否为 REBUT，若连续两次 REBUT 被驳回则触发争议仲裁
                last_dev = conn.execute(
                    "SELECT action FROM issue_events WHERE room_id = ? AND issue_id = ? AND actor = ? ORDER BY rowid DESC LIMIT 1",
                    (room_id, iid, developer_seat),
                ).fetchone()
                new_rebuts = int(iss["consecutive_rebuts"]) + 1 if (last_dev and last_dev["action"] == DeveloperReplyAction.REBUT.value) else 0
                new_dispute = int(iss["dispute_count"]) + (1 if new_rebuts > 0 else 0)
                conn.execute(
                    """
                    UPDATE issues SET state = ?, dispute_count = ?, consecutive_rebuts = ?, updated_at = ?
                    WHERE room_id = ? AND issue_id = ?
                    """,
                    (IssueState.REOPENED.value, new_dispute, new_rebuts, now, room_id, iid),
                )
                if new_rebuts >= 2:
                    arbitrate_issues.append(
                        {
                            "issue_id": iid,
                            "priority": iss["priority"],
                            "path": iss["path"],
                            "impact": iss["impact"],
                            "reason": disp["reason"],
                        }
                    )
            else:
                state_map = {
                    ReviewerDecisionAction.CONFIRMED_FIXED.value: IssueState.CONFIRMED_FIXED.value,
                    ReviewerDecisionAction.WITHDRAWN.value: IssueState.WITHDRAWN.value,
                    ReviewerDecisionAction.ACCEPTED_DEFER.value: IssueState.ACCEPTED_DEFER.value,
                }
                conn.execute(
                    "UPDATE issues SET state = ?, consecutive_rebuts = 0, updated_at = ? WHERE room_id = ? AND issue_id = ?",
                    (state_map[act], now, room_id, iid),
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
                    act,
                    json.dumps(disp, ensure_ascii=False),
                    now,
                ),
            )

        # 2. 新增发现问题（新问题必须重新核对）
        for f in payload.get("findings", []):
            iid = f.get("issue_id") or _next_review_issue_id(conn, room_id)
            conn.execute(
                """
                INSERT INTO issues(
                    room_id, issue_id, owner, priority, state, path, symbol_or_line,
                    trigger_cond, impact, evidence, suggestion, source_rev, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    iid,
                    seat,
                    f["priority"],
                    IssueState.OPEN.value,
                    f["path"],
                    f["symbol_or_line"],
                    f["trigger"],
                    f["impact"],
                    f["evidence"],
                    f["suggestion"],
                    int(room["review_rev"]),
                    now,
                    now,
                ),
            )

        # 若有新发现或仍存在未关闭问题，即便提交 APPROVE 也不允许真正作为净通过
        conn.execute(
            """
            INSERT OR REPLACE INTO approvals(room_id, review_rev, snapshot_id, reviewer, decision, summary, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (room_id, room["review_rev"], latest_snap["snapshot_id"], seat, payload["decision"], "", now),
        )

        seq = append_event(
            conn,
            room_id=room_id,
            event_type="REVIEW_SUBMITTED",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content=payload,
            created_at=now,
        )

        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state != ?",
            (room_id, room["stage_rev"], TaskKind.REVIEW.value, TaskState.COMPLETED.value),
        ).fetchone()[0]
        if pending_cnt == 0:
            new_review_round = int(room["review_round"]) + 1
            conn.execute(
                "UPDATE rooms SET review_round = ?, updated_at = ? WHERE room_id = ?",
                (new_review_round, now, room_id),
            )
            room_updated = conn.execute("SELECT * FROM rooms WHERE room_id = ?", (room_id,)).fetchone()

            # 检查是否有连续两次反驳争议
            if arbitrate_issues:
                new_stage = int(room_updated["stage_rev"]) + 1
                if arbiter_seat:
                    conn.execute(
                        "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                        (MeetingPhase.ARBITRATE.value, new_stage, now, room_id),
                    )
                    for aiss in arbitrate_issues:
                        service._create_task_row(
                            conn,
                            room_id=room_id,
                            assignee=arbiter_seat,
                            stage_rev=new_stage,
                            kind=TaskKind.ARBITRATE,
                            prompt=f"问题 {aiss['issue_id']} 连续两次争议，请仲裁者提供独立只读意见（不可代签通过）。",
                            meta=aiss,
                        )
                    return seq
                else:
                    conn.execute(
                        "UPDATE rooms SET status = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                        (RoomStatus.NEEDS_USER.value, new_stage, now, room_id),
                    )
                    return append_event(
                        conn,
                        room_id=room_id,
                        event_type="ARBITRATION_NEEDS_USER",
                        actor="SYSTEM",
                        content={"issues": arbitrate_issues},
                        created_at=now,
                    )

            # 检查严格 REVIEW_PASS 条件
            passed, block_reasons = evaluate_review_pass(conn, room_updated, policy)
            if passed:
                return service._enter_finalizing(
                    conn, room_id, outcome=MeetingOutcome.REVIEW_PASS, reason="全部指定审查者批准且必需检查通过。"
                )

            # 检查审查轮次上限（默认 8 轮，不重置计数）
            limits = json.loads(room_updated["limits_json"] or "{}")
            max_rev_rounds = int(limits.get("max_review_rounds", service.config.max_review_rounds))
            if new_review_round >= max_rev_rounds:
                return service._enter_finalizing(
                    conn, room_id, outcome=MeetingOutcome.UNRESOLVED, reason="达到最大审查轮次上限仍未满足通过条件。"
                )

            # 判断是仅缺验证（问题全关闭且全员批准）还是需要回到 ADDRESS
            open_issues = conn.execute(
                "SELECT COUNT(*) FROM issues WHERE room_id = ? AND issue_id LIKE 'F%' AND state NOT IN (?, ?, ?)",
                (room_id, IssueState.CONFIRMED_FIXED.value, IssueState.WITHDRAWN.value, IssueState.ACCEPTED_DEFER.value),
            ).fetchone()[0]
            all_approved = bool(reviewer_seats) and all(
                (
                    row := conn.execute(
                        """
                        SELECT decision FROM approvals
                        WHERE room_id = ? AND review_rev = ? AND snapshot_id = ? AND reviewer = ?
                        """,
                        (room_id, room_updated["review_rev"], latest_snap["snapshot_id"], rev_seat),
                    ).fetchone()
                )
                is not None
                and row["decision"] == ReviewDecision.APPROVE.value
                for rev_seat in reviewer_seats
            )
            new_stage = int(room_updated["stage_rev"]) + 1
            if open_issues == 0 and all_approved:
                conn.execute(
                    "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                    (MeetingPhase.VERIFY.value, new_stage, now, room_id),
                )
            else:
                conn.execute(
                    "UPDATE rooms SET phase = ?, stage_rev = ?, updated_at = ? WHERE room_id = ?",
                    (MeetingPhase.ADDRESS.value, new_stage, now, room_id),
                )
                addr_prompt = (
                    f"请针对本轮未关闭问题进行修复或反驳（阻塞原因：{'；'.join(block_reasons)}）。"
                    if open_issues > 0
                    else f"尚有审查者要求修改（{'；'.join(block_reasons)}），请根据评审意见调整后重新提交。"
                )
                service._create_task_row(
                    conn,
                    room_id=room_id,
                    assignee=developer_seat,
                    stage_rev=new_stage,
                    kind=TaskKind.ADDRESS,
                    prompt=addr_prompt,
                    meta={"snapshot_id": latest_snap["snapshot_id"], "block_reasons": block_reasons},
                )
        return seq

    if kind == TaskKind.ARBITRATE:
        if seat != arbiter_seat:
            raise MeetingError(ErrorCode.FORBIDDEN, "仅指定仲裁者可提交 ARBITRATE。", http_status=403)
        seq = append_event(
            conn,
            room_id=room_id,
            event_type="ARBITRATION_SUBMITTED",
            actor=seat,
            visibility=EventVisibility.PUBLIC.value,
            content=payload,
            created_at=now,
        )
        pending_cnt = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND stage_rev = ? AND kind = ? AND state != ?",
            (room_id, room["stage_rev"], TaskKind.ARBITRATE.value, TaskState.COMPLETED.value),
        ).fetchone()[0]
        if pending_cnt == 0:
            # 仲裁意见返回原审查者复核，不能代签通过
            new_stage = int(room["stage_rev"]) + 1
            new_rev = int(room["review_rev"]) + 1
            latest_snap = conn.execute(
                "SELECT snapshot_id FROM snapshots WHERE room_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (room_id,),
            ).fetchone()
            conn.execute(
                "UPDATE rooms SET phase = ?, stage_rev = ?, review_rev = ?, updated_at = ? WHERE room_id = ?",
                (MeetingPhase.REVIEW.value, new_stage, new_rev, now, room_id),
            )
            for rseat in reviewer_seats:
                service._create_task_row(
                    conn,
                    room_id=room_id,
                    assignee=rseat,
                    stage_rev=new_stage,
                    kind=TaskKind.REVIEW,
                    prompt="仲裁意见已提交，请原审查者结合仲裁意见复核问题并签署审查决定。",
                    meta={"snapshot_id": latest_snap["snapshot_id"] if latest_snap else "", "review_rev": new_rev},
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

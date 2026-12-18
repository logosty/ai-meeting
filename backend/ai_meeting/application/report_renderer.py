"""结构化会议报告渲染器（D10）。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any


def build_facts_snapshot(conn: sqlite3.Connection, room: sqlite3.Row) -> dict[str, Any]:
    """从数据库提取不可篡改的会议事实字段。"""
    room_id = room["room_id"]
    seats = conn.execute(
        "SELECT seat, role FROM seats WHERE room_id = ? ORDER BY seat ASC", (room_id,)
    ).fetchall()
    proposals = conn.execute(
        "SELECT topic_rev, proposal_rev, digest, body_json, author_seat, created_at "
        "FROM proposals WHERE room_id = ? ORDER BY topic_rev ASC, proposal_rev ASC",
        (room_id,),
    ).fetchall()
    latest_proposal = proposals[-1] if proposals else None
    ballots = []
    if latest_proposal is not None:
        ballots = conn.execute(
            "SELECT seat, choice, reason, conditions_json, vote_round FROM ballots "
            "WHERE room_id = ? AND topic_rev = ? AND proposal_rev = ? "
            "ORDER BY vote_round DESC, seat ASC",
            (room_id, latest_proposal["topic_rev"], latest_proposal["proposal_rev"]),
        ).fetchall()
    issues = conn.execute(
        "SELECT issue_id, owner, priority, state, path, symbol_or_line, impact, suggestion "
        "FROM issues WHERE room_id = ? ORDER BY issue_id ASC",
        (room_id,),
    ).fetchall()
    checks = conn.execute(
        "SELECT check_id, snapshot_id, source, status, exit_code, summary_text "
        "FROM checks WHERE room_id = ? ORDER BY started_at ASC",
        (room_id,),
    ).fetchall()
    snapshots = conn.execute(
        "SELECT snapshot_id, baseline_commit, head_commit, scope_complete, created_at "
        "FROM snapshots WHERE room_id = ? ORDER BY created_at ASC",
        (room_id,),
    ).fetchall()
    user_decisions = conn.execute(
        "SELECT seq, content_json, created_at FROM events "
        "WHERE room_id = ? AND type = 'USER_DECISION' ORDER BY seq ASC",
        (room_id,),
    ).fetchall()

    vote_counts: dict[str, int] = {}
    latest_round = ballots[0]["vote_round"] if ballots else 0
    latest_ballots = [b for b in ballots if b["vote_round"] == latest_round]
    for b in latest_ballots:
        vote_counts[b["choice"]] = vote_counts.get(b["choice"], 0) + 1

    return {
        "room_id": room_id,
        "code": room["code"],
        "topic": room["topic"],
        "mode": room["mode"],
        "status": room["status"],
        "outcome": room["outcome"] or "UNFINISHED",
        "topic_rev": room["topic_rev"],
        "roster_rev": room["roster_rev"],
        "proposal_rev": room["proposal_rev"],
        "vote_round": room["vote_round"],
        "review_round": room["review_round"],
        "seats": [{"seat": s["seat"], "role": s["role"]} for s in seats],
        "proposals": [
            {
                "topic_rev": p["topic_rev"],
                "proposal_rev": p["proposal_rev"],
                "digest": p["digest"],
                "body": json.loads(p["body_json"]),
            }
            for p in proposals
        ],
        "latest_ballots": [
            {
                "seat": b["seat"],
                "choice": b["choice"],
                "reason": b["reason"],
                "conditions": json.loads(b["conditions_json"]),
                "vote_round": b["vote_round"],
            }
            for b in latest_ballots
        ],
        "vote_counts": vote_counts,
        "issues": [dict(i) for i in issues],
        "checks": [dict(c) for c in checks],
        "snapshots": [dict(s) for s in snapshots],
        "user_decisions": [
            {"seq": d["seq"], **json.loads(d["content_json"]), "created_at": d["created_at"]}
            for d in user_decisions
        ],
    }


def render_report_markdown(facts: dict[str, Any], host_notes: dict[str, Any] | None = None) -> str:
    """按 D10 模板生成中文 Markdown 报告。系统事实与票数不可被主持人覆盖。"""
    notes = host_notes or {}
    lines: list[str] = [
        f"# {facts['code']} · {facts['topic']}",
        "",
        "## 结论及状态",
        f"- 会议模式：{facts['mode']}",
        f"- 最终状态：{facts['status']} / 结论判定：**{facts['outcome']}**",
        f"- 版本追踪：topic_rev={facts['topic_rev']}，roster_rev={facts['roster_rev']}，proposal_rev={facts['proposal_rev']}，vote_round={facts['vote_round']}",
    ]
    if facts["vote_counts"]:
        counts_str = "，".join(f"{k}: {v}" for k, v in sorted(facts["vote_counts"].items()))
        lines.append(f"- 实测票数统计：{counts_str}")
    if notes.get("summary"):
        lines.extend(["", f"**主持人补充说明**：{notes['summary']}"])
    if facts["user_decisions"]:
        lines.append("- **人工裁决记录（单列）**：")
        for ud in facts["user_decisions"]:
            lines.append(f"  - [事件 #{ud['seq']}] {ud.get('decision', '')}（理由：{ud.get('reason', '')}）")

    lines.extend(["", "## 选项和取舍"])
    if facts["proposals"]:
        for p in facts["proposals"]:
            body = p["body"]
            lines.append(f"### 候选版本 v{p['proposal_rev']} (topic_rev={p['topic_rev']}, sha256={p['digest'][:12]})")
            lines.append(body.get("text", ""))
            if body.get("alternatives"):
                lines.append("- 备选方案：" + "；".join(str(a) for a in body["alternatives"]))
            if body.get("open_items"):
                lines.append("- 未决开放项：" + "；".join(str(o) for o in body["open_items"]))
    else:
        lines.append("- 暂无已形成的候选方案版本（可能处于早期阶段或提前终止）。")
    if notes.get("tradeoffs"):
        lines.append("- 主持人补充取舍：" + "；".join(str(t) for t in notes["tradeoffs"]))

    lines.extend(["", "## 各席位意见和分歧"])
    if facts["latest_ballots"]:
        for b in facts["latest_ballots"]:
            cond = f"；条件：{', '.join(b['conditions'])}" if b["conditions"] else ""
            lines.append(f"- **{b['seat']} 席**（{b['choice']}）：{b['reason']}{cond}")
    else:
        lines.append("- 本场暂无已公开的最终表决记录。")

    if facts["issues"] or facts["snapshots"] or facts["checks"]:
        lines.extend(["", "## 代码与验证"])
        if facts["snapshots"]:
            first_snap = facts["snapshots"][0]
            last_snap = facts["snapshots"][-1]
            lines.append(f"- 基线提交：`{first_snap['baseline_commit']}`")
            lines.append(f"- 最新快照：`{last_snap['snapshot_id']}`（范围完整={bool(last_snap['scope_complete'])}）")
            lines.append(f"- 审查轮次：{facts['review_round']}")
        if facts["issues"]:
            lines.append("- 逐项问题处置：")
            for iss in facts["issues"]:
                lines.append(
                    f"  - [{iss['issue_id']}][{iss['priority']}][{iss['state']}] {iss['path']}:{iss['symbol_or_line']} - {iss['impact']}"
                )
        if facts["checks"]:
            lines.append("- 验证与检查记录：")
            for chk in facts["checks"]:
                lines.append(
                    f"  - `{chk['check_id']}` [{chk['source']}] -> **{chk['status']}** (snapshot={chk['snapshot_id'][:12]}, exit={chk['exit_code']}) {chk['summary_text']}"
                )

    lines.extend(["", "## 下一步"])
    if notes.get("next_steps"):
        for ns in notes["next_steps"]:
            lines.append(f"- {ns}")
    else:
        if facts["outcome"] in ("CONSENSUS", "REVIEW_PASS"):
            lines.append("- 按已达成的结论执行或归档。")
        else:
            lines.append("- 需人工核对未决分歧、缺失证据或授权范围后决定下一步。")
    if notes.get("risks"):
        lines.append("- 残余风险：" + "；".join(str(r) for r in notes["risks"]))
    if notes.get("event_refs"):
        lines.append("- 引用公开事件编号：" + ", ".join(f"#{e}" for e in notes["event_refs"]))

    return "\n".join(lines) + "\n"

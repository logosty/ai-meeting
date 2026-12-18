"""MCP 任务提交 Payload 的严格 JSON Schema 定义（禁止未定义附加权限字段）。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ai_meeting.domain.enums import (
    DeveloperReplyAction,
    ErrorCode,
    IssuePriority,
    ReviewDecision,
    ReviewerDecisionAction,
    TaskKind,
    VoteChoice,
)
from ai_meeting.domain.errors import MeetingError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DraftPayload(StrictModel):
    option: str = Field(min_length=1)
    basis: str = Field(min_length=1)
    tradeoffs: str = Field(default="")
    risks: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    # 排查模板可选区分字段
    facts: list[str] | None = None
    hypotheses: list[str] | None = None
    unverified: list[str] | None = None


class CritiqueItem(StrictModel):
    target_seat: str = Field(min_length=1)
    issue_id: str | None = None
    assessment: str = Field(min_length=1)
    impact: str = Field(default="")
    basis: str = Field(default="")
    blocking: bool = False


class CritiquePayload(StrictModel):
    assessments: list[CritiqueItem] = Field(min_length=1)


class ResponseItem(StrictModel):
    issue_id: str = Field(min_length=1)
    action: str = Field(min_length=1)  # ACCEPT | REBUT | EVIDENCE | DEFER
    reason: str = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)


class RespondPayload(StrictModel):
    responses: list[ResponseItem] = Field(min_length=1)


class ResolveItem(StrictModel):
    issue_id: str = Field(min_length=1)
    decision: str = Field(min_length=1)  # CLOSE | KEEP_OPEN
    reason: str = Field(min_length=1)


class ResolvePayload(StrictModel):
    # 支持单条字段或批量 resolutions 列表
    issue_id: str | None = Field(default=None, min_length=1)
    decision: str | None = Field(default=None, min_length=1)
    reason: str | None = Field(default=None, min_length=1)
    resolutions: list[ResolveItem] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_single_or_batch(self) -> "ResolvePayload":
        has_single = bool(self.issue_id and self.decision and self.reason)
        has_batch = bool(self.resolutions)
        if not has_single and not has_batch:
            raise ValueError("必须提供单条 (issue_id/decision/reason) 或批量 resolutions 列表。")
        return self


class SynthesizePayload(StrictModel):
    text: str = Field(min_length=1)
    alternatives: list[str] = Field(default_factory=list)
    issue_dispositions: list[dict[str, Any]] = Field(default_factory=list)
    open_items: list[str] = Field(default_factory=list)


class VotePayload(StrictModel):
    proposal_rev: int = Field(ge=1)
    digest: str = Field(min_length=1)
    choice: VoteChoice
    reason: str = Field(min_length=1)
    conditions: list[str] = Field(default_factory=list)


class DeveloperReplyItem(StrictModel):
    issue_id: str = Field(min_length=1)
    action: DeveloperReplyAction
    reason: str = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)
    snapshot_id: str | None = None


class ImplementOrAddressPayload(StrictModel):
    summary: str = Field(min_length=1)
    changed_paths: list[str] = Field(default_factory=list)
    replies: list[DeveloperReplyItem] = Field(default_factory=list)
    claimed_checks: list[str] = Field(default_factory=list)


class ReviewFindingInput(StrictModel):
    issue_id: str | None = None
    priority: IssuePriority
    path: str = Field(min_length=1)
    symbol_or_line: str = Field(min_length=1)
    trigger: str = Field(min_length=1)
    impact: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    suggestion: str = Field(min_length=1)


class ReviewerDispositionInput(StrictModel):
    issue_id: str = Field(min_length=1)
    action: ReviewerDecisionAction
    reason: str = Field(min_length=1)


class ReviewPayload(StrictModel):
    snapshot_id: str = Field(min_length=1)
    review_rev: int = Field(ge=1)
    findings: list[ReviewFindingInput] = Field(default_factory=list)
    dispositions: list[ReviewerDispositionInput] = Field(default_factory=list)
    decision: ReviewDecision
    evidence_refs: list[str] = Field(default_factory=list)


class ArbitratePayload(StrictModel):
    issue_id: str = Field(min_length=1)
    assessment: str = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)
    recommendation: str = Field(min_length=1)


class ReportPayload(StrictModel):
    summary: str = Field(min_length=1)
    tradeoffs: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    event_refs: list[int] = Field(default_factory=list)


TASK_PAYLOAD_MODELS: dict[TaskKind, type[StrictModel]] = {
    TaskKind.DRAFT: DraftPayload,
    TaskKind.CRITIQUE: CritiquePayload,
    TaskKind.RESPOND: RespondPayload,
    TaskKind.RESOLVE: ResolvePayload,
    TaskKind.SYNTHESIZE: SynthesizePayload,
    TaskKind.VOTE: VotePayload,
    TaskKind.IMPLEMENT: ImplementOrAddressPayload,
    TaskKind.ADDRESS: ImplementOrAddressPayload,
    TaskKind.REVIEW: ReviewPayload,
    TaskKind.ARBITRATE: ArbitratePayload,
    TaskKind.REPORT: ReportPayload,
}


def validate_task_payload(kind: TaskKind, payload: dict[str, Any], max_bytes: int = 32 * 1024) -> dict[str, Any]:
    """校验任务 payload 大小与严格 Schema，超限或字段非法抛出 INVALID_PAYLOAD。"""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) > max_bytes:
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"提交内容大小为 {len(raw)} 字节，超过单次上限 {max_bytes} 字节，请拆分引用后重提。",
            recovery_action="请精简正文或拆分为引用后重新提交。",
            http_status=400,
        )
    model_cls = TASK_PAYLOAD_MODELS[kind]
    try:
        validated = model_cls.model_validate(payload)
    except ValidationError as exc:
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"任务 {kind.value} 的 payload 校验失败: {exc.errors()[0]['msg']}",
            recovery_action="请严格按照任务返回的 schema 字段格式重新提交。",
            http_status=400,
        ) from exc
    return validated.model_dump()


def get_payload_template(kind: TaskKind, template: str = "general") -> dict[str, Any]:
    """返回紧凑且严格匹配 Schema 的 payload 示例模板，避免模型猜错字段触发无效重试。"""
    templates: dict[TaskKind, dict[str, Any]] = {
        TaskKind.DRAFT: {
            "option": "...",
            "basis": "...",
            "tradeoffs": "",
            "risks": [],
            "unknowns": [],
        },
        TaskKind.CRITIQUE: {
            "assessments": [
                {"target_seat": "B", "assessment": "...", "impact": "", "basis": "", "blocking": False}
            ]
        },
        TaskKind.RESPOND: {
            "responses": [
                {"issue_id": "D1", "action": "ACCEPT|REBUT|EVIDENCE|DEFER", "reason": "...", "evidence_refs": []}
            ]
        },
        TaskKind.RESOLVE: {
            "resolutions": [
                {"issue_id": "D1", "decision": "CLOSE|KEEP_OPEN", "reason": "..."}
            ]
        },
        TaskKind.SYNTHESIZE: {
            "text": "...",
            "alternatives": [],
            "issue_dispositions": [],
            "open_items": [],
        },
        TaskKind.VOTE: {
            "proposal_rev": 1,
            "digest": "<见meta.digest>",
            "choice": "AGREE|AGREE_WITH_CONDITIONS|DISAGREE",
            "reason": "...",
            "conditions": [],
        },
        TaskKind.IMPLEMENT: {
            "summary": "...",
            "changed_paths": [],
            "replies": [],
            "claimed_checks": [],
        },
        TaskKind.ADDRESS: {
            "summary": "...",
            "changed_paths": [],
            "replies": [{"issue_id": "F1", "action": "FIXED|REBUT|DEFER", "reason": "..."}],
            "claimed_checks": [],
        },
        TaskKind.REVIEW: {
            "snapshot_id": "<见meta.snapshot_id>",
            "review_rev": 1,
            "findings": [],
            "dispositions": [],
            "decision": "APPROVE|REQUEST_CHANGES",
            "evidence_refs": [],
        },
        TaskKind.ARBITRATE: {
            "issue_id": "F1",
            "assessment": "...",
            "evidence_refs": [],
            "recommendation": "KEEP|FIX|WITHDRAW|USER_DECIDE",
        },
        TaskKind.REPORT: {
            "summary": "...",
            "tradeoffs": [],
            "risks": [],
            "next_steps": [],
            "event_refs": [],
        },
    }
    tpl = dict(templates[kind])
    if kind == TaskKind.DRAFT and template == "troubleshooting":
        tpl["facts"] = []
        tpl["hypotheses"] = []
        tpl["unverified"] = []
    return tpl

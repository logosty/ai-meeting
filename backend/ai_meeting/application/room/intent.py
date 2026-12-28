"""用户意图、席位提及与主持人解析。"""

from __future__ import annotations

import re
from dataclasses import dataclass

_REVIEW_RE = re.compile(r"(审核|审查|review|代码评审|检视代码|检查.*代码|看下.*代码|看看.*代码|排查.*代码)", re.IGNORECASE)
_DISCUSS_RE = re.compile(r"(主持人|当主持|来主持|牵头|商量|讨论|设计.*方案|制定.*方案|方案出来|头脑风暴|评估.*方案|出个方案|给个方案)", re.IGNORECASE)
_HOST_RE = re.compile(r"([A-Za-z])\s*(?:席位?|号席?)?\s*(?:你)?\s*(?:作为|来当|当|担任|做|是)\s*(?:主持人|主持|牵头)(?![人吗？?])", re.IGNORECASE)
_MENTION_RE = re.compile(r"(?:(?<![A-Za-z0-9_.+-])|(?<=@[A-Za-z]))@([A-Za-z][A-Za-z0-9_-]{0,15})(?![A-Za-z0-9_/-])|([A-Za-z])\s*席(?:位)?")
_PATH_RE = re.compile(r"(?:^|\s)((?:/|\./|\.\./)?[\w.\-/]+(?:\.(?:py|java|ts|tsx|js|jsx|vue|go|rs|sql|md|yml|yaml|json|xml|swift|sh)|/[\w.\-/]+))")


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

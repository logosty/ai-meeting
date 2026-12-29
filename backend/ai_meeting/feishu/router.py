"""飞书消息快捷路由与默认态解析引擎。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

TOOL_PREFIX_RE = re.compile(r"^/(agy|trae|codex|kiro)(?:\s+|$)(.*)$", re.IGNORECASE | re.DOTALL)
USE_PRESET_RE = re.compile(r"^/use\s+(\S+)(?:\s+|$)(.*)$", re.IGNORECASE | re.DOTALL)


@dataclass(slots=True)
class RouteDecision:
    """单条飞书消息的路由决策结果。"""

    channel_id: str
    preset_id: str
    preset_name: str
    seat_hint: str
    route_name: str
    timeout_sec: int
    readonly_guard: bool
    prompt_prefix: str
    user_text: str


def _find_preset(presets: list[dict[str, Any]], token: str) -> dict[str, Any] | None:
    key = (token or "").strip().lower()
    if not key:
        return None
    for p in presets:
        if str(p.get("preset_id") or "").strip().lower() == key:
            return p
    for p in presets:
        if str(p.get("name") or "").strip().lower() == key:
            return p
    for p in presets:
        if key in str(p.get("name") or "").strip().lower():
            return p
    return None


def _find_preset_by_tool(presets: list[dict[str, Any]], tool: str) -> dict[str, Any] | None:
    key = (tool or "").strip().lower()
    for p in presets:
        if str(p.get("tool") or "").strip().lower() == key:
            return p
    return None


def _pick_default_preset(config: dict[str, Any], presets: list[dict[str, Any]]) -> dict[str, Any] | None:
    default_id = str(config.get("default_preset_id") or "").strip()
    if default_id:
        found = _find_preset(presets, default_id)
        if found is not None:
            return found
    return presets[0] if presets else None


def resolve_route(
    *,
    text: str,
    config: dict[str, Any],
    presets: list[dict[str, Any]],
    available_channel_ids: set[str],
    is_readonly_user: bool,
    thread_context: dict[str, Any] | None = None,
) -> RouteDecision:
    """解析默认态、快捷路由规则、临时 CLI/预设覆盖及多轮引用续接。"""
    body = (text or "").strip()
    default_channel = str(config.get("default_channel_id") or "bot").strip() or "bot"
    if default_channel not in available_channel_ids:
        default_channel = "bot" if "bot" in available_channel_ids else "lobby"
    default_timeout = int(config.get("default_timeout_sec") or 300)

    override_preset: dict[str, Any] | None = None
    override_tag = ""

    # 1. 解析临时单次覆盖指令：/use <预设> 或 /agy /trae /codex /kiro
    m_use = USE_PRESET_RE.match(body)
    if m_use:
        token, rest = m_use.group(1), m_use.group(2).strip()
        found = _find_preset(presets, token)
        if found is not None:
            override_preset = found
            override_tag = f"/use {found.get('name') or token}"
            body = rest or body
    else:
        m_tool = TOOL_PREFIX_RE.match(body)
        if m_tool:
            tool_name, rest = m_tool.group(1).lower(), m_tool.group(2).strip()
            found = _find_preset_by_tool(presets, tool_name)
            if found is not None:
                override_preset = found
                override_tag = f"/{tool_name}"
                body = rest or body

    # 2. 匹配启用的快捷路由规则（前缀不区分大小写）
    matched_rule: dict[str, Any] | None = None
    matched_prefix = ""
    lower_body = body.lower()
    for rule in config.get("routes") or []:
        if not isinstance(rule, dict) or not rule.get("enabled", True):
            continue
        for prefix in rule.get("prefixes") or []:
            p = str(prefix or "").strip()
            if not p:
                continue
            if lower_body.startswith(p.lower()):
                # 避免前缀误匹配更长词（允许后接空白、标点或结尾）
                after = body[len(p):]
                if not after or after[0].isspace() or after[0] in (":", "：", ",", "，", "-", "/"):
                    matched_rule = rule
                    matched_prefix = p
                    break
        if matched_rule is not None:
            break

    channel_id = default_channel
    preset = _pick_default_preset(config, presets)
    seat_hint = ""
    route_name = "默认态"
    timeout_sec = default_timeout
    prompt_prefix = ""
    readonly_guard = bool(is_readonly_user)

    if matched_rule is not None:
        route_name = str(matched_rule.get("name") or "快捷路由")
        rule_channel = str(matched_rule.get("channel_id") or "").strip()
        if rule_channel and rule_channel in available_channel_ids:
            channel_id = rule_channel
        rule_preset_id = str(matched_rule.get("preset_id") or "").strip()
        if rule_preset_id:
            found_rp = _find_preset(presets, rule_preset_id)
            if found_rp is not None:
                preset = found_rp
        timeout_sec = int(matched_rule.get("timeout_sec") or default_timeout)
        prompt_prefix = str(matched_rule.get("prompt_prefix") or "").strip()
        if matched_rule.get("readonly_only"):
            readonly_guard = True
        stripped = body[len(matched_prefix):].lstrip(" :：,，")
        if stripped:
            body = stripped
    elif thread_context and isinstance(thread_context, dict):
        # 3. 无显式快捷路由时，若引用回复了机器人的历史消息，沿用原频道与席位续接上下文。
        ctx_channel = str(thread_context.get("channel_id") or "").strip()
        if ctx_channel and ctx_channel in available_channel_ids:
            channel_id = ctx_channel
            seat_hint = str(thread_context.get("seat") or "").strip().upper()
            ctx_preset_id = str(thread_context.get("preset_id") or "").strip()
            if ctx_preset_id:
                found_cp = _find_preset(presets, ctx_preset_id)
                if found_cp is not None:
                    preset = found_cp
            route_name = "多轮续接"

    if override_preset is not None:
        preset = override_preset
        seat_hint = ""
        route_name = f"{route_name} ({override_tag})" if route_name != "默认态" else f"临时切换 {override_tag}"

    preset_id = str(preset.get("preset_id") or "") if preset else ""
    preset_name = str(preset.get("name") or preset_id or "未配置预设") if preset else "未配置预设"

    return RouteDecision(
        channel_id=channel_id,
        preset_id=preset_id,
        preset_name=preset_name,
        seat_hint=seat_hint,
        route_name=route_name,
        timeout_sec=timeout_sec,
        readonly_guard=readonly_guard,
        prompt_prefix=prompt_prefix,
        user_text=body,
    )

"""托管 CLI 消耗统计标准化与 Kiro 本地积分尾读。

@author ganyingle
@date: 2026-12-28 14:53
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_TAIL_BYTES = 65536


def _to_int(value: Any) -> int:
    try:
        if value is None or isinstance(value, bool):
            return 0
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _to_float(value: Any) -> float:
    try:
        if value is None or isinstance(value, bool):
            return 0.0
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _resolve_kiro_messages_path(
    cli_session_id: str,
    *,
    cached_path: Path | None = None,
    kiro_home: Path | None = None,
) -> Path | None:
    """定位 Kiro 本机会话 messages.jsonl 文件。"""
    if cached_path is not None:
        try:
            if cached_path.is_file():
                return cached_path
        except OSError:
            pass
    sid = (cli_session_id or "").strip()
    if not sid:
        return None
    sessions_root = (kiro_home or (Path.home() / ".kiro")) / "sessions"
    if not sessions_root.is_dir():
        return None
    candidates = [sid] if sid.startswith("sess_") else [f"sess_{sid}", sid]
    try:
        for group_dir in sessions_root.iterdir():
            if not group_dir.is_dir():
                continue
            for name in candidates:
                msg_file = group_dir / name / "messages.jsonl"
                if msg_file.is_file():
                    return msg_file
    except OSError:
        return None
    return None


def read_kiro_turn_usage(
    cli_session_id: str,
    *,
    cached_path: Path | None = None,
    kiro_home: Path | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """只读尾扫 Kiro 本地 messages.jsonl，提取最新积分消耗与上下文占比。"""
    if not (cli_session_id or "").strip() and cached_path is None:
        return {}, None
    path = _resolve_kiro_messages_path(
        cli_session_id,
        cached_path=cached_path,
        kiro_home=kiro_home,
    )
    if path is None:
        return {}, cached_path
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > _TAIL_BYTES:
                fh.seek(size - _TAIL_BYTES)
                chunk = fh.read()
                # 从文件中间开始时丢弃首行残片。
                nl = chunk.find(b"\n")
                if nl != -1:
                    chunk = chunk[nl + 1 :]
            else:
                chunk = fh.read()
    except OSError:
        return {}, cached_path

    credits = 0.0
    context_pct = 0.0
    found_credits = False
    found_ctx = False
    for raw_line in reversed(chunk.splitlines()):
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line.decode("utf-8", errors="ignore"))
        except (json.JSONDecodeError, ValueError):
            continue
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        ptype = payload.get("type")
        if not found_credits and ptype == "usage_summary":
            summaries = payload.get("promptTurnSummaries")
            if isinstance(summaries, list) and summaries and isinstance(summaries[0], dict):
                val = _to_float(summaries[0].get("usage"))
                if val > 0:
                    credits = round(val, 4)
                    found_credits = True
        elif not found_ctx and ptype == "session_metadata" and payload.get("key") == "contextUsage":
            val_obj = payload.get("value")
            if isinstance(val_obj, dict):
                val = _to_float(val_obj.get("usagePercentage"))
                if val > 0:
                    context_pct = round(val, 2)
                    found_ctx = True
        if found_credits and found_ctx:
            break

    result: dict[str, Any] = {}
    if credits > 0:
        result["credits"] = credits
    if context_pct > 0:
        result["context_pct"] = context_pct
    return result, path


def normalize_turn_usage(
    tool: str,
    raw: dict[str, Any] | None,
    *,
    cli_session_id: str = "",
    cached_kiro_path: Path | None = None,
    kiro_home: Path | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """将各 CLI 工具的单轮 usage 标准化为统一展示结构。"""
    norm_tool = (tool or "").strip().lower()
    data = raw if isinstance(raw, dict) else {}
    out: dict[str, Any] = {}

    if isinstance(data.get("last"), dict) or (norm_tool == "codex" and data):
        src = data["last"] if isinstance(data.get("last"), dict) else data
        input_tokens = _to_int(src.get("inputTokens"))
        output_tokens = _to_int(src.get("outputTokens"))
        thought_tokens = _to_int(src.get("reasoningOutputTokens"))
        if input_tokens > 0 or output_tokens > 0:
            if input_tokens > 0:
                out["input_tokens"] = input_tokens
            if "cachedInputTokens" in src:
                out["cached_input_tokens"] = _to_int(src.get("cachedInputTokens"))
            if output_tokens > 0:
                out["output_tokens"] = output_tokens
            if thought_tokens > 0:
                out["thought_tokens"] = thought_tokens
            return out, cached_kiro_path

    if "cachedReadTokens" in data or (norm_tool == "agy" and data):
        # Antigravity 的 inputTokens 为未命中缓存的新增输入，总输入需加上 cachedReadTokens。
        cached = _to_int(data.get("cachedReadTokens"))
        uncached = _to_int(data.get("inputTokens"))
        input_tokens = uncached + cached
        output_tokens = _to_int(data.get("outputTokens"))
        thought_tokens = _to_int(data.get("thoughtTokens"))
        if input_tokens > 0 or output_tokens > 0:
            if input_tokens > 0:
                out["input_tokens"] = input_tokens
            out["cached_input_tokens"] = cached
            if output_tokens > 0:
                out["output_tokens"] = output_tokens
            if thought_tokens > 0:
                out["thought_tokens"] = thought_tokens
            return out, cached_kiro_path

    if data and ("inputTokens" in data or "outputTokens" in data):
        input_tokens = _to_int(data.get("inputTokens"))
        output_tokens = _to_int(data.get("outputTokens"))
        thought_tokens = _to_int(data.get("thoughtTokens"))
        if input_tokens > 0 or output_tokens > 0:
            if input_tokens > 0:
                out["input_tokens"] = input_tokens
            if "cachedInputTokens" in data:
                out["cached_input_tokens"] = _to_int(data.get("cachedInputTokens"))
            if output_tokens > 0:
                out["output_tokens"] = output_tokens
            if thought_tokens > 0:
                out["thought_tokens"] = thought_tokens
            return out, cached_kiro_path

    if norm_tool == "kiro":
        return read_kiro_turn_usage(
            cli_session_id,
            cached_path=cached_kiro_path,
            kiro_home=kiro_home,
        )

    return {}, cached_kiro_path


def accumulate_usage(
    total: dict[str, Any],
    turn_usage: dict[str, Any],
    *,
    skipped: bool = False,
) -> dict[str, Any]:
    """将单轮标准化消耗累加到席位会话汇总中（含静默跳过轮次）。"""
    total["turns"] = _to_int(total.get("turns")) + 1
    if skipped:
        total["skip_turns"] = _to_int(total.get("skip_turns")) + 1
    if not turn_usage:
        return total
    for key in ("input_tokens", "output_tokens", "thought_tokens"):
        val = _to_int(turn_usage.get(key))
        if val > 0:
            total[key] = _to_int(total.get(key)) + val
    if "cached_input_tokens" in turn_usage:
        total["cached_input_tokens"] = _to_int(total.get("cached_input_tokens")) + _to_int(
            turn_usage.get("cached_input_tokens")
        )
    if "credits" in turn_usage:
        total["credits"] = round(_to_float(total.get("credits")) + _to_float(turn_usage.get("credits")), 4)
    if "context_pct" in turn_usage:
        total["context_pct"] = _to_float(turn_usage.get("context_pct"))
    return total

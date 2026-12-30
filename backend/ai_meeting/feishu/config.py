"""飞书 Bot 配置定义、默认值、规范化校验与持久化。"""

from __future__ import annotations

import copy
import shutil
import uuid
from typing import Any

FEISHU_CONFIG_SETTING_KEY = "feishu_bot_config"


def detect_lark_cli_bin() -> str:
    """自动探测本机 lark-cli 可执行文件路径。"""
    found = shutil.which("lark-cli")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/lark-cli", "/usr/local/bin/lark-cli"):
        if shutil.which(candidate):
            return candidate
    return "/opt/homebrew/bin/lark-cli"


def default_route_rules() -> list[dict[str, Any]]:
    """内置开源通用快捷路由示例（用户可在界面按需修改频道、预设与提示词）。"""
    return [
        {
            "id": "route-issue-triage",
            "name": "问题排查（只读）",
            "enabled": True,
            "prefixes": ["#排查", "#查问题", "#triage"],
            "channel_id": "",
            "preset_id": "",
            "timeout_sec": 600,
            "readonly_only": True,
            "prompt_prefix": (
                "请进行只读问题排查与分析（禁止修改代码、禁止执行写库或有副作用的操作）。"
                "请在最终回复中给出：根因结论、关键证据、影响面及建议处理步骤。"
            ),
        },
        {
            "id": "route-build-task",
            "name": "长耗时构建任务",
            "enabled": False,
            "prefixes": ["#打包", "#build"],
            "channel_id": "",
            "preset_id": "",
            "timeout_sec": 1200,
            "readonly_only": False,
            "prompt_prefix": (
                "请按项目约定执行构建任务，完成后在最终回复中列出分支/提交、构建结果及产物路径。"
            ),
        },
    ]


def default_feishu_config() -> dict[str, Any]:
    """返回适用于开源分发的飞书 Bot 默认配置（不含个人凭据与白名单）。"""
    return {
        "enabled": False,
        "profile": "ai-bot",
        "bot_name": "AI Meeting 助手",
        "lark_cli_bin": detect_lark_cli_bin(),
        "default_channel_id": "bot",
        "default_preset_id": "",
        "default_timeout_sec": 300,
        "seat_idle_timeout_min": 30,
        "max_reply_chars": 3500,
        "max_message_age_sec": 300,
        "reply_in_thread": False,
        "admin_open_ids": [],
        "readonly_open_ids": [],
        "direct_build_enabled": False,
        "allow_public_build": False,
        "build_open_ids": [],
        "build_prefixes": ["#打包", "/打包", "#build", "/build"],
        "build_script_path": "",
        "build_allowed_envs": ["dev", "beta", "online", "all"],
        "build_default_env": "dev",
        "build_ref_prefix": "origin/",
        "build_timeout_sec": 1200,
        "routes": default_route_rules(),
    }


def _clean_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _clean_int(raw: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, val))


def normalize_route_rule(raw: dict[str, Any], index: int = 0) -> dict[str, Any] | None:
    """规范化单条快捷路由规则。"""
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("id") or "").strip() or f"route-{uuid.uuid4().hex[:8]}"
    name = str(raw.get("name") or "").strip() or f"规则 {index + 1}"
    prefixes_raw = raw.get("prefixes")
    if isinstance(prefixes_raw, str):
        prefixes = _clean_str_list([p.strip() for p in prefixes_raw.replace("，", ",").split(",")])
    else:
        prefixes = _clean_str_list(prefixes_raw)
    return {
        "id": rid,
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "prefixes": prefixes,
        "channel_id": str(raw.get("channel_id") or "").strip(),
        "preset_id": str(raw.get("preset_id") or "").strip(),
        "timeout_sec": _clean_int(raw.get("timeout_sec"), 300, minimum=30, maximum=3600),
        "readonly_only": bool(raw.get("readonly_only", False)),
        "prompt_prefix": str(raw.get("prompt_prefix") or "").strip(),
    }


def normalize_feishu_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """合并并校验飞书 Bot 配置，保证字段完整可用。"""
    base = default_feishu_config()
    if not isinstance(raw, dict):
        return base

    merged = copy.deepcopy(base)
    if "enabled" in raw:
        merged["enabled"] = bool(raw["enabled"])
    if "profile" in raw:
        merged["profile"] = str(raw.get("profile") or "").strip() or "ai-bot"
    if "bot_name" in raw:
        merged["bot_name"] = str(raw.get("bot_name") or "").strip() or "AI Meeting 助手"
    if "lark_cli_bin" in raw:
        merged["lark_cli_bin"] = str(raw.get("lark_cli_bin") or "").strip() or detect_lark_cli_bin()
    if "default_channel_id" in raw:
        merged["default_channel_id"] = str(raw.get("default_channel_id") or "").strip() or "bot"
    if "default_preset_id" in raw:
        merged["default_preset_id"] = str(raw.get("default_preset_id") or "").strip()
    if "default_timeout_sec" in raw:
        merged["default_timeout_sec"] = _clean_int(raw.get("default_timeout_sec"), 300, minimum=30, maximum=3600)
    if "seat_idle_timeout_min" in raw:
        merged["seat_idle_timeout_min"] = _clean_int(raw.get("seat_idle_timeout_min"), 30, minimum=0, maximum=1440)
    if "max_reply_chars" in raw:
        merged["max_reply_chars"] = _clean_int(raw.get("max_reply_chars"), 3500, minimum=500, maximum=15000)
    if "max_message_age_sec" in raw:
        merged["max_message_age_sec"] = _clean_int(raw.get("max_message_age_sec"), 300, minimum=30, maximum=3600)
    if "reply_in_thread" in raw:
        merged["reply_in_thread"] = bool(raw["reply_in_thread"])
    if "admin_open_ids" in raw:
        merged["admin_open_ids"] = _clean_str_list(raw.get("admin_open_ids"))
    if "readonly_open_ids" in raw:
        merged["readonly_open_ids"] = _clean_str_list(raw.get("readonly_open_ids"))
    if "direct_build_enabled" in raw:
        merged["direct_build_enabled"] = bool(raw["direct_build_enabled"])
    if "allow_public_build" in raw:
        merged["allow_public_build"] = bool(raw["allow_public_build"])
    if "build_open_ids" in raw:
        merged["build_open_ids"] = _clean_str_list(raw.get("build_open_ids"))
    if "build_prefixes" in raw:
        prefixes_raw = raw.get("build_prefixes")
        if isinstance(prefixes_raw, str):
            merged["build_prefixes"] = _clean_str_list([p.strip() for p in prefixes_raw.replace("，", ",").split(",")])
        else:
            merged["build_prefixes"] = _clean_str_list(prefixes_raw)
    if "build_script_path" in raw:
        merged["build_script_path"] = str(raw.get("build_script_path") or "").strip()
    if "build_allowed_envs" in raw:
        envs_raw = raw.get("build_allowed_envs")
        if isinstance(envs_raw, str):
            cleaned_envs = _clean_str_list([e.strip().lower() for e in envs_raw.replace("，", ",").split(",")])
        else:
            cleaned_envs = _clean_str_list([str(e or "").strip().lower() for e in (envs_raw or [])]) if isinstance(envs_raw, list) else []
        if cleaned_envs:
            merged["build_allowed_envs"] = cleaned_envs
    if "build_default_env" in raw:
        merged["build_default_env"] = str(raw.get("build_default_env") or "").strip().lower() or "dev"
    if "build_ref_prefix" in raw:
        merged["build_ref_prefix"] = str(raw.get("build_ref_prefix") or "").strip()
    if "build_timeout_sec" in raw:
        merged["build_timeout_sec"] = _clean_int(raw.get("build_timeout_sec"), 1200, minimum=60, maximum=3600)
    if "routes" in raw and isinstance(raw["routes"], list):
        rules: list[dict[str, Any]] = []
        for idx, item in enumerate(raw["routes"]):
            cleaned = normalize_route_rule(item, idx)
            if cleaned is not None:
                rules.append(cleaned)
        merged["routes"] = rules
    return merged

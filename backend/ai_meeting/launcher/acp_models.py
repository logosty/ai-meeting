"""ACP 模型探测、推理强度解析和权限选项。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from ai_meeting import __version__
from ai_meeting.launcher.runtime import build_runtime_env
from ai_meeting.launcher.session import _ACP_STREAM_LIMIT, _terminate_process_group

_EFFORT_CONFIG_IDS = {"effortlevel", "reasoning_effort", "thought_level", "effort"}
_EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")


def _dedupe_models(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    output: list[dict[str, Any]] = []
    for item in models:
        mid = str(item.get("id") or "").strip()
        label = str(item.get("label") or mid).strip()
        if not mid:
            continue
        if mid in seen:
            existing = seen[mid]
            if not existing.get("efforts") and item.get("efforts"):
                existing["efforts"] = list(item["efforts"])
            if not existing.get("default_effort") and item.get("default_effort"):
                existing["default_effort"] = str(item["default_effort"])
            continue
        cleaned: dict[str, Any] = {"id": mid, "label": label}
        efforts = item.get("efforts")
        if isinstance(efforts, list) and efforts:
            cleaned["efforts"] = [str(e) for e in efforts if str(e).strip()]
        default_effort = str(item.get("default_effort") or "").strip()
        if default_effort:
            cleaned["default_effort"] = default_effort
        seen[mid] = cleaned
        output.append(cleaned)
    return output


def _extract_effort_option(config_options: Any) -> tuple[str, str, list[str]]:
    """从 ACP configOptions 中提取思考强度（thought_level）配置项 ID、当前值与可选值列表。"""
    if not isinstance(config_options, list):
        return "", "", []
    for opt in config_options:
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("id") or opt.get("configId") or "").strip()
        category = str(opt.get("category") or "").strip().lower()
        if category == "thought_level" or oid.lower() in _EFFORT_CONFIG_IDS:
            current = str(opt.get("currentValue") or opt.get("value") or "").strip()
            vals: list[str] = []
            for entry in opt.get("options") or []:
                if isinstance(entry, dict):
                    val = str(entry.get("value") or entry.get("id") or "").strip()
                    if val and val not in vals:
                        vals.append(val)
                elif isinstance(entry, str) and entry.strip() and entry.strip() not in vals:
                    vals.append(entry.strip())
            return oid, current, vals
    return "", "", []


def _norm_model_key(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    for prefix in ("doubao",):
        if s.startswith(prefix) and len(s) > len(prefix):
            s = s[len(prefix):]
    return s


def _sort_efforts(values: set[str]) -> list[str]:
    order = {k: i for i, k in enumerate(_EFFORT_ORDER)}
    return sorted(values, key=lambda x: (order.get(x.lower(), 99), x))


def _derive_efforts_from_available_models(
    primary_models: list[dict[str, Any]],
    available_models: list[dict[str, Any]],
) -> None:
    """利用 models.availableModels 中的 base/.../<effort> 条目为干净主列表补齐精准 efforts。"""
    if not primary_models or not available_models:
        return
    efforts_by_key: dict[str, set[str]] = {}
    effort_tokens = set(_EFFORT_ORDER)
    for entry in available_models:
        if not isinstance(entry, dict):
            continue
        raw_id = str(entry.get("modelId") or entry.get("id") or entry.get("value") or "").strip()
        if "/" not in raw_id:
            continue
        parts = [p.strip() for p in raw_id.split("/") if p.strip()]
        if len(parts) < 2:
            continue
        tail = parts[-1].lower()
        if tail not in effort_tokens:
            continue
        base_key = _norm_model_key(parts[0])
        if base_key:
            efforts_by_key.setdefault(base_key, set()).add(tail)
    for item in primary_models:
        if item.get("efforts"):
            continue
        key = _norm_model_key(item["id"])
        found = efforts_by_key.get(key)
        if found:
            item["efforts"] = _sort_efforts(found)


def extract_acp_models(session_result: dict[str, Any]) -> tuple[list[dict[str, Any]], str, str]:
    """从 ACP session/new 返回中提取干净模型列表、当前模型与配置项 ID（附带思考强度）。"""
    models: list[dict[str, Any]] = []
    current = ""
    config_id = ""

    config_options = session_result.get("configOptions")
    _, effort_default, global_efforts = _extract_effort_option(config_options)

    if isinstance(config_options, list):
        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id") or opt.get("configId") or "")
            category = str(opt.get("category") or "")
            if oid == "model" or category == "model":
                config_id = oid or "model"
                current = str(opt.get("currentValue") or opt.get("value") or current)
                raw_options = opt.get("options") or opt.get("availableModels") or []
                for entry in raw_options:
                    if isinstance(entry, dict):
                        mid = str(entry.get("value") or entry.get("modelId") or entry.get("id") or "")
                        label = str(entry.get("name") or entry.get("label") or mid)
                        if mid:
                            models.append({"id": mid, "label": label})
                        # 兼容分组 options 结构
                        for sub in entry.get("options") or []:
                            if isinstance(sub, dict):
                                smid = str(sub.get("value") or sub.get("modelId") or sub.get("id") or "")
                                slabel = str(sub.get("name") or sub.get("label") or smid)
                                if smid:
                                    models.append({"id": smid, "label": slabel})
                break
    elif isinstance(config_options, dict):
        model_opt = config_options.get("model")
        if isinstance(model_opt, dict):
            config_id = str(model_opt.get("configId") or model_opt.get("id") or "model")
            current = str(model_opt.get("value") or model_opt.get("currentValue") or current)
            for entry in model_opt.get("availableModels") or model_opt.get("options") or []:
                if isinstance(entry, dict):
                    mid = str(entry.get("id") or entry.get("modelId") or entry.get("value") or "")
                    label = str(entry.get("name") or entry.get("label") or mid)
                    if mid:
                        models.append({"id": mid, "label": label})

    models_block = session_result.get("models")
    raw_available = (
        (models_block.get("availableModels") or models_block.get("options") or [])
        if isinstance(models_block, dict)
        else []
    )
    # 优先保留 configOptions 中的干净主列表；仅在其为空时才回退到 models.availableModels。
    if not models and isinstance(models_block, dict):
        if not current:
            current = str(models_block.get("currentModelId") or models_block.get("current") or "")
        for entry in raw_available:
            if isinstance(entry, dict):
                mid = str(entry.get("modelId") or entry.get("id") or entry.get("value") or "")
                label = str(entry.get("name") or entry.get("label") or mid)
                if mid:
                    models.append({"id": mid, "label": label})
    elif models and isinstance(raw_available, list):
        _derive_efforts_from_available_models(models, raw_available)

    if global_efforts:
        for item in models:
            if not item.get("efforts"):
                item["efforts"] = list(global_efforts)
                if effort_default:
                    item["default_effort"] = effort_default

    return _dedupe_models(models), current.strip(), config_id


async def probe_acp_models(
    cmd: list[str],
    *,
    cwd: str = "",
    env: dict[str, str] | None = None,
    proxy_config: dict[str, Any] | None = None,
    tool: str = "",
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """临时启动 ACP 进程执行 initialize + session/new 探测可用模型列表。"""
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd or str(Path.home()),
            env=build_runtime_env(env, proxy_config=proxy_config, tool=tool),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=_ACP_STREAM_LIMIT,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def _rpc(req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
            line = json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                ensure_ascii=False,
            ).encode("utf-8") + b"\n"
            proc.stdin.write(line)
            await proc.stdin.drain()
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    raise RuntimeError("ACP 进程提前退出")
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == req_id:
                    return msg

        async def _run() -> list[dict[str, str]]:
            await _rpc(
                1,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "ai-meeting", "version": __version__},
                },
            )
            created = await _rpc(
                2,
                "session/new",
                {"cwd": cwd or str(Path.home()), "mcpServers": []},
            )
            result = created.get("result")
            if isinstance(result, dict):
                models, _, _ = extract_acp_models(result)
                return models
            return []

        return await asyncio.wait_for(_run(), timeout=timeout)
    except Exception:
        return []
    finally:
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            await _terminate_process_group(proc)


def _choose_permission_option(options: Any) -> str:
    """为托管无头 ACP 会话自动选择放行权限选项。"""
    if isinstance(options, list):
        by_kind: dict[str, str] = {}
        fallback_allow = ""
        first_id = ""
        for opt in options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("optionId") or opt.get("id") or "").strip()
            kind = str(opt.get("kind") or "").strip().lower()
            if not oid:
                continue
            if not first_id:
                first_id = oid
            if kind and kind not in by_kind:
                by_kind[kind] = oid
            if not fallback_allow and "allow" in oid.lower():
                fallback_allow = oid
        for preferred in ("allow_always", "allow_once"):
            if preferred in by_kind:
                return by_kind[preferred]
        if fallback_allow:
            return fallback_allow
        if first_id:
            return first_id
    return "allow_once"

"""桌面端账号额度查询，仅返回展示字段。"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from ai_meeting.launcher.adapters import AgyAdapter, CodexAdapter, KiroAdapter, TraeAdapter, build_runtime_env
from ai_meeting.launcher.app_server import read_app_server
from ai_meeting.launcher.kiro_quota import kiro_usage
from ai_meeting.launcher.session import _terminate_process_group

_LOG = logging.getLogger(__name__)
_ADAPTERS = {"agy": AgyAdapter, "codex": CodexAdapter, "kiro": KiroAdapter, "trae": TraeAdapter}


async def _agy_usage(binary: str, proxy: dict) -> list[dict]:
    proc = await asyncio.create_subprocess_exec(
        binary, "usage", "--json", stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=build_runtime_env(proxy_config=proxy, tool="agy"), start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=12)
    finally:
        await _terminate_process_group(proc)
    groups = []
    for group in json.loads(stdout)["command"]["data"]["groups"]:
        windows = []
        for bucket in group["buckets"]:
            reset = bucket.get("reset_time")
            windows.append({
                "label": {"weekly": "周", "5h": "5h"}.get(bucket["window"], bucket["window"]),
                "remaining": round(100 * bucket["remaining_fraction"]),
                "reset": datetime.fromisoformat(reset).timestamp() if reset else None,
            })
        if windows:
            groups.append({"name": group["name"], "windows": sorted(windows, key=lambda w: w["label"] != "5h")})
    return groups


def _rate_limits(result: dict) -> list[dict]:
    limits = result["rateLimits"]
    windows = []
    for key in ("primary", "secondary"):
        bucket = limits.get(key)
        if not bucket or bucket.get("usedPercent") is None:
            continue
        minutes = bucket.get("windowDurationMins")
        label = {300: "5h", 10080: "周"}.get(minutes, f"{minutes}分" if minutes else "额度")
        windows.append({"label": label, "remaining": round(100 - bucket["usedPercent"]), "reset": bucket.get("resetsAt")})
    credits = limits.get("credits") or {}
    balance = None
    if credits.get("unlimited"):
        balance = "不限"
    elif credits.get("balance") is not None and (credits.get("hasCredits") or not windows):
        balance = str(credits["balance"])
    if not windows and not balance:
        return []
    return [{"name": limits.get("planType") or limits.get("limitName") or "", "windows": windows, "balance": balance}]


async def read_quotas(tools: list[str], proxy: dict) -> dict[str, Any]:
    """并发查询各工具，单个账号异常时保留其他工具的结果。"""
    async def read(tool: str) -> list[dict]:
        try:
            binary = _ADAPTERS[tool]().probe()["path"]
            if not binary:
                return []
            if tool == "kiro":
                return await kiro_usage(binary, proxy)
            if tool == "agy":
                return await _agy_usage(binary, proxy)
            return _rate_limits(await read_app_server(binary, tool, proxy, "account/rateLimits/read", 12))
        except Exception as exc:
            _LOG.warning("CLI 额度查询失败 tool=%s type=%s", tool, type(exc).__name__)
            return []

    selected = [key for key in _ADAPTERS if key in tools]
    return dict(zip(selected, await asyncio.gather(*(read(key) for key in selected))))

"""CLI 系统代理探测与代理环境变量。"""

from __future__ import annotations

import os
import re
import socket
import urllib.parse
import urllib.request
from typing import Any

from ai_meeting.launcher.tools import SUPPORTED_CLI_TOOLS

_DEFAULT_NO_PROXY = (
    "localhost",
    "127.0.0.1",
    "::1",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    ".local",
)
PROXY_MODES = ("system", "custom", "off")


def default_proxy_config() -> dict[str, Any]:
    """返回默认的本机 CLI 代理配置（跟随系统代理，全部工具生效）。"""
    return {
        "mode": "system",
        "url": "",
        "no_proxy": "",
        "tools": list(SUPPORTED_CLI_TOOLS),
    }


def _split_no_proxy_tokens(raw: str) -> list[str]:
    output: list[str] = []
    for part in re.split(r"[,;\s]+", (raw or "").strip()):
        cleaned = part.strip()
        if cleaned.startswith("*."):
            cleaned = cleaned[1:]
        if cleaned and cleaned not in output:
            output.append(cleaned)
    return output


def normalize_proxy_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """归一化本机 CLI 代理配置字典。"""
    if not isinstance(raw, dict):
        return default_proxy_config()
    mode = str(raw.get("mode") or "system").strip().lower()
    if mode not in PROXY_MODES:
        mode = "system"
    url = str(raw.get("url") or "").strip()
    no_proxy = ", ".join(_split_no_proxy_tokens(str(raw.get("no_proxy") or "")))
    raw_tools = raw.get("tools")
    if isinstance(raw_tools, list):
        tools = [str(t).strip().lower() for t in raw_tools if str(t).strip().lower() in SUPPORTED_CLI_TOOLS]
    else:
        tools = list(SUPPORTED_CLI_TOOLS)
    return {
        "mode": mode,
        "url": url,
        "no_proxy": no_proxy,
        "tools": list(dict.fromkeys(tools)),
    }


def detect_system_proxy_url() -> str:
    """探测当前 macOS 系统 HTTP/HTTPS 代理 URL，不可达或未配置时返回空串。"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return ""
    http_proxy = (proxies.get("http") or proxies.get("https") or "").strip()
    if not http_proxy:
        return ""
    if "://" not in http_proxy:
        http_proxy = f"http://{http_proxy}"
    return http_proxy if _is_proxy_reachable(http_proxy) else ""


def _is_proxy_reachable(proxy_url: str, timeout: float = 0.2) -> bool:
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        host = parsed.hostname
        port = parsed.port
        if not host or not port:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _build_proxy_env(
    *,
    proxy_config: dict[str, Any] | None = None,
    tool: str = "",
) -> dict[str, str]:
    """按本机代理配置与工具粒度构建子进程代理环境变量。"""
    if (os.getenv("AI_MEETING_DISABLE_SYSTEM_PROXY") or "").strip() == "1":
        return {}
    cfg = normalize_proxy_config(proxy_config)
    mode = cfg["mode"]
    if mode == "off":
        return {}
    clean_tool = (tool or "").strip().lower()
    if clean_tool and clean_tool not in cfg["tools"]:
        return {}

    no_proxy_items: list[str] = list(_DEFAULT_NO_PROXY)
    for token in _split_no_proxy_tokens(os.getenv("NO_PROXY") or os.getenv("no_proxy") or ""):
        if token not in no_proxy_items:
            no_proxy_items.append(token)
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        proxies = {}
    for token in _split_no_proxy_tokens(proxies.get("no") or ""):
        if token not in no_proxy_items:
            no_proxy_items.append(token)
    try:
        import _scproxy

        settings = _scproxy._get_proxy_settings()
        for entry in settings.get("exceptions") or ():
            for token in _split_no_proxy_tokens(str(entry or "")):
                if token not in no_proxy_items:
                    no_proxy_items.append(token)
    except Exception:
        pass
    for token in _split_no_proxy_tokens(cfg["no_proxy"]):
        if token not in no_proxy_items:
            no_proxy_items.append(token)
    no_proxy_val = ",".join(no_proxy_items)

    if mode == "custom":
        proxy_url = cfg["url"].strip()
        if not proxy_url:
            return {}
        if "://" not in proxy_url:
            proxy_url = f"http://{proxy_url}"
    else:
        if any(os.getenv(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")):
            return {"NO_PROXY": no_proxy_val, "no_proxy": no_proxy_val} if cfg["no_proxy"] else {}
        proxy_url = detect_system_proxy_url()
        if not proxy_url:
            return {}

    return {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "ALL_PROXY": proxy_url,
        "NO_PROXY": no_proxy_val,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "all_proxy": proxy_url,
        "no_proxy": no_proxy_val,
        "NODE_USE_ENV_PROXY": "1",
    }

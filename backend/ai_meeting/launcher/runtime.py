"""CLI 可执行文件查找与进程环境。"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

from ai_meeting.launcher.proxy import _build_proxy_env, normalize_proxy_config

DEFAULT_EXTRA_PATHS = (
    str(Path.home() / ".local/bin"),
    str(Path.home() / ".cargo/bin"),
    str(Path.home() / ".volta/bin"),
    str(Path.home() / ".npm-global/bin"),
    str(Path.home() / ".trae/bin"),
    str(Path.home() / ".kiro/bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
)


def _parse_version_key(name: str) -> tuple[int, ...]:
    nums = [int(p) for p in re.findall(r"\d+", name)]
    return tuple(nums)


def _discover_extra_paths() -> list[str]:
    paths = list(DEFAULT_EXTRA_PATHS)
    nvm_versions = Path.home() / ".nvm" / "versions" / "node"
    if nvm_versions.is_dir():
        candidates = sorted(
            (p for p in nvm_versions.iterdir() if (p / "bin").is_dir()),
            key=lambda p: _parse_version_key(p.name),
            reverse=True,
        )
        for cand in candidates:
            paths.append(str(cand / "bin"))
    return paths


def _build_runtime_path() -> str:
    """仅补齐常用 CLI 工具所在目录，避免路径探测触发系统代理检查。"""
    raw_path = os.environ.get("PATH", "")
    parts = [p for p in raw_path.split(os.pathsep) if p]
    for candidate in reversed(_discover_extra_paths()):
        if candidate not in parts:
            parts.insert(0, candidate)
    return os.pathsep.join(parts)


def build_runtime_env(
    extra: dict[str, str] | None = None,
    *,
    proxy_config: dict[str, Any] | None = None,
    tool: str = "",
) -> dict[str, str]:
    """构建补齐常用工具路径与代理配置的子进程环境变量，兼容 GUI App 启动环境。"""
    env = dict(os.environ)
    env["PATH"] = _build_runtime_path()
    proxy_env = _build_proxy_env(proxy_config=proxy_config, tool=tool)
    cfg_mode = normalize_proxy_config(proxy_config)["mode"]
    for key, val in proxy_env.items():
        if cfg_mode == "custom" or key in ("NO_PROXY", "no_proxy"):
            env[key] = val
        else:
            env.setdefault(key, val)
    if extra:
        env.update(extra)
    return env


def resolve_binary(name: str) -> str | None:
    """在补齐后的 PATH 中解析可执行文件路径。"""
    return shutil.which(name, path=_build_runtime_path())


def _resolve_override_binary(env_var: str, *names: str) -> str | None:
    override = (os.getenv(env_var) or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return resolve_binary(override)
    for name in names:
        found = resolve_binary(name)
        if found:
            return found
    return None

"""Codex CLI 适配器。"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from typing import Any

from ai_meeting.launcher.acp_models import _dedupe_models
from ai_meeting.launcher.codex_session import CodexAppServerSession
from ai_meeting.launcher.runtime import _resolve_override_binary
from ai_meeting.launcher.app_server import read_app_server
from ai_meeting.launcher.session import BaseCliAdapter, BasePersistentSession
from ai_meeting.launcher.tools import TOOL_DISPLAY_NAMES

_DEFAULT_CODEX_EFFORTS = ["low", "medium", "high", "xhigh"]
_CODEX_FALLBACK_MODELS: list[dict[str, Any]] = [
    {"id": "default", "label": "默认模型（遵循 Codex 配置）", "efforts": list(_DEFAULT_CODEX_EFFORTS)},
]
_CODEX_INSTALL_HINT = "请先安装 OpenAI Codex CLI（codex）并确认已登录"


class CodexAdapter(BaseCliAdapter):
    """OpenAI Codex CLI (codex) 非交互 JSONL 适配器。"""

    tool = "codex"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_CODEX_BIN", "codex")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "codex",
            "available": bool(path),
            "path": path or "",
            "hint": _CODEX_INSTALL_HINT,
        }

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"codex resume {sid}" if sid else ""

    def _read_local_model_cache(self) -> list[dict[str, Any]]:
        codex_home = Path((os.getenv("CODEX_HOME") or "").strip() or (Path.home() / ".codex")).expanduser()
        models: list[dict[str, Any]] = []

        cache_path = codex_home / "models_cache.json"
        if cache_path.is_file():
            try:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                raw_models = data.get("models") if isinstance(data, dict) else data
                if isinstance(raw_models, list):
                    for entry in raw_models:
                        if not isinstance(entry, dict):
                            continue
                        if str(entry.get("visibility") or "").lower() == "hidden":
                            continue
                        mid = str(entry.get("slug") or entry.get("id") or entry.get("model") or "").strip()
                        label = str(entry.get("display_name") or entry.get("name") or mid).strip()
                        efforts: list[str] = []
                        for lvl in entry.get("supported_reasoning_levels") or []:
                            val = str(lvl.get("effort") if isinstance(lvl, dict) else lvl).strip()
                            if val and val not in efforts:
                                efforts.append(val)
                        default_effort = str(entry.get("default_reasoning_level") or "").strip()
                        if mid:
                            item: dict[str, Any] = {"id": mid, "label": label}
                            if efforts:
                                item["efforts"] = efforts
                            if default_effort:
                                item["default_effort"] = default_effort
                            models.append(item)
            except Exception:
                pass

        deduped = _dedupe_models(models)
        cfg_path = codex_home / "config.toml"
        if cfg_path.is_file():
            try:
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                cfg_model = str(cfg.get("model") or "").strip()
                if cfg_model:
                    matched_idx = next((i for i, m in enumerate(deduped) if m["id"] == cfg_model), None)
                    if matched_idx is not None:
                        deduped.insert(0, deduped.pop(matched_idx))
                    else:
                        deduped.insert(0, {"id": cfg_model, "label": cfg_model})
            except Exception:
                pass

        return deduped

    async def _probe_app_server_models(self, binary: str) -> list[dict[str, str]]:
        try:
            result = await read_app_server(binary, self.tool, self.proxy_config, "model/list", 5)
            items = result.get("data") if isinstance(result, dict) else result
            models: list[dict[str, str]] = []
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    mid = str(entry.get("id") or entry.get("slug") or entry.get("model") or "").strip()
                    label = str(entry.get("displayName") or entry.get("display_name") or entry.get("name") or mid).strip()
                    if mid:
                        models.append({"id": mid, "label": label})
            return _dedupe_models(models)
        except Exception:
            return []

    async def list_models(self) -> list[dict[str, Any]]:
        default_entry = {"id": "default", "label": "默认模型（遵循 Codex 配置）", "efforts": list(_DEFAULT_CODEX_EFFORTS)}
        cached = self._read_local_model_cache()
        if cached:
            return _dedupe_models([default_entry, *cached])
        binary = self._binary()
        if binary:
            probed = await self._probe_app_server_models(binary)
            if probed:
                return _dedupe_models([default_entry, *probed])
        return list(_CODEX_FALLBACK_MODELS)

    async def open_session(
        self,
        *,
        cwd: str,
        model: str,
        effort: str = "",
        session_id: str = "",
        env: dict[str, str] | None = None,
    ) -> BasePersistentSession:
        binary = self._binary()
        if not binary:
            raise RuntimeError(f"未检测到 codex 命令，{_CODEX_INSTALL_HINT}。")
        session = CodexAppServerSession(
            binary=binary,
            cwd=cwd,
            model=model,
            effort=effort,
            session_id=session_id,
            env=env,
            proxy_config=self.proxy_config,
        )
        await session.start()
        return session

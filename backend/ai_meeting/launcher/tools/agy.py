"""Antigravity CLI 适配器。"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from ai_meeting.launcher.acp_models import _sort_efforts, probe_acp_models
from ai_meeting.launcher.acp_session import AcpPersistentSession
from ai_meeting.launcher.runtime import _resolve_override_binary, build_runtime_env
from ai_meeting.launcher.session import BaseCliAdapter, BasePersistentSession
from ai_meeting.launcher.tools import TOOL_DISPLAY_NAMES

_AGY_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")


def _split_agy_model_effort(model_id: str, label: str = "") -> tuple[str, str, str]:
    """将 agy 带强度后缀的模型 ID/名称拆分为基础模型 ID、基础名称与强度。"""
    mid = (model_id or "").strip()
    lbl = (label or mid).strip()
    lower_mid = mid.lower()
    for suffix in _AGY_EFFORT_SUFFIXES:
        token = f"-{suffix}"
        if lower_mid.endswith(token) and len(mid) > len(token):
            base_id = mid[: -len(token)]
            label_match = re.match(rf"^(.*?)\s*\({re.escape(suffix)}\)\s*$", lbl, flags=re.IGNORECASE)
            base_label = label_match.group(1).strip() if label_match else (lbl if not label else base_id)
            if not label_match and lbl.lower().endswith(f" {suffix}"):
                base_label = lbl[: -(len(suffix) + 1)].strip()
            return base_id, base_label or base_id, suffix
    return mid, lbl, ""


class AgyAdapter(BaseCliAdapter):
    """Google Antigravity CLI (agy) 无头适配器。"""

    tool = "agy"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_AGY_BIN", "agy")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "agy",
            "available": bool(path),
            "path": path or "",
            "hint": "请先安装 Antigravity CLI（agy）并确认在 PATH 中",
        }

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"agy --resume {sid}" if sid else ""

    async def list_models(self) -> list[dict[str, Any]]:
        binary = self._binary()
        if not binary:
            return []
        proc = await asyncio.create_subprocess_exec(
            binary,
            "models",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=build_runtime_env(proxy_config=self.proxy_config, tool=self.tool),
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        except TimeoutError:
            return []
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if proc.returncode != 0:
            return await probe_acp_models(
                [binary, "acp", "--dangerously-skip-permissions"],
                proxy_config=self.proxy_config,
                tool=self.tool,
                timeout=15.0,
            )
        grouped: dict[str, dict[str, Any]] = {}
        ordered_ids: list[str] = []
        for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or "\t" not in line:
                continue
            model_id, label = line.split("\t", 1)
            model_id = model_id.strip()
            label = label.strip()
            if not model_id:
                continue
            base_id, base_label, effort = _split_agy_model_effort(model_id, label)
            if effort and base_label == base_id and not re.search(rf"\({re.escape(effort)}\)\s*$", label, flags=re.IGNORECASE):
                # 若标签没有括号强度后缀，避免误拆分不带强度语义的模型。
                base_id, base_label, effort = model_id, label or model_id, ""
            if base_id not in grouped:
                grouped[base_id] = {"id": base_id, "label": base_label or base_id}
                ordered_ids.append(base_id)
            if effort:
                efforts_set = grouped[base_id].setdefault("_efforts", set())
                efforts_set.add(effort)
        models: list[dict[str, Any]] = []
        for bid in ordered_ids:
            entry = grouped[bid]
            efforts_set = entry.pop("_efforts", None)
            if efforts_set:
                entry["efforts"] = _sort_efforts(efforts_set)
            models.append(entry)
        return models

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
            raise RuntimeError("未检测到 agy 命令，请先安装 Antigravity CLI。")
        effective_model = (model or "").strip()
        effective_effort = (effort or "").strip()
        # 兼容旧预设把强度拼在模型 ID 后缀（如 gemini-4-neon-high）。
        base_id, _, suffix = _split_agy_model_effort(effective_model)
        if suffix:
            effective_model = base_id
            if not effective_effort:
                effective_effort = suffix
        session = AcpPersistentSession(
            cmd=[binary, "acp", "--dangerously-skip-permissions"],
            cwd=cwd,
            model=effective_model,
            effort=effective_effort,
            tool_label="Antigravity",
            session_id=session_id,
            env=env,
            proxy_config=self.proxy_config,
            tool=self.tool,
        )
        await session.start()
        return session

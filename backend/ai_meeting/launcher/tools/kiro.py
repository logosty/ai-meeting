"""Kiro CLI 适配器。"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from ai_meeting.launcher.acp_models import _dedupe_models, probe_acp_models
from ai_meeting.launcher.acp_session import AcpPersistentSession
from ai_meeting.launcher.runtime import _resolve_override_binary, build_runtime_env
from ai_meeting.launcher.session import BaseCliAdapter, BasePersistentSession
from ai_meeting.launcher.tools import TOOL_DISPLAY_NAMES

_DEFAULT_KIRO_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
_KIRO_INSTALL_HINT = "请先安装 Kiro CLI（kiro-cli）并确认已登录"


class KiroAdapter(BaseCliAdapter):
    """Kiro CLI (kiro-cli) ACP 适配器，兼容 v2 与 v3。"""

    tool = "kiro"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_KIRO_BIN", "kiro-cli")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "kiro-cli",
            "available": bool(path),
            "path": path or "",
            "hint": _KIRO_INSTALL_HINT,
        }

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"kiro-cli chat --resume-id {sid}" if sid else ""

    async def list_models(self) -> list[dict[str, Any]]:
        binary = self._binary()
        if not binary:
            return []
        default_entry = {"id": "default", "label": "默认模型（遵循 Kiro 配置）", "efforts": list(_DEFAULT_KIRO_EFFORTS)}
        models = await probe_acp_models(
            [binary, "acp"],
            proxy_config=self.proxy_config,
            tool=self.tool,
            timeout=15.0,
        )
        if models:
            return _dedupe_models([default_entry, *models])

        # 回退到 kiro-cli chat --list-models 文本解析
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                binary,
                "chat",
                "--list-models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=build_runtime_env(proxy_config=self.proxy_config, tool=self.tool),
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        except (TimeoutError, Exception):
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            return [default_entry]
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if proc.returncode != 0:
            return [default_entry]
        parsed: list[dict[str, Any]] = []
        for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("-", "=", "Available", "Models", "Model")):
                continue
            if "\t" in line:
                mid, label = line.split("\t", 1)
                parsed.append({"id": mid.strip(), "label": label.strip() or mid.strip(), "efforts": list(_DEFAULT_KIRO_EFFORTS)})
            elif " " in line:
                mid = line.split()[0].lstrip("*-• ").strip()
                if mid and re.match(r"^[A-Za-z0-9._:/-]+$", mid):
                    parsed.append({"id": mid, "label": mid, "efforts": list(_DEFAULT_KIRO_EFFORTS)})
            elif re.match(r"^[A-Za-z0-9._:/-]+$", line):
                parsed.append({"id": line, "label": line, "efforts": list(_DEFAULT_KIRO_EFFORTS)})
        return _dedupe_models([default_entry, *parsed])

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
            raise RuntimeError(f"未检测到 kiro-cli 命令，{_KIRO_INSTALL_HINT}。")
        # 禁止传入 v2 已废弃的 --trust-all-tools/--model，统一经 ACP 协商权限、模型与思考强度以兼容 v2/v3。
        session = AcpPersistentSession(
            cmd=[binary, "acp"],
            cwd=cwd,
            model=model,
            effort=effort,
            tool_label="Kiro",
            session_id=session_id,
            env=env,
            proxy_config=self.proxy_config,
            tool=self.tool,
        )
        await session.start()
        return session

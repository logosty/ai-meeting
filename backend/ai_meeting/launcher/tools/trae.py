"""TRAE CLI 适配器。"""

from __future__ import annotations

from typing import Any

from ai_meeting.launcher.acp_models import _dedupe_models, probe_acp_models
from ai_meeting.launcher.acp_session import AcpPersistentSession
from ai_meeting.launcher.runtime import _resolve_override_binary
from ai_meeting.launcher.session import BaseCliAdapter, BasePersistentSession
from ai_meeting.launcher.tools import TOOL_DISPLAY_NAMES

_DEFAULT_TRAE_EFFORTS = ["low", "medium", "high", "xhigh"]
_TRAE_INSTALL_HINT = (
    "安装命令：sh -c \"$(curl -fsSL https://trae.cn/trae-cli/install_v2.sh)\"；"
    "企业版全员可用，个人版需 Lite/Pro/Pro+/Ultra 会员"
)


class TraeAdapter(BaseCliAdapter):
    """TRAE CLI (traecli) ACP 适配器。"""

    tool = "trae"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_TRAE_BIN", "traecli", "traex", "trae-cli")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "traecli",
            "available": bool(path),
            "path": path or "",
            "hint": _TRAE_INSTALL_HINT,
        }

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"traecli --resume {sid}" if sid else ""

    async def list_models(self) -> list[dict[str, Any]]:
        binary = self._binary()
        if not binary:
            return []
        default_entry = {"id": "default", "label": "默认模型（遵循 TRAE 配置）", "efforts": list(_DEFAULT_TRAE_EFFORTS)}
        models = await probe_acp_models(
            [binary, "--permission-mode", "bypass_permissions", "--yolo", "acp", "serve"],
            env={"RUST_LOG": "error"},
            proxy_config=self.proxy_config,
            tool=self.tool,
            timeout=15.0,
        )
        return _dedupe_models([default_entry, *models])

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
            raise RuntimeError(f"未检测到 traecli 命令，{_TRAE_INSTALL_HINT}。")
        merged_env = dict(env or {})
        merged_env.setdefault("RUST_LOG", "error")
        # --permission-mode 与 --yolo 必须置于 acp serve 子命令之前。
        session = AcpPersistentSession(
            cmd=[binary, "--permission-mode", "bypass_permissions", "--yolo", "acp", "serve"],
            cwd=cwd,
            model=model,
            effort=effort,
            tool_label="TRAE",
            session_id=session_id,
            env=merged_env,
            proxy_config=self.proxy_config,
            tool=self.tool,
        )
        await session.start()
        return session

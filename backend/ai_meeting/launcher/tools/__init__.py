"""受支持的本机 CLI 工具及其显示名称。"""

from __future__ import annotations

SUPPORTED_CLI_TOOLS: tuple[str, ...] = ("agy", "codex", "kiro", "trae")
TOOL_DISPLAY_NAMES: dict[str, str] = {
    "agy": "Antigravity",
    "codex": "Codex",
    "kiro": "Kiro",
    "trae": "TRAE",
}

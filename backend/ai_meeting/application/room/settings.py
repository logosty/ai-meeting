"""工作区与本地 CLI 启动预设。"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


class SettingsMixin:
    """工作区与本地 CLI 启动预设。

    @author ganyingle
    @date: 2026-12-28 12:13
    """

    @staticmethod
    def _validate_directory(raw_path: str) -> str:
        """校验并规范化可选的本地工作区目录。"""
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return ""
        resolved = Path(cleaned).expanduser().resolve()
        if not resolved.is_dir():
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"目录不存在或不可访问：{resolved}",
                retryable=False,
                http_status=400,
            )
        return str(resolved)

    def set_channel_workspace(self, *, channel_id: str, workspace_path: str = "") -> dict[str, Any]:
        """设置或清空频道默认工作区目录。"""
        resolved = self._validate_directory(workspace_path)
        with self.db.write() as conn:
            self._ensure_channel_in_tx(conn, channel_id)
            conn.execute(
                "UPDATE chat_channels SET workspace_path = ? WHERE channel_id = ?",
                (resolved, channel_id),
            )
        return {"ok": True, "channel_id": channel_id, "workspace_path": resolved}

    def get_global_workspace(self) -> str:
        """读取全局默认工作区目录。"""
        with self.db.read() as conn:
            return self._read_global_workspace(conn)

    @staticmethod
    def _read_global_workspace(conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'default_workspace'").fetchone()
        return str(row["value"] or "") if row is not None else ""

    def set_global_workspace(self, *, workspace_path: str = "") -> dict[str, Any]:
        """设置或清空全局默认工作区目录。"""
        resolved = self._validate_directory(workspace_path)
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO app_settings(key, value, updated_at)
                VALUES ('default_workspace', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (resolved, now),
            )
        return {"ok": True, "workspace_path": resolved}

    @staticmethod
    def _preset_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "preset_id": row["preset_id"],
            "name": row["name"],
            "tool": row["tool"],
            "model": row["model"],
            "effort": row["effort"],
            "display_name": row["display_name"],
            "default_cwd": row["default_cwd"],
            "sort_order": row["sort_order"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_cli_presets(self) -> list[dict[str, Any]]:
        """返回按排序排列的本机 CLI 启动预设列表。"""
        with self.db.read() as conn:
            return self._read_cli_presets(conn)

    def _read_cli_presets(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM cli_presets ORDER BY sort_order ASC, created_at ASC"
        ).fetchall()
        return [self._preset_row_to_dict(r) for r in rows]

    def get_cli_preset(self, preset_id: str) -> dict[str, Any] | None:
        """按 ID 获取单个 CLI 启动预设。"""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM cli_presets WHERE preset_id = ?",
                ((preset_id or "").strip(),),
            ).fetchone()
        return self._preset_row_to_dict(row) if row is not None else None

    def save_cli_preset(
        self,
        *,
        preset_id: str = "",
        name: str,
        tool: str = "agy",
        model: str,
        effort: str = "",
        display_name: str = "",
        default_cwd: str = "",
        sort_order: int = 100,
    ) -> dict[str, Any]:
        """新增或更新本机 CLI 启动预设。"""
        clean_name = (name or "").strip()
        clean_tool = (tool or "agy").strip().lower()
        clean_model = (model or "").strip()
        clean_effort = (effort or "").strip().lower()
        clean_display = (display_name or "").strip()
        if not clean_name:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "预设名称不能为空。", http_status=400)
        if len(clean_name) > 40:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "预设名称最多 40 个字符。", http_status=400)
        from ai_meeting.launcher.adapters import SUPPORTED_CLI_TOOLS

        if clean_tool not in SUPPORTED_CLI_TOOLS:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"暂不支持工具类型：{clean_tool}", http_status=400)
        if not clean_model:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "模型 ID 不能为空。", http_status=400)
        resolved_cwd = self._validate_directory(default_cwd)
        pid = (preset_id or "").strip() or f"{clean_tool}-{uuid.uuid4().hex[:8]}"
        now = self.clock.now().isoformat()
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO cli_presets(
                    preset_id, name, tool, model, effort, display_name, default_cwd,
                    sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(preset_id) DO UPDATE SET
                    name = excluded.name,
                    tool = excluded.tool,
                    model = excluded.model,
                    effort = excluded.effort,
                    display_name = excluded.display_name,
                    default_cwd = excluded.default_cwd,
                    sort_order = excluded.sort_order,
                    updated_at = excluded.updated_at
                """,
                (
                    pid, clean_name, clean_tool, clean_model, clean_effort,
                    clean_display, resolved_cwd, int(sort_order), now, now,
                ),
            )
            row = conn.execute("SELECT * FROM cli_presets WHERE preset_id = ?", (pid,)).fetchone()
        return {"ok": True, "preset": self._preset_row_to_dict(row)}

    def delete_cli_preset(self, *, preset_id: str) -> dict[str, Any]:
        """删除指定 CLI 启动预设。"""
        pid = (preset_id or "").strip()
        if not pid:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "preset_id 不能为空。", http_status=400)
        with self.db.write() as conn:
            cursor = conn.execute("DELETE FROM cli_presets WHERE preset_id = ?", (pid,))
            if cursor.rowcount == 0:
                raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "预设不存在。", http_status=404)
        return {"ok": True, "preset_id": pid, "deleted": True}

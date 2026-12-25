"""托管 CLI Worker 注册表与对外编排接口。"""

from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path
from typing import Any

from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.launcher.adapters import (
    TOOL_DISPLAY_NAMES,
    AgyAdapter,
    BaseCliAdapter,
    CodexAdapter,
    KiroAdapter,
    TraeAdapter,
)
from ai_meeting.launcher.worker import SeatWorker


class LauncherManager:
    """管理所有通过 App 唤起的托管 CLI 席位。"""

    def __init__(self, *, chat: ChatRoomService, config: AppConfig) -> None:
        self.chat = chat
        self.config = config
        self.adapters: dict[str, BaseCliAdapter] = {
            "agy": AgyAdapter(),
            "codex": CodexAdapter(),
            "kiro": KiroAdapter(),
            "trae": TraeAdapter(),
        }
        self._workers: dict[str, SeatWorker] = {}

    def list_tools(self) -> dict[str, dict[str, Any]]:
        """探测所有已注册 CLI 工具的可用性。"""
        return {name: adapter.probe() for name, adapter in self.adapters.items()}

    async def list_models(self, *, tool: str = "agy") -> dict[str, Any]:
        """获取指定 CLI 工具的可用模型列表。"""
        adapter = self.adapters.get((tool or "agy").strip().lower())
        if adapter is None:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"暂不支持工具类型：{tool}", http_status=400)
        models = await adapter.list_models()
        return {"ok": True, "tool": adapter.tool, "models": models}

    def _resolve_cwd(self, *, channel_id: str, preset: dict[str, Any], explicit_cwd: str = "") -> str:
        channel_ws = ""
        with self.chat.db.read() as conn:
            row = conn.execute(
                "SELECT workspace_path FROM chat_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if row is not None:
                channel_ws = str(row["workspace_path"] or "")
        global_ws = self.chat.get_global_workspace()
        candidate = (
            (explicit_cwd or "").strip()
            or channel_ws
            or global_ws
            or str(preset.get("default_cwd") or "")
        )
        resolved = Path(candidate).expanduser().resolve() if candidate else Path.home().resolve()
        if not resolved.is_dir():
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"工作区目录不存在：{resolved}",
                retryable=False,
                http_status=400,
            )
        return str(resolved)

    async def sync_channel_workspace(self, channel_id: str) -> int:
        """同步指定频道在线托管成员的工作区目录并重建常驻 CLI 会话。"""
        reloaded = 0
        for worker in list(self._workers.values()):
            if worker.channel_id != channel_id:
                continue
            new_cwd = self._resolve_cwd(channel_id=channel_id, preset=worker.preset)
            if await worker.switch_workspace(new_cwd):
                reloaded += 1
        return reloaded

    async def sync_global_workspace(self) -> int:
        """同步所有继承全局默认工作区的在线托管成员。"""
        reloaded = 0
        for worker in list(self._workers.values()):
            new_cwd = self._resolve_cwd(channel_id=worker.channel_id, preset=worker.preset)
            if await worker.switch_workspace(new_cwd):
                reloaded += 1
        return reloaded

    async def spawn_seat(
        self,
        *,
        channel_id: str,
        preset_id: str,
        seat: str = "",
        cwd: str = "",
    ) -> dict[str, Any]:
        """按预设一键拉起托管 CLI 席位并开始静默待命。"""
        preset = self.chat.get_cli_preset(preset_id)
        if preset is None:
            raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "CLI 预设不存在。", http_status=404)
        adapter = self.adapters.get(preset["tool"])
        if adapter is None:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"暂不支持工具类型：{preset['tool']}",
                http_status=400,
            )
        probe = adapter.probe()
        if not probe["available"]:
            binary_name = probe.get("binary") or preset["tool"]
            hint = str(probe.get("hint") or "").strip()
            message = f"未检测到 {binary_name} 命令，请先安装并确认在 PATH 中。"
            if hint:
                message = f"未检测到 {binary_name} 命令。{hint}"
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                message,
                http_status=400,
            )

        resolved_cwd = self._resolve_cwd(channel_id=channel_id, preset=preset, explicit_cwd=cwd)
        tool_label = TOOL_DISPLAY_NAMES.get(preset["tool"], preset["tool"].upper())
        preset_name = str(preset.get("name") or "").strip()
        default_display = tool_label if (not preset_name or preset_name.lower() == tool_label.lower()) else f"{tool_label} ({preset_name})"
        display_name = (preset.get("display_name") or "").strip() or default_display

        norm_seat = (seat or "").strip().upper()
        joined = await self.chat.join_channel(
            channel_id=channel_id,
            seat=norm_seat,
            display_name=display_name,
            adapter_type="managed_cli",
        )
        assigned_seat = joined["seat"]
        member_id = joined["member_id"]
        binding = joined["binding"]

        # 替换同频道同席位的旧托管 Worker，避免重复等待或子进程残留。
        for existing_id, existing in list(self._workers.items()):
            if existing.channel_id == channel_id and existing.seat == assigned_seat and existing_id != member_id:
                existing.stop()
                self._workers.pop(existing_id, None)

        session = f"managed-{member_id}-{secrets.token_hex(4)}"
        worker = SeatWorker(
            chat=self.chat,
            data_dir=self.config.data_dir,
            channel_id=channel_id,
            seat=assigned_seat,
            member_id=member_id,
            binding=binding,
            session=session,
            display_name=display_name,
            preset=preset,
            cwd=resolved_cwd,
            adapter=adapter,
        )
        self._workers[member_id] = worker
        task = worker.start()
        task.add_done_callback(lambda _: self._workers.pop(member_id, None))
        return {
            "ok": True,
            "channel_id": channel_id,
            "seat": assigned_seat,
            "member_id": member_id,
            "display_name": display_name,
            "preset_id": preset["preset_id"],
            "cwd": resolved_cwd,
        }

    def stop_turn(self, *, member_id: str) -> dict[str, Any]:
        """停止指定托管成员当前正在执行的轮次。"""
        worker = self._workers.get((member_id or "").strip())
        if worker is None:
            raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "该席位不是当前托管中的 CLI 成员。", http_status=404)
        stopped = worker.stop_turn()
        return {"ok": True, "member_id": member_id, "stopped": stopped}

    def stop_member(self, member_id: str) -> None:
        worker = self._workers.pop(member_id, None)
        if worker is not None:
            worker.stop()

    def stop_seat(self, channel_id: str, seat: str) -> None:
        norm_seat = (seat or "").strip().upper()
        for mid, worker in list(self._workers.items()):
            if worker.channel_id == channel_id and worker.seat == norm_seat:
                worker.stop()
                self._workers.pop(mid, None)

    def stop_channel(self, channel_id: str) -> None:
        for mid, worker in list(self._workers.items()):
            if worker.channel_id == channel_id:
                worker.stop()
                self._workers.pop(mid, None)

    async def shutdown(self, *, leave_seats: bool = True) -> None:
        workers = list(self._workers.values())
        self._workers.clear()
        tasks = []
        for worker in workers:
            worker.stop()
            if worker._task is not None:
                tasks.append(worker._task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if leave_seats:
            for worker in workers:
                try:
                    await self.chat.leave_channel(
                        channel_id=worker.channel_id,
                        binding=worker.binding,
                    )
                except MeetingError:
                    pass

    def read_logs(self, *, member_id: str, limit: int = 80) -> dict[str, Any]:
        """读取指定托管成员的结构化执行日志末尾。"""
        mid = (member_id or "").strip()
        if not mid or "/" in mid or ".." in mid:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "无效的 member_id。", http_status=400)
        worker = self._workers.get(mid)
        log_path = worker.log_path if worker is not None else (self.config.data_dir / "launcher_logs" / f"{mid}.jsonl")
        entries: list[dict[str, Any]] = []
        if log_path.is_file():
            clamped = max(1, min(int(limit), 300))
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-clamped:]
            for line in lines:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return {
            "ok": True,
            "member_id": mid,
            "cwd": worker.cwd if worker is not None else "",
            "cli_session_id": worker.cli_session_id if worker is not None else "",
            "resume_command": (
                worker.adapter.resume_command(worker.cli_session_id) if worker is not None else ""
            ),
            "running": worker.running if worker is not None else False,
            "entries": entries,
        }

    def enrich_status(self, status: dict[str, Any]) -> dict[str, Any]:
        """为管理窗口状态视图补充 CLI 工具探测和托管成员运行态。"""
        status["launcher_tools"] = self.list_tools()
        for member in status.get("online_members", []):
            mid = member.get("member_id")
            if not mid:
                continue
            worker = self._workers.get(mid)
            if worker is None:
                continue
            member["managed"] = worker.status_dict()
            member["listening"] = True
            if worker.running:
                member["status"] = "WORKING"
        return status

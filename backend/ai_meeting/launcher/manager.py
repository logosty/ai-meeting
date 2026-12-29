"""托管 CLI Worker 注册表与对外编排接口。"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_meeting.application.chatroom import ChatRoomService, normalize_seat_tags
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.launcher.adapters import (
    PROXY_MODES,
    TOOL_DISPLAY_NAMES,
    AgyAdapter,
    BaseCliAdapter,
    CodexAdapter,
    KiroAdapter,
    TraeAdapter,
    default_proxy_config,
    detect_system_proxy_url,
    normalize_proxy_config,
)
from ai_meeting.launcher.worker import SeatWorker
from ai_meeting.storage.logs import tail_lines

MODEL_CACHE_TTL_SECONDS = 5 * 3600
MODEL_CACHE_SETTING_KEY = "cli_models_cache"
PROXY_CONFIG_SETTING_KEY = "cli_proxy_config"


def _fd_wrapup_idle_seconds() -> float:
    raw = (os.getenv("AI_MEETING_FD_WRAPUP_IDLE_SECONDS") or "8.0").strip()
    try:
        return max(0.05, float(raw))
    except ValueError:
        return 8.0


def _fd_monitor_interval() -> float:
    raw = (os.getenv("AI_MEETING_FD_MONITOR_INTERVAL") or "1.0").strip()
    try:
        return max(0.05, float(raw))
    except ValueError:
        return 1.0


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
        self._models_cache: dict[str, list[dict[str, Any]]] = {}
        self._models_updated_at: float = 0.0
        self._models_lock = asyncio.Lock()
        self._models_bg_task: asyncio.Task[None] | None = None
        self._fd_monitor_task: asyncio.Task[None] | None = None
        self._wrapup_triggered_after_seq: dict[str, int] = {}
        self._wrapup_tasks: set[asyncio.Task[bool]] = set()
        self._detected_proxy = ""
        self._proxy_expires = 0.0
        self._proxy_lock = asyncio.Lock()
        self._proxy_config: dict[str, Any] = default_proxy_config()
        self._load_models_cache()
        self._load_proxy_config()

    def _apply_proxy_config_to_adapters(self) -> None:
        for adapter in self.adapters.values():
            adapter.proxy_config = dict(self._proxy_config)

    def _load_proxy_config(self) -> None:
        try:
            with self.chat.db.read() as conn:
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = ?",
                    (PROXY_CONFIG_SETTING_KEY,),
                ).fetchone()
            if row is not None and row["value"]:
                self._proxy_config = normalize_proxy_config(json.loads(str(row["value"])))
        except Exception:
            self._proxy_config = default_proxy_config()
        self._apply_proxy_config_to_adapters()

    def get_proxy_config(self) -> dict[str, Any]:
        """返回当前本机 CLI 代理配置。"""
        return dict(self._proxy_config)

    def set_proxy_config(
        self,
        *,
        mode: str = "system",
        url: str = "",
        no_proxy: str = "",
        tools: list[str] | None = None,
    ) -> dict[str, Any]:
        """校验并持久化本机 CLI 代理配置，立即同步到全部适配器。"""
        clean_mode = (mode or "system").strip().lower()
        if clean_mode not in PROXY_MODES:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"不支持的代理模式：{mode}",
                http_status=400,
            )
        clean_url = (url or "").strip()
        if clean_mode == "custom" and not clean_url:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                "自定义代理模式下必须填写代理地址。",
                http_status=400,
            )
        normalized = normalize_proxy_config(
            {
                "mode": clean_mode,
                "url": clean_url,
                "no_proxy": no_proxy,
                "tools": tools if tools is not None else self._proxy_config.get("tools"),
            }
        )
        now = datetime.now(timezone.utc).isoformat()
        with self.chat.db.write() as conn:
            conn.execute(
                """
                INSERT INTO app_settings(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (PROXY_CONFIG_SETTING_KEY, json.dumps(normalized, ensure_ascii=False), now),
            )
        self._proxy_config = normalized
        self._apply_proxy_config_to_adapters()
        return {"ok": True, "proxy_config": dict(normalized)}

    def _load_models_cache(self) -> None:
        try:
            with self.chat.db.read() as conn:
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = ?",
                    (MODEL_CACHE_SETTING_KEY,),
                ).fetchone()
            if row is None or not row["value"]:
                return
            payload = json.loads(str(row["value"]))
            if not isinstance(payload, dict):
                return
            tools = payload.get("tools")
            if isinstance(tools, dict):
                self._models_cache = {
                    str(k): list(v)
                    for k, v in tools.items()
                    if isinstance(v, list)
                }
            updated_at = payload.get("updated_at")
            if isinstance(updated_at, (int, float)):
                self._models_updated_at = float(updated_at)
        except Exception:
            pass

    def _save_models_cache(self) -> None:
        try:
            payload = json.dumps(
                {"updated_at": self._models_updated_at, "tools": self._models_cache},
                ensure_ascii=False,
            )
            now = datetime.now(timezone.utc).isoformat()
            with self.chat.db.write() as conn:
                conn.execute(
                    """
                    INSERT INTO app_settings(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (MODEL_CACHE_SETTING_KEY, payload, now),
                )
        except Exception:
            pass

    async def refresh_all_models(self) -> dict[str, Any]:
        """并行刷新全部已安装 CLI 工具的模型列表并持久化缓存。"""
        async with self._models_lock:
            targets = [
                (name, adapter)
                for name, adapter in self.adapters.items()
                if adapter.probe().get("available")
            ]

            async def _fetch(name: str, adapter: BaseCliAdapter) -> tuple[str, list[dict[str, Any]] | None]:
                try:
                    return name, await adapter.list_models()
                except Exception:
                    return name, None

            results = await asyncio.gather(*(_fetch(name, adapter) for name, adapter in targets)) if targets else []
            for name, models in results:
                if models is None:
                    continue
                if models or name not in self._models_cache:
                    self._models_cache[name] = models
            self._models_updated_at = time.time()
            self._save_models_cache()
            return {
                "ok": True,
                "tool": "all",
                "models_by_tool": {k: list(v) for k, v in self._models_cache.items()},
                "updated_at": self._models_updated_at,
            }

    async def _models_refresh_loop(self) -> None:
        try:
            await self.refresh_all_models()
            while True:
                await asyncio.sleep(MODEL_CACHE_TTL_SECONDS)
                await self.refresh_all_models()
        except asyncio.CancelledError:
            pass

    async def check_free_discussion_convergence(self) -> int:
        """检查各频道自由讨论是否静默收敛，必要时触发主持人补发终结结论。"""
        by_channel: dict[str, list[SeatWorker]] = {}
        for worker in list(self._workers.values()):
            if worker.stopped:
                continue
            by_channel.setdefault(worker.channel_id, []).append(worker)
        if not by_channel:
            return 0
        idle_threshold = _fd_wrapup_idle_seconds()
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        triggered = 0
        for channel_id, workers in by_channel.items():
            if any(w.running or w.debouncing or w._turn_lock.locked() for w in workers):
                continue
            managed_seats = [w.seat for w in workers]
            state = self.chat.get_free_discussion_convergence_state(
                channel_id=channel_id,
                managed_seats=managed_seats,
            )
            if not state.get("eligible"):
                continue
            latest_seq = int(state["latest_seq"])
            if latest_seq <= self._wrapup_triggered_after_seq.get(channel_id, 0):
                continue
            host_seat = str(state["host_seat"])
            host_worker = next((w for w in workers if w.seat.upper() == host_seat.upper()), None)
            if host_worker is None:
                continue
            latest_ts_raw = str(state.get("latest_created_at") or "")
            if latest_ts_raw:
                try:
                    latest_dt = datetime.fromisoformat(latest_ts_raw.replace("Z", "+00:00"))
                    if (now_utc - latest_dt).total_seconds() < idle_threshold:
                        continue
                except ValueError:
                    pass
            last_done = max((w.last_turn_finished_at for w in workers), default=0.0)
            if last_done > 0 and (now_mono - last_done) < idle_threshold:
                continue
            self._wrapup_triggered_after_seq[channel_id] = latest_seq
            task = asyncio.create_task(
                host_worker.run_wrapup_turn(latest_seq=latest_seq),
                name=f"fd-wrapup-{channel_id}-{latest_seq}",
            )
            self._wrapup_tasks.add(task)
            task.add_done_callback(self._wrapup_tasks.discard)
            triggered += 1
        return triggered

    async def _fd_monitor_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_fd_monitor_interval())
                try:
                    await self.check_free_discussion_convergence()
                except Exception:
                    pass
        except asyncio.CancelledError:
            pass

    def start_background_tasks(self) -> None:
        """启动后台静默模型预热、5 小时定期刷新与自由讨论收敛监听任务。"""
        if self._models_bg_task is None or self._models_bg_task.done():
            self._models_bg_task = asyncio.create_task(
                self._models_refresh_loop(),
                name="cli-models-refresh-loop",
            )
        if self._fd_monitor_task is None or self._fd_monitor_task.done():
            self._fd_monitor_task = asyncio.create_task(
                self._fd_monitor_loop(),
                name="fd-convergence-monitor",
            )

    def list_tools(self) -> dict[str, dict[str, Any]]:
        """探测所有已注册 CLI 工具的可用性。"""
        return {name: adapter.probe() for name, adapter in self.adapters.items()}

    def list_available_presets(self) -> dict[str, Any]:
        """返回本机已安装工具对应的精简 CLI 预设列表，供主持人 am presets 选择。"""
        tools = self.list_tools()
        available_tools = {name for name, info in tools.items() if info.get("available")}
        items: list[dict[str, Any]] = []
        for p in self.chat.list_cli_presets():
            tool = str(p.get("tool") or "").strip().lower()
            if tool not in available_tools:
                continue
            item: dict[str, Any] = {
                "preset_id": p["preset_id"],
                "name": p["name"],
                "tool": tool,
                "model": p["model"],
            }
            if p.get("effort"):
                item["effort"] = p["effort"]
            if p.get("display_name"):
                item["display_name"] = p["display_name"]
            items.append(item)
        return {"ok": True, "presets": items}

    def _resolve_preset(self, preset_ref: str) -> dict[str, Any]:
        """支持按 preset_id、预设名、显示名、工具名或唯一子串解析 CLI 预设。"""
        ref = (preset_ref or "").strip()
        presets = self.chat.list_cli_presets()
        available_names = ", ".join(p["name"] for p in presets) or "（无）"
        if not ref:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"请指定预设名称或 ID。当前可用：{available_names}",
                http_status=400,
            )
        exact_id = next((p for p in presets if p["preset_id"] == ref), None)
        if exact_id is not None:
            return exact_id
        ref_lower = ref.lower()
        exact_name = [
            p for p in presets
            if str(p.get("name") or "").strip().lower() == ref_lower
            or str(p.get("display_name") or "").strip().lower() == ref_lower
        ]
        if len(exact_name) == 1:
            return exact_name[0]
        if len(exact_name) > 1:
            matched = ", ".join(f"{p['name']}({p['preset_id']})" for p in exact_name)
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"预设名称「{ref}」存在多个匹配，请使用 preset_id：{matched}",
                http_status=400,
            )
        by_tool = [p for p in presets if str(p.get("tool") or "").strip().lower() == ref_lower]
        if by_tool:
            return by_tool[0]
        substr = [p for p in presets if ref_lower in str(p.get("name") or "").strip().lower()]
        if len(substr) == 1:
            return substr[0]
        if len(substr) > 1:
            matched = ", ".join(f"{p['name']}({p['preset_id']})" for p in substr)
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"预设关键词「{ref}」匹配到多个预设，请写全名或 preset_id：{matched}",
                http_status=400,
            )
        raise MeetingError(
            ErrorCode.ROOM_NOT_FOUND,
            f"未找到 CLI 预设「{ref}」。可用预设：{available_names}",
            http_status=404,
        )

    async def list_models(self, *, tool: str = "", refresh: bool = False) -> dict[str, Any]:
        """获取模型列表：默认优先命中持久化缓存，refresh=True 时触发实时刷新。"""
        clean_tool = (tool or "").strip().lower()
        if not clean_tool or clean_tool == "all":
            if refresh:
                return await self.refresh_all_models()
            return {
                "ok": True,
                "tool": "all",
                "models_by_tool": {k: list(v) for k, v in self._models_cache.items()},
                "updated_at": self._models_updated_at,
            }

        adapter = self.adapters.get(clean_tool)
        if adapter is None:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"暂不支持工具类型：{tool}", http_status=400)

        cache_fresh = (
            clean_tool in self._models_cache
            and self._models_updated_at > 0
            and (time.time() - self._models_updated_at) < MODEL_CACHE_TTL_SECONDS
        )
        if not refresh and cache_fresh:
            return {
                "ok": True,
                "tool": adapter.tool,
                "models": list(self._models_cache[clean_tool]),
                "models_by_tool": {k: list(v) for k, v in self._models_cache.items()},
                "updated_at": self._models_updated_at,
            }

        async with self._models_lock:
            models = await adapter.list_models()
            if models or clean_tool not in self._models_cache:
                self._models_cache[clean_tool] = models
            self._models_updated_at = time.time()
            self._save_models_cache()
            return {
                "ok": True,
                "tool": adapter.tool,
                "models": list(self._models_cache.get(clean_tool, [])),
                "models_by_tool": {k: list(v) for k, v in self._models_cache.items()},
                "updated_at": self._models_updated_at,
            }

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
        targets = [
            (worker, self._resolve_cwd(channel_id=channel_id, preset=worker.preset))
            for worker in list(self._workers.values())
            if worker.channel_id == channel_id
        ]
        if not targets:
            return 0
        results = await asyncio.gather(*(w.switch_workspace(c) for w, c in targets))
        return sum(1 for changed in results if changed)

    async def sync_global_workspace(self) -> int:
        """同步所有继承全局默认工作区的在线托管成员。"""
        targets = [
            (worker, self._resolve_cwd(channel_id=worker.channel_id, preset=worker.preset))
            for worker in list(self._workers.values())
        ]
        if not targets:
            return 0
        results = await asyncio.gather(*(w.switch_workspace(c) for w, c in targets))
        return sum(1 for changed in results if changed)

    async def spawn_seat(
        self,
        *,
        channel_id: str,
        preset_id: str,
        seat: str = "",
        cwd: str = "",
        binding: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """按预设一键拉起托管 CLI 席位并开始静默待命（传 binding 时按主持人权限与开关校验）。"""
        spawned_by = ""
        if binding:
            host = self.chat.verify_host_binding(channel_id=channel_id, binding=binding)
            with self.chat.db.read() as conn:
                allow = self.chat._get_allow_host_spawn(conn, channel_id)
            if not allow:
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    "当前频道已关闭「允许主持自动拉起」，请在频道详情中开启后再试。",
                    retryable=False,
                    http_status=403,
                )
            spawned_by = host["seat"]

        preset = self._resolve_preset(preset_id)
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

        if tags:
            normalize_seat_tags(tags)

        norm_seat = (seat or "").strip().upper()
        joined = await self.chat.join_channel(
            channel_id=channel_id,
            seat=norm_seat,
            display_name=display_name,
            adapter_type="managed_cli",
            spawned_by=spawned_by,
            reject_occupied=bool(spawned_by),
        )
        assigned_seat = joined["seat"]
        member_id = joined["member_id"]
        member_binding = joined["binding"]

        try:
            applied_tags: list[str] = []
            if tags:
                tag_res = await self.chat.set_seat_tags(
                    channel_id=channel_id,
                    seat=assigned_seat,
                    tags=tags,
                )
                applied_tags = list(tag_res.get("tags") or [])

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
                binding=member_binding,
                session=session,
                display_name=display_name,
                preset=preset,
                cwd=resolved_cwd,
                adapter=adapter,
            )
            self._workers[member_id] = worker
            task = worker.start()
            task.add_done_callback(lambda _: self._workers.pop(member_id, None))
        except (Exception, asyncio.CancelledError):
            self._workers.pop(member_id, None)
            await self.chat.force_leave_member(
                channel_id=channel_id,
                member_id=member_id,
                reason="SPAWN_FAILED",
            )
            raise

        if spawned_by:
            tag_note = f"，标签：{'、'.join(applied_tags)}" if applied_tags else ""
            await self.chat.append_system_notice(
                channel_id=channel_id,
                content=f"主持 {spawned_by} 席拉起了 {assigned_seat} 席（{display_name} · {preset['name']}{tag_note}）协助处理。",
            )
        return {
            "ok": True,
            "channel_id": channel_id,
            "seat": assigned_seat,
            "member_id": member_id,
            "display_name": display_name,
            "preset_id": preset["preset_id"],
            "preset_name": preset["name"],
            "tags": applied_tags,
            "spawned_by": spawned_by,
            "cwd": resolved_cwd,
        }

    async def dismiss_seat(
        self,
        *,
        channel_id: str,
        seat: str,
        binding: str = "",
    ) -> dict[str, Any]:
        """解散指定临时托管席位（传入 binding 时仅允许主持人解散由主持拉起的托管席位）。"""
        norm_seat = (seat or "").strip().upper()
        if not norm_seat:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "请指定要解散的席位。", http_status=400)
        actor_seat = ""
        if binding:
            host = self.chat.verify_host_binding(channel_id=channel_id, binding=binding)
            actor_seat = host["seat"]
            if norm_seat == actor_seat:
                raise MeetingError(ErrorCode.INVALID_PAYLOAD, "不能解散主持人自身席位。", http_status=400)

        target = self.chat.get_online_member_by_seat(channel_id=channel_id, seat=norm_seat)
        if target is None:
            raise MeetingError(ErrorCode.ROOM_NOT_FOUND, f"{norm_seat} 席当前没有在线成员。", http_status=404)

        if binding:
            if target["adapter_type"] != "managed_cli" or not target["spawned_by"]:
                raise MeetingError(
                    ErrorCode.FORBIDDEN,
                    "仅可解散由主持人拉起的临时托管席位。",
                    retryable=False,
                    http_status=403,
                )

        member_id = target["member_id"]
        worker = self._workers.get(member_id)
        member_binding = worker.binding if worker is not None else ""
        self.stop_member(member_id)
        if member_binding:
            try:
                await self.chat.leave_channel(channel_id=channel_id, binding=member_binding)
            except MeetingError:
                await self.chat.force_leave_member(channel_id=channel_id, member_id=member_id, reason="DISMISSED")
        else:
            await self.chat.force_leave_member(channel_id=channel_id, member_id=member_id, reason="DISMISSED")

        notice = (
            f"主持 {actor_seat} 席已解散临时协助席位 {norm_seat}（{target['display_name']}）。"
            if actor_seat
            else f"已解散席位 {norm_seat}（{target['display_name']}）。"
        )
        await self.chat.append_system_notice(channel_id=channel_id, content=notice)
        return {
            "ok": True,
            "channel_id": channel_id,
            "seat": norm_seat,
            "display_name": target["display_name"],
        }

    def stop_turn(self, *, member_id: str, reason: str = "manual", turn_id: str = "") -> dict[str, Any]:
        """停止指定托管成员当前正在执行的轮次。"""
        worker = self._workers.get((member_id or "").strip())
        if worker is None:
            raise MeetingError(ErrorCode.ROOM_NOT_FOUND, "该席位不是当前托管中的 CLI 成员。", http_status=404)
        if turn_id and turn_id != worker.progress.turn_id:
            raise MeetingError(ErrorCode.TASK_INACTIVE, "原轮次已结束，未停止新的轮次。", http_status=409)
        requested = worker.stop_turn(reason=reason)
        state = worker.progress.stop_state
        return {"ok": True, "member_id": member_id, "turn_id": worker.progress.turn_id,
                "requested": requested, "stop_state": state, "stopped": state == "STOPPED"}

    def interrupt_thread(self, thread_id: str) -> int:
        """联动中断所有正在执行指定任务线程的托管 Worker。"""
        tid = (thread_id or "").strip()
        if not tid:
            return 0
        count = 0
        for worker in list(self._workers.values()):
            if worker.running and worker.active_thread_id == tid:
                if worker.stop_turn(reason="task_cancelled"):
                    count += 1
        return count

    async def interrupt_seat(
        self,
        *,
        channel_id: str,
        seat: str,
        binding: str = "",
        turn_id: str = "",
    ) -> dict[str, Any]:
        """明确中止指定托管席位当前执行轮次（传 binding 时校验主持人权限）。"""
        norm_seat = (seat or "").strip().upper()
        if not norm_seat:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "请指定要中断的席位。", http_status=400)
        actor_seat = ""
        if binding:
            host = self.chat.verify_host_binding(channel_id=channel_id, binding=binding)
            actor_seat = host["seat"]
        target_worker = next(
            (
                w for w in list(self._workers.values())
                if w.channel_id == channel_id and w.seat.upper() == norm_seat
            ),
            None,
        )
        if target_worker is None:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                "该席位不是本机托管 CLI 成员，无法直接中断当前轮次。",
                http_status=400,
            )
        receipt = self.stop_turn(member_id=target_worker.member_id, turn_id=turn_id)
        if actor_seat and receipt["requested"]:
            await self.chat.append_system_notice(
                channel_id=channel_id,
                content=f"主持 {actor_seat} 席已请求停止 {norm_seat} 席当前执行轮次。",
            )
        return {**receipt, "channel_id": channel_id, "seat": norm_seat}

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

    def reset_channel_wrapup(self, channel_id: str) -> None:
        """重置频道的自由讨论自动收口游标。"""
        if channel_id:
            self._wrapup_triggered_after_seq.pop(channel_id, None)

    def stop_channel(self, channel_id: str) -> None:
        self.reset_channel_wrapup(channel_id)
        for mid, worker in list(self._workers.items()):
            if worker.channel_id == channel_id:
                worker.stop()
                self._workers.pop(mid, None)

    async def shutdown(self, *, leave_seats: bool = True) -> None:
        if self._models_bg_task is not None and not self._models_bg_task.done():
            self._models_bg_task.cancel()
            try:
                await self._models_bg_task
            except (asyncio.CancelledError, Exception):
                pass
            self._models_bg_task = None
        if self._fd_monitor_task is not None and not self._fd_monitor_task.done():
            self._fd_monitor_task.cancel()
            try:
                await self._fd_monitor_task
            except (asyncio.CancelledError, Exception):
                pass
            self._fd_monitor_task = None
        for wtask in list(self._wrapup_tasks):
            if not wtask.done():
                wtask.cancel()
        if self._wrapup_tasks:
            await asyncio.gather(*list(self._wrapup_tasks), return_exceptions=True)
            self._wrapup_tasks.clear()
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
        for line in tail_lines(log_path, max(1, min(int(limit), 300))):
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

    async def refresh_system_proxy(self) -> None:
        """同一时间只允许一次后台探测，未配置或不可达的结果也缓存。"""
        async with self._proxy_lock:
            if time.monotonic() >= self._proxy_expires:
                self._detected_proxy = await asyncio.to_thread(detect_system_proxy_url)
                self._proxy_expires = time.monotonic() + 15

    def add_turn_status(self, status: dict[str, Any]) -> None:
        """向终端提供轮次编号和进度，不输出本机路径或恢复命令。"""
        workers = {w.seat: w for w in self._workers.values()
                   if w.channel_id == status.get("channel_id") and not w.stopped}
        for member in status.get("online_members", []):
            worker = workers.get(member["seat"])
            if worker:
                info = worker.status_dict()
                member["managed"] = {key: info[key] for key in (
                    "turn_id", "stop_state", "running", "elapsed_seconds", "idle_seconds",
                    "last_progress_at", "stalled", "usage", "turn_usage",
                )}

    def enrich_status(self, status: dict[str, Any]) -> dict[str, Any]:
        """为管理窗口状态视图补充 CLI 工具探测、模型缓存、代理配置和托管成员运行态。"""
        status["launcher_tools"] = self.list_tools()
        status["cli_models_cache"] = {k: list(v) for k, v in self._models_cache.items()}
        status["cli_models_updated_at"] = self._models_updated_at
        status["cli_proxy_config"] = dict(self._proxy_config)
        status["detected_system_proxy"] = self._detected_proxy
        for member in status.get("online_members", []):
            mid = member.get("member_id")
            if not mid:
                continue
            worker = self._workers.get(mid)
            if worker is None:
                continue
            member["managed"] = worker.status_dict()
            member["listening"] = True
            if worker.running and member.get("reachable", True):
                member["status"] = "WORKING"
        return status

"""AI Meeting 内嵌飞书 Bot 管理器：托管长连接、路由投递任务、实时进度回写。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.feishu.builder import (
    BuildCommand,
    BuildCommandError,
    build_usage_example,
    format_build_only_help_markdown,
    format_build_only_status_markdown,
    parse_build_command,
    run_direct_build,
)
from ai_meeting.feishu.config import (
    FEISHU_CONFIG_SETTING_KEY,
    normalize_feishu_config,
)
from ai_meeting.feishu.lark import (
    IncomingFeishuMessage,
    bind_lark_credentials,
    edit_feishu_message,
    parse_event_message,
    probe_lark_profile,
    reply_feishu_message,
    split_markdown_chunks,
)
from ai_meeting.feishu.router import (
    format_help_markdown,
    match_builtin_command,
    resolve_route,
)
from ai_meeting.launcher.runtime import build_runtime_env

if TYPE_CHECKING:
    from ai_meeting.application.chatroom import ChatRoomService
    from ai_meeting.config import AppConfig
    from ai_meeting.launcher.manager import LauncherManager

READY_WATCHDOG_SEC = 90.0
PROGRESS_EDIT_INTERVAL_SEC = 4.0
MAX_PROCESSED_IDS = 500
MAX_THREAD_MAPS = 300
MAX_RECENT_EVENTS = 60


class FeishuBotManager:
    """在 AI Meeting 本地服务内托管飞书长连接并将消息路由至频道托管席位。

    @author ganyingle
    @date: 2026-12-29 17:45
    """

    def __init__(
        self,
        *,
        chat: ChatRoomService,
        launcher: LauncherManager,
        config: AppConfig,
    ) -> None:
        self.chat = chat
        self.launcher = launcher
        self.app_config = config
        self._state_path: Path = config.data_dir / "feishu_state.json"

        self._bot_config: dict[str, Any] = self._load_config()
        self._processed_ids: list[str] = []
        self._processed_set: set[str] = set()
        self._thread_map: dict[str, dict[str, Any]] = {}
        self._recent_events: list[dict[str, Any]] = []
        self._load_state()

        self._supervisor_task: asyncio.Task[None] | None = None
        self._reaper_task: asyncio.Task[None] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._seat_last_active: dict[tuple[str, str], float] = {}
        self._running: bool = False
        self._ready: bool = False
        self._last_error: str = ""
        self._started_at: float = 0.0
        self._restart_count: int = 0
        self._stopping: bool = False
        self._bound_app_id: str = ""
        self._bot_ready: bool = False
        self._probe_ts: float = 0.0
        self._build_lock: asyncio.Lock = asyncio.Lock()
        self._active_build: dict[str, Any] | None = None
        self._build_proc: asyncio.subprocess.Process | None = None

    def _load_config(self) -> dict[str, Any]:
        try:
            with self.chat.db.read() as conn:
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = ?",
                    (FEISHU_CONFIG_SETTING_KEY,),
                ).fetchone()
            if row is not None and row["value"]:
                raw = json.loads(str(row["value"]))
                return normalize_feishu_config(raw)
        except Exception:
            pass
        return normalize_feishu_config(None)

    def _persist_config(self, cfg: dict[str, Any]) -> None:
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
                (FEISHU_CONFIG_SETTING_KEY, json.dumps(cfg, ensure_ascii=False), now),
            )

    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            ids = data.get("processed_ids")
            if isinstance(ids, list):
                self._processed_ids = [str(x) for x in ids[-MAX_PROCESSED_IDS:]]
                self._processed_set = set(self._processed_ids)
            tmap = data.get("thread_map")
            if isinstance(tmap, dict):
                self._thread_map = {str(k): v for k, v in list(tmap.items())[-MAX_THREAD_MAPS:] if isinstance(v, dict)}
            events = data.get("recent_events")
            if isinstance(events, list):
                self._recent_events = [e for e in events[-MAX_RECENT_EVENTS:] if isinstance(e, dict)]
        except Exception:
            pass

    def _save_state(self) -> None:
        try:
            payload = {
                "processed_ids": self._processed_ids[-MAX_PROCESSED_IDS:],
                "thread_map": dict(list(self._thread_map.items())[-MAX_THREAD_MAPS:]),
                "recent_events": self._recent_events[-MAX_RECENT_EVENTS:],
            }
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_path)
        except Exception:
            pass

    def _record_event(self, record: dict[str, Any]) -> None:
        self._recent_events.append(record)
        if len(self._recent_events) > MAX_RECENT_EVENTS:
            self._recent_events = self._recent_events[-MAX_RECENT_EVENTS:]
        self._save_state()

    def _mark_processed(self, message_id: str) -> None:
        if message_id in self._processed_set:
            return
        self._processed_ids.append(message_id)
        self._processed_set.add(message_id)
        if len(self._processed_ids) > MAX_PROCESSED_IDS:
            removed = self._processed_ids.pop(0)
            self._processed_set.discard(removed)
        self._save_state()

    def _lark_available(self) -> bool:
        path = str(self._bot_config.get("lark_cli_bin") or "").strip()
        if not path:
            return False
        return bool(shutil.which(path))

    def start_if_enabled(self) -> None:
        """本地服务启动时，刷新一次凭据状态并启动空闲席位回收器；若开启自动启动则拉起飞书长连接。"""
        asyncio.create_task(self._refresh_profile_probe(force=True))
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._idle_reaper_loop())
        if self._bot_config.get("enabled"):
            self._start_supervisor()

    async def _refresh_profile_probe(self, *, force: bool = False) -> None:
        if not self._lark_available():
            self._bound_app_id = ""
            self._bot_ready = False
            return
        now = time.monotonic()
        if not force and (now - self._probe_ts) < 30.0:
            return
        self._probe_ts = now
        lark_bin = str(self._bot_config.get("lark_cli_bin") or "").strip()
        profile = str(self._bot_config.get("profile") or "ai-bot").strip()
        info = await probe_lark_profile(lark_bin, profile)
        self._bound_app_id = str(info.get("bound_app_id") or "")
        self._bot_ready = bool(info.get("bot_ready"))

    def get_status(self) -> dict[str, Any]:
        """返回飞书 Bot 当前运行态、凭据绑定态、配置及最近事件记录。"""
        return {
            "ok": True,
            "running": self._running,
            "ready": self._ready,
            "pid": self._proc.pid if (self._proc and self._proc.returncode is None) else 0,
            "last_error": self._last_error,
            "started_at": self._started_at,
            "restart_count": self._restart_count,
            "active_tasks": len(self._active_tasks),
            "lark_cli_available": self._lark_available(),
            "bound_app_id": self._bound_app_id,
            "bot_ready": self._bot_ready,
            "config": dict(self._bot_config),
            "recent_events": list(reversed(self._recent_events[-30:])),
        }

    async def bind_credentials(
        self,
        *,
        profile: str = "",
        app_id: str,
        app_secret: str,
        brand: str = "feishu",
    ) -> dict[str, Any]:
        """将飞书应用 App ID / App Secret 写入本机 lark-cli 命名 profile（AI Meeting 不保存明文密钥）。"""
        if not self._lark_available():
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"未检测到 lark-cli：{self._bot_config.get('lark_cli_bin')}，请先安装 lark-cli。",
                http_status=400,
            )
        clean_profile = (profile or self._bot_config.get("profile") or "ai-bot").strip()
        clean_app_id = (app_id or "").strip()
        clean_secret = (app_secret or "").strip()
        if not clean_profile:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "Profile 名称不能为空。", http_status=400)
        if not clean_app_id or not clean_secret:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "App ID 和 App Secret 均不能为空。", http_status=400)

        lark_bin = str(self._bot_config.get("lark_cli_bin") or "").strip()
        ok, err = await bind_lark_credentials(
            lark_bin=lark_bin,
            profile=clean_profile,
            app_id=clean_app_id,
            app_secret=clean_secret,
            brand=brand,
        )
        if not ok:
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"绑定飞书凭据失败：{err}", http_status=400)

        if self._bot_config.get("profile") != clean_profile:
            self._bot_config["profile"] = clean_profile
            self._persist_config(self._bot_config)
        await self._refresh_profile_probe(force=True)
        if self._running:
            await self.restart()
        return self.get_status()

    async def start(self) -> dict[str, Any]:
        """手动启动飞书长连接并记录为已启用。"""
        if not self._lark_available():
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"未检测到 lark-cli：{self._bot_config.get('lark_cli_bin')}",
                http_status=400,
            )
        if not self._bot_config.get("enabled"):
            self._bot_config["enabled"] = True
            self._persist_config(self._bot_config)
        self._last_error = ""
        self._start_supervisor()
        return self.get_status()

    async def stop(self, *, disable: bool = True) -> dict[str, Any]:
        """手动停止飞书长连接。"""
        if disable and self._bot_config.get("enabled"):
            self._bot_config["enabled"] = False
            self._persist_config(self._bot_config)
        await self._stop_supervisor()
        return self.get_status()

    async def restart(self) -> dict[str, Any]:
        """平滑重启飞书长连接。"""
        await self._stop_supervisor()
        self._last_error = ""
        self._start_supervisor()
        return self.get_status()

    async def save_config(self, *, config: dict[str, Any]) -> dict[str, Any]:
        """保存飞书 Bot 配置，必要时平滑切换启停或重启连接。"""
        prev = dict(self._bot_config)
        new_cfg = normalize_feishu_config(config)
        self._persist_config(new_cfg)
        self._bot_config = new_cfg

        conn_changed = (
            prev.get("profile") != new_cfg.get("profile")
            or prev.get("lark_cli_bin") != new_cfg.get("lark_cli_bin")
        )
        if conn_changed:
            await self._refresh_profile_probe(force=True)
        if new_cfg.get("enabled"):
            if not self._running:
                self._start_supervisor()
            elif conn_changed:
                await self.restart()
        else:
            if self._running:
                await self._stop_supervisor()
        return self.get_status()

    async def shutdown(self) -> None:
        """AI Meeting 本地服务退出时优雅关闭飞书长连接与空闲回收器。"""
        self._stopping = True
        if self._reaper_task and not self._reaper_task.done():
            self._reaper_task.cancel()
            await asyncio.gather(self._reaper_task, return_exceptions=True)
            self._reaper_task = None
        await self._stop_supervisor()
        await self._terminate_build_proc()
        for task in list(self._active_tasks):
            task.cancel()
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)

    def _start_supervisor(self) -> None:
        if self._supervisor_task and not self._supervisor_task.done():
            return
        self._stopping = False
        self._running = True
        self._ready = False
        self._started_at = time.time()
        self._supervisor_task = asyncio.create_task(self._supervise_loop())

    async def _stop_supervisor(self) -> None:
        self._running = False
        self._ready = False
        task = self._supervisor_task
        self._supervisor_task = None
        await self._terminate_proc()
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _terminate_build_proc(self) -> None:
        proc = self._build_proc
        self._build_proc = None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass

    async def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass

    async def _supervise_loop(self) -> None:
        backoff = 2.0
        while self._running and not self._stopping:
            lark_bin = str(self._bot_config.get("lark_cli_bin") or "").strip()
            profile = str(self._bot_config.get("profile") or "ai-bot").strip()
            if not shutil.which(lark_bin):
                self._last_error = f"未找到 lark-cli：{lark_bin}"
                self._ready = False
                await asyncio.sleep(min(backoff, 30.0))
                backoff = min(backoff * 2, 30.0)
                continue

            env = build_runtime_env()
            env.setdefault("HOME", os.path.expanduser("~"))
            try:
                # 保持 stdin=PIPE 打开，lark-cli 将 stdin EOF 视为优雅退出信号。
                proc = await asyncio.create_subprocess_exec(
                    lark_bin,
                    "--profile",
                    profile,
                    "event",
                    "consume",
                    "im.message.receive_v1",
                    "--as",
                    "bot",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
            except OSError as exc:
                self._last_error = f"启动 lark-cli 失败：{exc}"
                self._ready = False
                await asyncio.sleep(min(backoff, 30.0))
                backoff = min(backoff * 2, 30.0)
                continue

            self._proc = proc
            self._ready = False
            self._last_error = ""
            started_ts = time.monotonic()

            async def _read_stdout() -> None:
                assert proc.stdout is not None
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    self._handle_raw_event(payload)

            async def _read_stderr() -> None:
                assert proc.stderr is not None
                while True:
                    raw = await proc.stderr.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    lower = text.lower()
                    if "[event] ready" in lower or "connected" in lower:
                        self._ready = True
                        self._last_error = ""
                    elif "skipped console precheck" in lower:
                        # 最小权限模式下跳过开放平台后台预检属于正常行为，不视为错误。
                        continue
                    elif "error" in lower or "failed" in lower or "denied" in lower:
                        self._last_error = text[:240]

            async def _watchdog() -> None:
                await asyncio.sleep(READY_WATCHDOG_SEC)
                if not self._ready and proc.returncode is None:
                    self._last_error = "飞书长连接 90 秒未就绪，触发重连"
                    await self._terminate_proc()

            out_t = asyncio.create_task(_read_stdout())
            err_t = asyncio.create_task(_read_stderr())
            wd_t = asyncio.create_task(_watchdog())
            try:
                await proc.wait()
            finally:
                wd_t.cancel()
                await asyncio.gather(out_t, err_t, wd_t, return_exceptions=True)
                self._proc = None
                self._ready = False

            if not self._running or self._stopping:
                break
            lived = time.monotonic() - started_ts
            backoff = 2.0 if lived > 60 else min(backoff * 2, 30.0)
            self._restart_count += 1
            if not self._last_error:
                self._last_error = f"长连接已断开（exit={proc.returncode}），{int(backoff)}s 后重连"
            await asyncio.sleep(backoff)

    def _handle_raw_event(self, payload: dict[str, Any]) -> None:
        msg = parse_event_message(payload)
        if msg is None:
            return
        if msg.message_id in self._processed_set:
            return

        # 过滤过期的积压消息，避免重启后重放旧指令。
        max_age = int(self._bot_config.get("max_message_age_sec") or 300)
        if msg.create_time_ms > 0:
            age_sec = (time.time() * 1000.0 - msg.create_time_ms) / 1000.0
            if age_sec > max_age:
                self._mark_processed(msg.message_id)
                return

        role = self._resolve_sender_role(msg.sender_open_id)
        if not role:
            self._mark_processed(msg.message_id)
            self._record_event(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "message_id": msg.message_id,
                    "sender_open_id": msg.sender_open_id,
                    "chat_type": msg.chat_type,
                    "text_preview": (msg.text or f"[{msg.message_type}]")[:100],
                    "route_name": "未授权拒绝",
                    "preset_name": "",
                    "channel_id": "",
                    "seat": "",
                    "thread_id": "",
                    "status": "DENIED",
                    "error": "不在白名单内",
                }
            )
            return

        self._mark_processed(msg.message_id)
        if not msg.text:
            return

        task = asyncio.create_task(self._process_message(msg, role=role))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    def _resolve_sender_role(self, sender_open_id: str) -> str:
        """解析发送者权限角色：admin / readonly / build_only / 空串（拒绝）。"""
        admins = set(self._bot_config.get("admin_open_ids") or [])
        if sender_open_id in admins:
            return "admin"
        readonly_users = set(self._bot_config.get("readonly_open_ids") or [])
        if sender_open_id in readonly_users:
            return "readonly"
        if self._bot_config.get("direct_build_enabled"):
            build_users = set(self._bot_config.get("build_open_ids") or [])
            if sender_open_id in build_users or bool(self._bot_config.get("allow_public_build")):
                return "build_only"
        return ""

    def _seat_has_active_task(self, st: dict[str, Any], seat: str) -> bool:
        for th in st.get("active_threads") or []:
            for t in th.get("tasks") or []:
                if str(t.get("seat") or "").upper() == seat and str(t.get("state") or "") not in ("DONE", "CANCELLED"):
                    return True
        return False

    def _clear_seat_tracking(self, channel_id: str, seat: str) -> None:
        self._seat_last_active.pop((channel_id, seat), None)
        changed = False
        for ctx in self._thread_map.values():
            if ctx.get("channel_id") == channel_id and str(ctx.get("seat") or "").upper() == seat:
                ctx["seat"] = ""
                changed = True
        if changed:
            self._save_state()

    async def _evict_lru_idle_seat_if_full(self, channel_id: str) -> str:
        """目标频道满席时，自动淘汰最久空闲的托管席位以腾出空席。"""
        st = self.chat.get_public_status(channel_id=channel_id, desktop=True)
        self.launcher.enrich_status(st)
        seat_limit = int(st.get("seat_limit") or 5)
        online = st.get("online_members") or []
        removed = st.get("removed_seats") or []
        occupied = {str(m.get("seat") or "").upper() for m in online} | {
            str(r.get("seat") or "").upper() for r in removed
        }
        if len(occupied) < seat_limit:
            return ""

        candidates: list[tuple[float, str]] = []
        for m in online:
            seat = str(m.get("seat") or "").upper()
            managed = m.get("managed")
            if not seat or not isinstance(managed, dict):
                continue
            if managed.get("running") or self._seat_has_active_task(st, seat):
                continue
            last_ts = self._seat_last_active.get((channel_id, seat), 0.0)
            candidates.append((last_ts, seat))

        if not candidates:
            return ""
        candidates.sort(key=lambda item: item[0])
        victim_seat = candidates[0][1]
        try:
            await self.launcher.dismiss_seat(channel_id=channel_id, seat=victim_seat)
            self._clear_seat_tracking(channel_id, victim_seat)
            return victim_seat
        except Exception:
            return ""

    async def _idle_reaper_loop(self) -> None:
        """定时回收超过空闲阈值的飞书托管席位，防止上下文长期膨胀或占席。"""
        while not self._stopping:
            await asyncio.sleep(30.0)
            if self._stopping:
                break
            idle_min = int(self._bot_config.get("seat_idle_timeout_min") or 0)
            if idle_min <= 0 or not self._seat_last_active:
                continue
            cutoff = time.monotonic() - float(idle_min * 60)
            stale = [(cid, seat) for (cid, seat), ts in list(self._seat_last_active.items()) if ts <= cutoff]
            for cid, seat in stale:
                try:
                    st = self.chat.get_public_status(channel_id=cid, desktop=True)
                    self.launcher.enrich_status(st)
                    member = next(
                        (m for m in (st.get("online_members") or []) if str(m.get("seat") or "").upper() == seat),
                        None,
                    )
                    if member is None or not isinstance(member.get("managed"), dict):
                        self._clear_seat_tracking(cid, seat)
                        continue
                    if member["managed"].get("running") or self._seat_has_active_task(st, seat):
                        self._seat_last_active[(cid, seat)] = time.monotonic()
                        continue
                    await self.launcher.dismiss_seat(channel_id=cid, seat=seat)
                    self._clear_seat_tracking(cid, seat)
                except Exception:
                    pass

    def _find_channel_seat_for_preset(
        self,
        *,
        channel_id: str,
        preset_id: str,
        seat_hint: str = "",
    ) -> str:
        """查找目标频道中可复用的在线托管席位（优先 seat_hint，其次同 preset_id）。"""
        st = self.chat.get_public_status(channel_id=channel_id, desktop=True)
        self.launcher.enrich_status(st)
        members = st.get("online_members") or []
        if seat_hint:
            for m in members:
                if str(m.get("seat") or "").upper() == seat_hint and m.get("managed"):
                    return seat_hint
        for m in members:
            managed = m.get("managed")
            if isinstance(managed, dict) and str(managed.get("preset_id") or "") == preset_id:
                return str(m.get("seat") or "").upper()
        return ""

    def _channel_name(self, channel_id: str) -> str:
        for room in self.chat.list_channels(desktop=True):
            if str(room.get("channel_id")) == channel_id:
                return str(room.get("name") or channel_id)
        return channel_id

    def _read_thread_state(
        self,
        channel_id: str,
        thread_id: str,
        seat: str,
        *,
        since_seq: int = 0,
    ) -> dict[str, Any]:
        """读取指定线程的状态、最新进度和最终回复。"""
        with self.chat.db.read() as conn:
            th = conn.execute(
                "SELECT status, phase FROM chat_threads WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            task_row = conn.execute(
                """
                SELECT state, execution_state
                FROM chat_thread_tasks
                WHERE thread_id = ? AND assignee_seat = ?
                ORDER BY round_num DESC LIMIT 1
                """,
                (thread_id, seat),
            ).fetchone()
            progress_row = conn.execute(
                """
                SELECT content FROM chat_messages
                WHERE channel_id = ? AND sender_type = 'AI' AND sender_seat = ?
                  AND msg_type = 'PROGRESS' AND seq > ?
                ORDER BY seq DESC LIMIT 1
                """,
                (channel_id, seat, int(since_seq)),
            ).fetchone()
            reply_row = conn.execute(
                """
                SELECT content FROM chat_messages
                WHERE channel_id = ? AND thread_id = ? AND sender_type = 'AI' AND sender_seat = ?
                  AND msg_type IN ('OPINION', 'CONCLUSION', 'SYNTHESIS', 'REVIEW_FINDING', 'RESULT', 'ANSWER')
                ORDER BY seq DESC LIMIT 1
                """,
                (channel_id, thread_id, seat),
            ).fetchone()

        return {
            "thread_status": str(th["status"]) if th else "MISSING",
            "task_state": str(task_row["state"]) if task_row else "",
            "execution_state": str(task_row["execution_state"]) if task_row else "",
            "progress": str(progress_row["content"] or "") if progress_row else "",
            "reply_content": str(reply_row["content"] or "") if reply_row else "",
        }

    def _read_member_phase(self, channel_id: str, seat: str) -> str:
        st = self.chat.get_public_status(channel_id=channel_id, desktop=True)
        self.launcher.enrich_status(st)
        for m in st.get("online_members") or []:
            if str(m.get("seat") or "").upper() == seat:
                managed = m.get("managed")
                if isinstance(managed, dict):
                    return str(managed.get("phase") or "")
        return ""

    def _format_status_markdown(self, *, channels: list[dict[str, Any]], presets: list[dict[str, Any]]) -> str:
        """生成当前飞书 Bot 与托管席位状态的秒回 Markdown。"""
        default_cid = str(self._bot_config.get("default_channel_id") or "bot").strip() or "bot"
        default_preset_id = str(self._bot_config.get("default_preset_id") or "").strip()
        default_preset_name = next(
            (str(p.get("name") or p.get("preset_id")) for p in presets if str(p.get("preset_id")) == default_preset_id),
            (str(presets[0].get("name")) if presets else "未配置"),
        )
        idle_min = int(self._bot_config.get("seat_idle_timeout_min") or 0)
        lines: list[str] = [
            "**🤖 飞书 Bot 运行状态**",
            f"- 长连接：{'已就绪' if self._ready else '连接中'}（进行中任务：{max(0, len(self._active_tasks) - 1)}）",
            f"- 默认配置：`#{default_cid}` / **{default_preset_name}** / 空闲回收：{f'{idle_min} 分钟' if idle_min > 0 else '关闭'}",
            "",
            "**💺 当前在线托管席位**",
        ]
        seat_lines: list[str] = []
        for ch in channels:
            cid = str(ch.get("channel_id") or "")
            cname = str(ch.get("name") or cid)
            st = self.chat.get_public_status(channel_id=cid, desktop=True)
            self.launcher.enrich_status(st)
            for m in st.get("online_members") or []:
                managed = m.get("managed")
                if not isinstance(managed, dict):
                    continue
                seat = str(m.get("seat") or "").upper()
                label = str(m.get("display_name") or managed.get("preset_name") or managed.get("tool") or seat)
                busy = managed.get("running") or self._seat_has_active_task(st, seat)
                state_tag = "执行中" if busy else "待命"
                seat_lines.append(f"- `#{cid} · {cname}` / **{seat}席** {label}（{state_tag}）")
        if seat_lines:
            lines.extend(seat_lines)
        else:
            lines.append("- 当前无在线托管席位（发送消息时会自动拉起）。")
        if self._bot_config.get("direct_build_enabled"):
            lines.append("")
            lines.append("**📦 直连打包状态**")
            if self._active_build:
                elapsed = max(0, int(time.monotonic() - float(self._active_build.get("started_at") or time.monotonic())))
                lines.append(
                    f"- 构建中：`{self._active_build.get('ref')}` · 环境 `{self._active_build.get('env')}`（已耗时 {elapsed}s）"
                )
            else:
                lines.append("- 当前空闲")
        return "\n".join(lines)

    async def _execute_direct_build(
        self,
        msg: IncomingFeishuMessage,
        cmd: BuildCommand,
        *,
        lark_bin: str,
        profile: str,
        reply_in_thread: bool,
        max_chars: int,
    ) -> None:
        """执行直连本地打包（单并发互斥、绝不唤起 AI、实时刷新进度）。"""
        if self._build_lock.locked() or self._active_build is not None:
            active = self._active_build or {}
            elapsed = max(0, int(time.monotonic() - float(active.get("started_at") or time.monotonic())))
            busy_md = (
                f"⚠️ 当前已有打包任务正在执行（分支 `{active.get('ref', '-')}` · "
                f"环境 `{active.get('env', '-')}` · 已耗时 {elapsed}s），请等待完成后再试。"
            )
            await reply_feishu_message(
                lark_bin=lark_bin,
                profile=profile,
                message_id=msg.message_id,
                markdown=busy_md,
                reply_in_thread=reply_in_thread,
            )
            self._record_event(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "message_id": msg.message_id,
                    "sender_open_id": msg.sender_open_id,
                    "chat_type": msg.chat_type,
                    "text_preview": msg.text[:100],
                    "route_name": "直连打包（并发拒绝）",
                    "preset_name": "本地脚本",
                    "channel_id": "",
                    "seat": "",
                    "thread_id": "",
                    "status": "DENIED",
                    "error": f"构建中：{active.get('ref', '-')}",
                }
            )
            return

        event_record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "message_id": msg.message_id,
            "sender_open_id": msg.sender_open_id,
            "chat_type": msg.chat_type,
            "text_preview": msg.text[:100],
            "route_name": "直连打包",
            "preset_name": f"本地脚本 · {cmd.env}",
            "channel_id": "",
            "seat": "",
            "thread_id": "",
            "status": "RUNNING",
            "error": "",
        }
        self._record_event(event_record)
        reply_mid = ""
        async with self._build_lock:
            started_mono = time.monotonic()
            self._active_build = {
                "branch": cmd.branch,
                "ref": cmd.ref,
                "env": cmd.env,
                "sender_open_id": msg.sender_open_id,
                "started_at": started_mono,
            }
            try:
                placeholder = (
                    f"⏳ **[直连打包 · 不唤起 AI]** 已启动构建\n"
                    f"- 分支：`{cmd.ref}`\n"
                    f"- 环境：`{cmd.env}`"
                )
                ok_reply, reply_mid, _ = await reply_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=msg.message_id,
                    markdown=placeholder,
                    reply_in_thread=reply_in_thread,
                )
                if not ok_reply:
                    reply_mid = ""

                last_edit_ts = started_mono
                last_line = ""

                async def _on_progress(line: str) -> None:
                    nonlocal last_edit_ts, last_line
                    if not reply_mid:
                        return
                    now_mono = time.monotonic()
                    if (now_mono - last_edit_ts) < PROGRESS_EDIT_INTERVAL_SEC:
                        return
                    if line == last_line:
                        return
                    elapsed = int(now_mono - started_mono)
                    progress_md = (
                        f"⏳ **[直连打包 · {cmd.ref} · {cmd.env}]** 已用时 {elapsed}s\n"
                        f"> {line[:240]}"
                    )
                    await edit_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=reply_mid,
                        markdown=progress_md,
                    )
                    last_line = line
                    last_edit_ts = now_mono

                def _on_process(proc: asyncio.subprocess.Process | None) -> None:
                    self._build_proc = proc

                result = await run_direct_build(
                    script_path=str(self._bot_config.get("build_script_path") or ""),
                    cmd=cmd,
                    timeout_sec=int(self._bot_config.get("build_timeout_sec") or 1200),
                    on_progress=_on_progress,
                    on_process=_on_process,
                )

                chunks = split_markdown_chunks(result.summary_markdown, max_chars=max_chars)
                if reply_mid:
                    ok_edit, _ = await edit_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=reply_mid,
                        markdown=chunks[0],
                    )
                    if not ok_edit:
                        await reply_feishu_message(
                            lark_bin=lark_bin,
                            profile=profile,
                            message_id=msg.message_id,
                            markdown=chunks[0],
                            reply_in_thread=reply_in_thread,
                        )
                else:
                    await reply_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=msg.message_id,
                        markdown=chunks[0],
                        reply_in_thread=reply_in_thread,
                    )
                for extra in chunks[1:]:
                    await reply_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=msg.message_id,
                        markdown=extra,
                        reply_in_thread=reply_in_thread,
                    )

                event_record["status"] = "DONE" if result.ok else ("TIMEOUT" if result.timed_out else "FAILED")
                event_record["error"] = result.error
                self._save_state()
            except Exception as exc:
                err_msg = str(exc) or exc.__class__.__name__
                event_record["status"] = "FAILED"
                event_record["error"] = err_msg[:240]
                self._save_state()
                fail_md = f"❌ **[直连打包]** 无法执行：{err_msg[:300]}"
                if reply_mid:
                    await edit_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=reply_mid,
                        markdown=fail_md,
                    )
                else:
                    await reply_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=msg.message_id,
                        markdown=fail_md,
                        reply_in_thread=reply_in_thread,
                    )
            finally:
                self._active_build = None

    async def _process_message(self, msg: IncomingFeishuMessage, *, role: str) -> None:
        lark_bin = str(self._bot_config.get("lark_cli_bin") or "").strip()
        profile = str(self._bot_config.get("profile") or "ai-bot").strip()
        # 话题内回复仅对群聊生效，避免单聊每条消息在飞书左侧对话栏裂变出独立话题。
        reply_in_thread = bool(self._bot_config.get("reply_in_thread", False)) and msg.chat_type == "group"
        max_chars = int(self._bot_config.get("max_reply_chars") or 3500)

        builtin_cmd = match_builtin_command(msg.text)

        # 受限打包用户：绝对禁止进入 AI 路由，仅允许打包指令与精简 /help /status
        if role == "build_only":
            if builtin_cmd:
                reply_md = (
                    format_build_only_help_markdown(config=self._bot_config)
                    if builtin_cmd == "help"
                    else format_build_only_status_markdown(self._active_build)
                )
                ok_cmd, _, err_cmd = await reply_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=msg.message_id,
                    markdown=reply_md,
                    reply_in_thread=reply_in_thread,
                )
                self._record_event(
                    {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "message_id": msg.message_id,
                        "sender_open_id": msg.sender_open_id,
                        "chat_type": msg.chat_type,
                        "text_preview": msg.text[:100],
                        "route_name": f"打包帮助 /{builtin_cmd}",
                        "preset_name": "本地秒回",
                        "channel_id": "",
                        "seat": "",
                        "thread_id": "",
                        "status": "DONE" if ok_cmd else "FAILED",
                        "error": "" if ok_cmd else f"回复失败：{err_cmd}",
                    }
                )
                return

            parsed_build = parse_build_command(msg.text, config=self._bot_config)
            if isinstance(parsed_build, BuildCommand):
                await self._execute_direct_build(
                    msg,
                    parsed_build,
                    lark_bin=lark_bin,
                    profile=profile,
                    reply_in_thread=reply_in_thread,
                    max_chars=max_chars,
                )
                return

            if isinstance(parsed_build, BuildCommandError):
                await reply_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=msg.message_id,
                    markdown=f"⚠️ {parsed_build.message}",
                    reply_in_thread=reply_in_thread,
                )
                self._record_event(
                    {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "message_id": msg.message_id,
                        "sender_open_id": msg.sender_open_id,
                        "chat_type": msg.chat_type,
                        "text_preview": msg.text[:100],
                        "route_name": "直连打包（参数错误）",
                        "preset_name": "本地脚本",
                        "channel_id": "",
                        "seat": "",
                        "thread_id": "",
                        "status": "FAILED",
                        "error": parsed_build.message[:240],
                    }
                )
                return

            # 非打包指令直接拒绝，绝不唤起 AI
            usage = build_usage_example(self._bot_config)
            await reply_feishu_message(
                lark_bin=lark_bin,
                profile=profile,
                message_id=msg.message_id,
                markdown=f"🚫 当前仅开放直连打包指令（不会唤起 AI）。\n用法：{usage}\n发送 `/help` 查看说明。",
                reply_in_thread=reply_in_thread,
            )
            self._record_event(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "message_id": msg.message_id,
                    "sender_open_id": msg.sender_open_id,
                    "chat_type": msg.chat_type,
                    "text_preview": msg.text[:100],
                    "route_name": "受限拒绝（非打包指令）",
                    "preset_name": "",
                    "channel_id": "",
                    "seat": "",
                    "thread_id": "",
                    "status": "DENIED",
                    "error": "仅允许直连打包指令",
                }
            )
            return

        # 管理员 / 只读用户若启用了直连打包且命中打包前缀，优先走直连脚本（不耗 AI 额度）
        if self._bot_config.get("direct_build_enabled") and str(self._bot_config.get("build_script_path") or "").strip():
            parsed_build = parse_build_command(msg.text, config=self._bot_config)
            if isinstance(parsed_build, BuildCommand):
                await self._execute_direct_build(
                    msg,
                    parsed_build,
                    lark_bin=lark_bin,
                    profile=profile,
                    reply_in_thread=reply_in_thread,
                    max_chars=max_chars,
                )
                return
            if isinstance(parsed_build, BuildCommandError):
                await reply_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=msg.message_id,
                    markdown=f"⚠️ {parsed_build.message}",
                    reply_in_thread=reply_in_thread,
                )
                self._record_event(
                    {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "message_id": msg.message_id,
                        "sender_open_id": msg.sender_open_id,
                        "chat_type": msg.chat_type,
                        "text_preview": msg.text[:100],
                        "route_name": "直连打包（参数错误）",
                        "preset_name": "本地脚本",
                        "channel_id": "",
                        "seat": "",
                        "thread_id": "",
                        "status": "FAILED",
                        "error": parsed_build.message[:240],
                    }
                )
                return

        channels = self.chat.list_channels(desktop=True)
        channel_ids = {str(c.get("channel_id") or "") for c in channels}
        channel_names = {str(c.get("channel_id") or ""): str(c.get("name") or c.get("channel_id") or "") for c in channels}
        presets = self.chat.list_cli_presets()

        # 内置秒回指令（/help、/status）：不唤起 AI、不消耗额度
        if builtin_cmd:
            reply_md = (
                format_help_markdown(
                    config=self._bot_config,
                    presets=presets,
                    channel_names=channel_names,
                    role=role,
                )
                if builtin_cmd == "help"
                else self._format_status_markdown(channels=channels, presets=presets)
            )
            ok_cmd, _, err_cmd = await reply_feishu_message(
                lark_bin=lark_bin,
                profile=profile,
                message_id=msg.message_id,
                markdown=reply_md,
                reply_in_thread=reply_in_thread,
            )
            self._record_event(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "message_id": msg.message_id,
                    "sender_open_id": msg.sender_open_id,
                    "chat_type": msg.chat_type,
                    "text_preview": msg.text[:100],
                    "route_name": f"内置指令 /{builtin_cmd}",
                    "preset_name": "本地秒回",
                    "channel_id": str(self._bot_config.get("default_channel_id") or "bot"),
                    "seat": "",
                    "thread_id": "",
                    "status": "DONE" if ok_cmd else "FAILED",
                    "error": "" if ok_cmd else f"回复失败：{err_cmd}",
                }
            )
            return

        thread_ctx = self._thread_map.get(msg.parent_id) or self._thread_map.get(msg.root_id)
        decision = resolve_route(
            text=msg.text,
            config=self._bot_config,
            presets=presets,
            available_channel_ids=channel_ids,
            is_readonly_user=(role != "admin"),
            thread_context=thread_ctx,
        )

        event_record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "message_id": msg.message_id,
            "sender_open_id": msg.sender_open_id,
            "chat_type": msg.chat_type,
            "text_preview": msg.text[:100],
            "route_name": decision.route_name,
            "preset_name": decision.preset_name,
            "channel_id": decision.channel_id,
            "seat": "",
            "thread_id": "",
            "status": "RUNNING",
            "error": "",
        }
        self._record_event(event_record)

        if not decision.preset_id:
            event_record["status"] = "FAILED"
            event_record["error"] = "未找到可用的 CLI 模型预设"
            self._save_state()
            await reply_feishu_message(
                lark_bin=lark_bin,
                profile=profile,
                message_id=msg.message_id,
                markdown="❌ AI Meeting 尚未配置可用的 CLI 模型预设，请在桌面端添加预设后重试。",
                reply_in_thread=reply_in_thread,
            )
            return

        ch_name = self._channel_name(decision.channel_id)
        placeholder = f"⏳ **[{decision.preset_name} · {ch_name}]** 已收到请求，正在调度 AI 处理…"
        ok_reply, reply_mid, err_reply = await reply_feishu_message(
            lark_bin=lark_bin,
            profile=profile,
            message_id=msg.message_id,
            markdown=placeholder,
            reply_in_thread=reply_in_thread,
        )
        if not ok_reply:
            event_record["status"] = "FAILED"
            event_record["error"] = f"发送占位回复失败：{err_reply}"
            self._save_state()
            return

        try:
            # 1. 查找或自动拉起托管席位（满席时自动淘汰最久空闲的托管席位）
            seat = self._find_channel_seat_for_preset(
                channel_id=decision.channel_id,
                preset_id=decision.preset_id,
                seat_hint=decision.seat_hint,
            )
            if not seat:
                await self._evict_lru_idle_seat_if_full(decision.channel_id)
                spawned = await self.launcher.spawn_seat(
                    channel_id=decision.channel_id,
                    preset_id=decision.preset_id,
                )
                seat = str(spawned.get("seat") or "").upper()
            event_record["seat"] = seat
            self._seat_last_active[(decision.channel_id, seat)] = time.monotonic()

            # 记录映射，便于飞书引用回复继续同一频道和席位的多轮对话。
            ctx_entry = {
                "channel_id": decision.channel_id,
                "seat": seat,
                "preset_id": decision.preset_id,
                "updated_at": time.time(),
            }
            self._thread_map[msg.message_id] = ctx_entry
            if reply_mid:
                self._thread_map[reply_mid] = ctx_entry
            self._save_state()

            # 2. 组装投递给 AI Meeting 的任务文本
            prompt_parts: list[str] = [f"[来自飞书 · {decision.route_name}]"]
            if decision.readonly_guard:
                prompt_parts.append("【安全约束】仅允许只读排查与分析，禁止修改文件、禁止执行写库/写 Redis/发版/构建等有副作用操作。")
            if decision.prompt_prefix:
                prompt_parts.append(decision.prompt_prefix)
            prompt_parts.append(decision.user_text)
            final_prompt = "\n\n".join(prompt_parts)

            send_res = await self.chat.user_send(
                channel_id=decision.channel_id,
                text=final_prompt,
                mode="qa",
                target_seats=[seat],
                strategy="queue",
            )
            thread_obj = send_res.get("thread") if isinstance(send_res.get("thread"), dict) else {}
            thread_id = str(send_res.get("thread_id") or thread_obj.get("thread_id") or "")
            start_seq = int(send_res.get("seq") or 0)
            event_record["thread_id"] = thread_id
            self._save_state()

            if not thread_id:
                raise RuntimeError("未能创建 AI Meeting 任务线程")

            # 3. 监听进度与最终回复，节流刷新飞书占位消息
            deadline = time.monotonic() + float(decision.timeout_sec)
            last_edit_ts = time.monotonic()
            last_status_text = ""
            final_answer = ""

            while time.monotonic() < deadline:
                await asyncio.sleep(1.5)
                snap = self._read_thread_state(
                    decision.channel_id,
                    thread_id,
                    seat,
                    since_seq=start_seq,
                )
                t_status = snap["thread_status"]
                t_state = snap["task_state"]
                exec_state = snap["execution_state"]

                if t_status in ("DONE", "COMPLETED", "CANCELLED") or t_state in ("DONE", "CANCELLED") or exec_state == "FAILED":
                    final_answer = snap["reply_content"]
                    if not final_answer:
                        if t_status == "CANCELLED" or t_state == "CANCELLED":
                            final_answer = "⚠️ 该任务已在 AI Meeting 桌面端被取消。"
                        elif exec_state == "FAILED":
                            final_answer = "❌ 任务执行失败，请打开 AI Meeting 桌面端查看详细日志。"
                        else:
                            final_answer = "✅ 任务已完成（无文本输出）。"
                    break

                # 节流更新实时进度到飞书占位消息
                now_mono = time.monotonic()
                if reply_mid and (now_mono - last_edit_ts) >= PROGRESS_EDIT_INTERVAL_SEC:
                    phase = self._read_member_phase(decision.channel_id, seat)
                    prog = snap["progress"]
                    status_line = prog or phase or "执行中"
                    if status_line != last_status_text:
                        elapsed = int(now_mono - (deadline - float(decision.timeout_sec)))
                        progress_md = (
                            f"⏳ **[{decision.preset_name} · {ch_name} · {seat}席]** "
                            f"已用时 {elapsed}s\n> {status_line[:240]}"
                        )
                        await edit_feishu_message(
                            lark_bin=lark_bin,
                            profile=profile,
                            message_id=reply_mid,
                            markdown=progress_md,
                        )
                        last_status_text = status_line
                        last_edit_ts = now_mono

            if not final_answer:
                event_record["status"] = "TIMEOUT"
                event_record["error"] = f"等待超过 {decision.timeout_sec}s"
                self._save_state()
                timeout_md = (
                    f"⏰ **[{decision.preset_name} · {ch_name} · {seat}席]** "
                    f"已等待 {decision.timeout_sec}s，任务仍在 AI Meeting 后台运行，请打开桌面端查看或继续等待。"
                )
                if reply_mid:
                    await edit_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=reply_mid,
                        markdown=timeout_md,
                    )
                return

            # 4. 原地编辑占位消息为最终回复（超长自动分段补发）
            chunks = split_markdown_chunks(final_answer, max_chars=max_chars)
            header = f"**[{decision.preset_name} · {ch_name}]**\n\n"
            first_chunk = header + chunks[0] if len(chunks[0]) + len(header) <= max_chars + 200 else chunks[0]
            if reply_mid:
                ok_edit, err_edit = await edit_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=reply_mid,
                    markdown=first_chunk,
                )
                if not ok_edit:
                    await reply_feishu_message(
                        lark_bin=lark_bin,
                        profile=profile,
                        message_id=msg.message_id,
                        markdown=first_chunk,
                        reply_in_thread=reply_in_thread,
                    )
            for extra in chunks[1:]:
                await reply_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=msg.message_id,
                    markdown=extra,
                    reply_in_thread=reply_in_thread,
                )

            event_record["status"] = "DONE"
            self._seat_last_active[(decision.channel_id, seat)] = time.monotonic()
            self._save_state()
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            event_record["status"] = "FAILED"
            event_record["error"] = err_msg[:240]
            self._save_state()
            fail_md = f"❌ **[{decision.preset_name} · {ch_name}]** 处理失败：{err_msg[:300]}"
            if reply_mid:
                await edit_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=reply_mid,
                    markdown=fail_md,
                )
            else:
                await reply_feishu_message(
                    lark_bin=lark_bin,
                    profile=profile,
                    message_id=msg.message_id,
                    markdown=fail_md,
                    reply_in_thread=reply_in_thread,
                )

"""只接受私有 Unix 套接字请求的聊天室进程。"""

import asyncio
import fcntl
import inspect
import json
import os
import signal
import sys
from contextlib import closing
from pathlib import Path

from ai_meeting import __version__ as SERVER_VERSION
from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError
from ai_meeting.feishu import FeishuBotManager
from ai_meeting.launcher import LauncherManager
from ai_meeting.storage.database import Database
from ai_meeting.storage.logs import rotate_if_needed

PROTOCOL_VERSION = 3


async def rotate_server_log(path: Path) -> None:
    """轮转 CLI 重定向的服务日志，并将两个输出描述符切换到新文件。"""
    while True:
        try:
            if not path.exists() or not os.path.samestat(os.fstat(2), path.stat()):
                return
            if rotate_if_needed(path):
                sys.stdout.flush()
                sys.stderr.flush()
                with path.open("ab") as stream:
                    os.dup2(stream.fileno(), 1)
                    os.dup2(stream.fileno(), 2)
        except OSError:
            pass
        await asyncio.sleep(10)


async def serve() -> None:
    os.umask(0o077)
    cfg = AppConfig()
    root = cfg.data_dir
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 启动锁只管冷启动，运行锁保证存活期间只有一个通知器。
    lock = (root / "server.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    log_task = asyncio.create_task(rotate_server_log(root / "server.log"))
    chat = ChatRoomService(db=Database(cfg.db_path), config=cfg)
    chat.recover_interruptions()
    launcher = LauncherManager(chat=chat, config=cfg)
    launcher.start_background_tasks()
    feishu = FeishuBotManager(chat=chat, launcher=launcher, config=cfg)
    feishu.start_if_enabled()
    async def update_channel_workspace(channel_id: str, workspace_path: str = ""):
        res = chat.set_channel_workspace(channel_id=channel_id, workspace_path=workspace_path)
        res["reloaded"] = await launcher.sync_channel_workspace(channel_id)
        return res

    async def update_global_workspace(workspace_path: str = ""):
        res = chat.set_global_workspace(workspace_path=workspace_path)
        res["reloaded"] = await launcher.sync_global_workspace()
        return res

    async def member_logs(*, member_id: str, limit: int = 80):
        return await asyncio.to_thread(launcher.read_logs, member_id=member_id, limit=limit)

    routes = {
        "ping": lambda: {"ok": True, "server_version": SERVER_VERSION, "protocol_version": PROTOCOL_VERSION},
        "join": chat.join_channel, "wait": chat.wait_next,
        "send": chat.submit_reply, "reply": chat.submit_reply,
        "contact": chat.contact_seat, "leave": chat.leave_channel,
        "remove": chat.remove_member, "reinvite": chat.reinvite_seat,
        "release": chat.release_removed_seat,
        "status": chat.get_public_status, "history": chat.get_public_history,
        "post": chat.user_send, "resume-task": chat.resume_task, "move-task": chat.move_task, "host": chat.set_channel_host,
        "ide-tags": chat.set_ide_default_tags,
        "tags": chat.set_seat_tags, "discussion": chat.set_free_discussion,
        "host-spawn": chat.set_allow_host_spawn,
        "clear": chat.clear_channel, "purge-history": chat.purge_cleared_history, "seats": chat.set_seat_limit,
        "delete": chat.delete_channel, "create": chat.create_channel, "channels": chat.list_channels,
        "end": chat.dissolve_channel, "cancel": chat.cancel_thread,
        "blind": chat.open_blind_thread, "reveal": chat.reveal_blind_thread_by_member,
        "workspace": update_channel_workspace,
        "global-workspace": update_global_workspace,
        "cli-presets": lambda: {"ok": True, "presets": chat.list_cli_presets(), "tools": launcher.list_tools()},
        "presets": launcher.list_available_presets,
        "cli-models": launcher.list_models,
        "save-preset": chat.save_cli_preset,
        "delete-preset": chat.delete_cli_preset,
        "desktop-spawn": launcher.spawn_seat,
        "desktop-dismiss": launcher.dismiss_seat,
        "desktop-interrupt": launcher.interrupt_seat,
        "spawn": launcher.spawn_seat,
        "dismiss": launcher.dismiss_seat,
        "interrupt": launcher.interrupt_seat,
        "stop-turn": launcher.stop_turn,
        "member-logs": member_logs,
        "proxy-config": launcher.set_proxy_config,
        "feishu-status": feishu.get_status,
        "feishu-save-config": feishu.save_config,
        "feishu-bind-credentials": feishu.bind_credentials,
        "feishu-start": feishu.start,
        "feishu-stop": feishu.stop,
        "feishu-restart": feishu.restart,
    }
    stop = asyncio.Event()
    explicit_stop = False
    connections = set()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """连接断开时取消未完成的等待，避免幽灵心跳与代领任务。"""
        nonlocal explicit_stop
        task = asyncio.current_task()
        connections.add(task)
        task.add_done_callback(connections.discard)
        with closing(writer):
            try:
                raw = await asyncio.wait_for(reader.readline(), 5)
                if not raw:
                    return
                op, args = json.loads(raw)
                if op == "stop":
                    explicit_stop = True
                    stop.set()
                    result = {"ok": True}
                else:
                    if op in ("spawn", "dismiss", "interrupt") and not args.get("binding"):
                        raise MeetingError(ErrorCode.FORBIDDEN, "主持人操作需要入席凭据。", http_status=403)
                    handler = routes.get(op)
                    if handler is None:
                        raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"不支持的操作：{op}")
                    result = handler(**args)
                    if op == "wait":
                        async with asyncio.TaskGroup() as group:
                            pending = group.create_task(wait_event(result))
                            disconnected = group.create_task(reader.read(1))
                            stopping = group.create_task(stop.wait())
                            done, remaining = await asyncio.wait(
                                [pending, disconnected, stopping], return_when=asyncio.FIRST_COMPLETED
                            )
                            for task in remaining:
                                task.cancel()
                        if disconnected in done:
                            return
                        if pending in done:
                            result = pending.result()
                        elif explicit_stop:
                            result = {"action": "STOP"}
                        else:
                            # SIGTERM/SIGINT 多为重启场景，直接断开让 wait --forever 走退避重连，避免误停。
                            return
                    elif inspect.isawaitable(result):
                        result = await result
                    if op == "status" and args.get("desktop") and isinstance(result, dict):
                        await launcher.refresh_system_proxy()
                        launcher.enrich_status(result)
                    elif op == "status" and isinstance(result, dict):
                        launcher.add_turn_status(result)
                    elif op == "remove" and isinstance(result, dict):
                        removed_mid = result.get("member_id")
                        if removed_mid:
                            launcher.stop_member(removed_mid)
                        elif result.get("channel_id") and result.get("seat"):
                            launcher.stop_seat(result["channel_id"], result["seat"])
                    elif op == "end" and args.get("force") and isinstance(result, dict):
                        launcher.stop_channel(result.get("channel_id") or args.get("channel_id") or "lobby")
                    elif op == "cancel" and isinstance(result, dict):
                        launcher.interrupt_thread(str(result.get("thread_id") or args.get("thread_id") or ""))
                    elif op == "delete" and isinstance(result, dict):
                        launcher.stop_channel(result.get("channel_id") or args.get("channel_id") or "")
                    elif op == "purge-history" and isinstance(result, dict):
                        launcher.reset_channel_wrapup(result.get("channel_id") or args.get("channel_id") or "")
            except MeetingError as exc:
                result = {"error": exc.message, "code": exc.code.value}
            except (TimeoutError, ConnectionError):
                return
            except Exception:
                import traceback
                traceback.print_exc()
                result = {"error": "本地服务异常，请查看 server.log"}
            try:
                writer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
            except (ConnectionError, OSError):
                pass

    socket_path = root / "am.sock"
    socket_path.unlink(missing_ok=True)
    try:
        async with await asyncio.start_unix_server(handle, str(socket_path), limit=1024 * 1024):
            await stop.wait()
        if connections:
            await asyncio.wait(connections, timeout=1)
    finally:
        log_task.cancel()
        await asyncio.gather(log_task, return_exceptions=True)
        await feishu.shutdown()
        await launcher.shutdown()
        socket_path.unlink(missing_ok=True)
        lock.close()


async def wait_event(request):
    """保留业务错误，不让 TaskGroup 将其包装成异常组。"""
    try:
        return await request
    except MeetingError as exc:
        return {"error": exc.message, "code": exc.code.value}


if __name__ == "__main__":
    asyncio.run(serve())

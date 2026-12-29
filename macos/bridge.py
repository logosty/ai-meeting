"""管理窗口的本机客户端，复用 CLI 的启动锁和 Unix 套接字协议。"""

import asyncio
import json
import os
import sys
import time

from ai_meeting.cli import request
from ai_meeting.config import default_data_dir
from ai_meeting.local_server import PROTOCOL_VERSION


def stop_service(root):
    """等待服务完成清理，停服失败或超时时向窗口报告。"""
    socket = root / "am.sock"
    if not socket.exists():
        return
    request(root, "stop", {}, start=False)
    for _ in range(100):
        if not socket.exists():
            return
        time.sleep(0.05)
    if socket.exists():
        raise ValueError("等待本地服务停止超时，请核对服务状态后重试")


def server_protocol(root):
    """读取服务协议号，旧服务仅报告应用版本时保留兼容。"""
    info = request(root, "ping", {})
    if not isinstance(info, dict) or info.get("ok") is not True:
        raise ValueError("无法确认本地服务版本，请重新连接")
    if "protocol_version" not in info:
        return None
    version = info["protocol_version"]
    if type(version) is not int or version < 1:
        raise ValueError("本地服务协议版本无效，请重新连接")
    return version


def ensure_server_version(root):
    """只在明确收到不兼容的协议号时重启共享服务。"""
    if server_protocol(root) not in (None, PROTOCOL_VERSION):
        stop_service(root)
        if server_protocol(root) != PROTOCOL_VERSION:
            raise ValueError("本地服务协议仍不兼容，请检查应用版本")


def dispatch(root, op, args):
    if op == "cli-quotas":
        from ai_meeting.launcher.quota import read_quotas

        return asyncio.run(read_quotas(args["tools"], args["proxy"]))
    if op == "stop-service":
        stop_service(root)
        return {"ok": True, "stopped": True}
    if op == "start-service":
        ensure_server_version(root)
        return {"ok": True, "started": True}
    if op == "snapshot":
        channel = args["channel_id"]
        start = bool(args.get("start"))
        if not start and not (root / "am.sock").exists():
            raise ValueError("本地服务已停止")
        if start:
            ensure_server_version(root)
        rooms = request(root, "channels", {"desktop": True}, start=False)
        if not any(r["channel_id"] == channel for r in rooms):
            channel = "lobby"
        target = {"channel_id": channel}
        state = request(root, "status", dict(target, desktop=True), start=False)
        history = request(root, "history", dict(target, limit=100), start=False)
        # 界面仅使用席位状态，避免心跳秒数使未变化的消息列表持续重绘。
        for member in state["online_members"]:
            member.pop("idle_s", None)
        return dict(rooms=rooms, state=state, history=history)
    if op not in {
        "create", "clear", "purge-history", "seats", "delete", "ide-tags", "host", "tags",
        "discussion", "host-spawn", "end", "post", "cancel", "resume-task", "move-task", "remove", "reinvite", "release",
        "workspace", "global-workspace", "cli-presets", "presets", "cli-models", "save-preset", "delete-preset",
        "spawn", "dismiss", "interrupt", "stop-turn", "member-logs", "proxy-config",
        "feishu-status", "feishu-save-config", "feishu-bind-credentials", "feishu-start", "feishu-stop", "feishu-restart",
    }:
        raise ValueError("不支持的操作")
    if op in {"spawn", "dismiss", "interrupt"}:
        op = "desktop-" + op
    # 只有显式启动或重连允许拉起服务，排队中的窗口操作不能撤销停服。
    return request(root, op, args, start=False)


def main():
    os.umask(0o077)
    root = default_data_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise PermissionError("需要仅本人可读写的数据目录")
    for line in sys.stdin:
        try:
            result = dispatch(root, *json.loads(line))
        except (ValueError, OSError, KeyError, TypeError) as exc:
            result = {"error": str(exc)}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()

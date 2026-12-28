"""管理窗口的本机客户端，复用 CLI 的启动锁和 Unix 套接字协议。"""

import asyncio
import json
import os
import sys
import time

from ai_meeting.cli import request
from ai_meeting.config import default_data_dir
from ai_meeting.local_server import SERVER_VERSION


def ensure_server_version(root):
    """确保后台 local_server 与当前应用协议版本一致，旧版本自动重启。"""
    try:
        info = request(root, "ping", {})
        if isinstance(info, dict) and info.get("server_version") == SERVER_VERSION:
            return
    except ValueError:
        pass
    try:
        request(root, "stop", {})
    except ValueError:
        pass
    for _ in range(40):
        if not (root / "am.sock").exists():
            break
        time.sleep(0.05)


def dispatch(root, op, args):
    if op == "cli-quotas":
        from ai_meeting.launcher.quota import read_quotas

        return asyncio.run(read_quotas(args["tools"], args["proxy"]))
    if op == "stop-service":
        if (root / "am.sock").exists():
            try:
                request(root, "stop", {})
            except ValueError:
                pass
        for _ in range(100):
            if not (root / "am.sock").exists():
                break
            time.sleep(0.05)
        return {"ok": True, "stopped": True}
    if op == "start-service":
        ensure_server_version(root)
        request(root, "ping", {})
        return {"ok": True, "started": True}
    if op == "snapshot":
        channel = args["channel_id"]
        start = bool(args.get("start"))
        if not start and not (root / "am.sock").exists():
            raise ValueError("本地服务已停止")
        if start:
            ensure_server_version(root)
        try:
            rooms = request(root, "channels", {"desktop": True}, start=start)
        except ValueError as exc:
            if start and "unexpected keyword" in str(exc):
                ensure_server_version(root)
                rooms = request(root, "channels", {"desktop": True}, start=start)
            else:
                raise
        if not any(r["channel_id"] == channel for r in rooms):
            channel = "lobby"
        target = {"channel_id": channel}
        state = request(root, "status", dict(target, desktop=True), start=start)
        history = request(root, "history", dict(target, limit=100), start=start)
        # 界面仅使用席位状态，避免心跳秒数使未变化的消息列表持续重绘。
        for member in state["online_members"]:
            member.pop("idle_s", None)
        return dict(rooms=rooms, state=state, history=history)
    if op not in {
        "create", "clear", "purge-history", "seats", "delete", "ide-tags", "host", "tags",
        "discussion", "host-spawn", "end", "post", "cancel", "remove", "reinvite", "release",
        "workspace", "global-workspace", "cli-presets", "presets", "cli-models", "save-preset", "delete-preset",
        "spawn", "dismiss", "interrupt", "stop-turn", "member-logs", "proxy-config",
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

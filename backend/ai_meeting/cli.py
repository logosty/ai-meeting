"""AI Meeting 轻量客户端。只用标准库，不加载 Web 或模型 SDK。"""

import argparse
import fcntl
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

from ai_meeting.config import default_data_dir
from ai_meeting.storage.logs import rotate_if_needed


def connect(root: Path, start: bool) -> socket.socket:
    """仅在第一次需要服务时启动，在锁内复查其他 IDE 的启动结果。"""
    path = str(root / "am.sock")

    def dial():
        client = socket.socket(socket.AF_UNIX)
        try:
            client.settimeout(3)
            client.connect(path)
            return client
        except OSError:
            client.close()
            raise

    offline = (FileNotFoundError, ConnectionRefusedError)
    try:
        return dial()
    except offline:
        if not start:
            raise ValueError("服务未运行") from None
    with (root / "start.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return dial()
        except offline:
            rotate_if_needed(root / "server.log")
            with (root / "server.log").open("ab") as log:
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-m", "ai_meeting.local_server"],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    start_new_session=True, cwd=root,
                )
            for _ in range(150):
                time.sleep(0.03)
                try:
                    return dial()
                except offline:
                    if proc.poll() is not None:
                        break
            raise ValueError(f"启动失败，请查看 {root / 'server.log'}") from None


def request(root, op, args, *, raise_transient=False, start=True):
    """只有等待可以安全重连，发送中断时禁止盲目重放。"""
    data = json.dumps([op, args], ensure_ascii=False).encode() + b"\n"
    if len(data) > 1024 * 1024:
        raise ValueError("请求过大")
    for attempt in range(3):
        try:
            with connect(root, start and op != "stop") as client:
                client.settimeout(90 if op == "wait" else (45 if op == "cli-models" else 15))
                client.sendall(data)
                with client.makefile("rb") as stream:
                    line = stream.readline()
                if not line.endswith(b"\n"):
                    raise ConnectionError("服务已断开")
                result = json.loads(line)
                if isinstance(result, dict) and "error" in result:
                    raise ValueError(result["error"])
                return result
        except (ConnectionError, TimeoutError):
            if op != "wait" or attempt == 2:
                if raise_transient:
                    raise
                raise ValueError("连接中断，请核对状态，勿重复提交") from None
            time.sleep(0.2)


def parse():
    parser = argparse.ArgumentParser(prog="am", description="AI Meeting 本地聊天室")
    parser.add_argument("-s", "--session", default=os.getenv("AM_SESSION") or os.getenv("CODEX_THREAD_ID"))
    parser.add_argument("-c", "--channel", default=os.getenv("AM_CHANNEL") or "lobby")
    sub = parser.add_subparsers(dest="op", required=True)
    for name in ("status", "leave", "channels", "stop", "presets"):
        sub.add_parser(name)
    spawn = sub.add_parser("spawn", help="按预设拉起托管 CLI 席位")
    spawn.add_argument("preset_id", metavar="preset", help="预设名称、工具名或 preset_id")
    spawn.add_argument("--seat", default="", help="指定空席位（省略自动分配）")
    spawn.add_argument("--tags", nargs="*", default=None, help="顺手为新席位设置标签")
    sub.add_parser("dismiss", help="解散由主持人拉起的临时托管席位").add_argument("seat")
    interrupt = sub.add_parser("interrupt", help="请求停止指定托管席位当前轮次")
    interrupt.add_argument("seat")
    interrupt.add_argument("--turn-id", default="", help="仅停止指定轮次，防止误停下一轮")
    move = sub.add_parser("move-task", help="将同席排队任务上移或下移一位")
    move.add_argument("task_id")
    move.add_argument("direction", choices=("up", "down"))
    end = sub.add_parser("end", help="向在线席位发送结束通知")
    end.add_argument("--force", action="store_true", help="取消本频道未完成任务并强制释放所有席位")
    sub.add_parser("remove", help="移出指定席位并禁止自动重连").add_argument("seat")
    sub.add_parser("reinvite", help="为已移除席位生成一次性邀请码").add_argument("seat")
    sub.add_parser("release", help="解除已移除席位锁定").add_argument("seat")
    sub.add_parser("seats", help="设置当前频道席位数").add_argument("limit", type=int)
    join = sub.add_parser("join")
    join.add_argument("display_name")
    join.add_argument("--seat", default="")
    join.add_argument("--role", dest="role_hint", default="")
    join.add_argument("--invite", dest="invite_code", default="")
    join.add_argument("--replace", action="store_true", help="显式替换本会话旧席")
    wait = sub.add_parser("wait")
    wait.add_argument("--seconds", type=int, help="总等待上限，默认持续等到事件或休眠")
    wait.add_argument("--skip", dest="skip_task_id")
    wait.add_argument("--forever", action="store_true", help="持续待命，忽略空闲休眠")
    sub.add_parser("send").add_argument("content")
    sub.add_parser("progress", help="报告进度，保留托管器自动发送最终结论").add_argument("content")
    reply = sub.add_parser("reply")
    reply.add_argument("content")
    reply.add_argument("--task", dest="task_id")
    contact = sub.add_parser("contact")
    contact.add_argument("to_seat")
    contact.add_argument("content")
    contact.add_argument("--delegate", dest="delegate", action="store_true")
    source = contact.add_mutually_exclusive_group()
    source.add_argument("--parent-task", dest="parent_task_id", help="关联已领取的父任务")
    source.add_argument("--independent", action="store_true", help="明确发起独立委派")
    history = sub.add_parser("history")
    history.add_argument("--after", dest="after_seq", type=int, default=0)
    history.add_argument("--limit", type=int, default=10)
    post = sub.add_parser("post", help="用户从终端发言或派任务")
    post.add_argument("text")
    post.add_argument("--strategy", choices=("queue", "append", "priority", "replace"), default="queue",
                      help="排队、追加要求、优先执行或替换任务")
    sub.add_parser("resume-task", help="恢复暂停或失败的任务").add_argument("task_id")
    post.add_argument("--mode", choices=("chat", "qa", "discuss", "review", "blind"), default="chat")
    post.add_argument("--to", dest="target_seats", nargs="+")
    post.add_argument("--host", dest="host_seat")
    post.add_argument("--path", dest="target_path", default="")
    sub.add_parser("host").add_argument("seat")
    tags = sub.add_parser("tags")
    tags.add_argument("seat")
    tags.add_argument("tags", nargs="*")
    discussion = sub.add_parser("discussion")
    discussion.add_argument("enabled", choices=("on", "off"))
    discussion.add_argument("--limit", type=int)
    sub.add_parser("create").add_argument("topic", nargs="?", default="")
    sub.add_parser("blind").add_argument("topic")
    sub.add_parser("reveal").add_argument("thread_id")
    sub.add_parser("cancel").add_argument("thread_id")
    return vars(parser.parse_args())


def wait_for_event(root, args, state):
    seconds = args.pop("seconds")
    forever = args.pop("forever")
    if seconds is not None and seconds < 1:
        raise ValueError("--seconds 必须为正数")
    deadline = time.monotonic() + seconds if seconds else None
    args["ack_seq"] = state.get("ack")
    failures = 0
    while True:
        if deadline is not None:
            args["wait_seconds"] = max(1, min(60, round(deadline - time.monotonic())))
        try:
            result = request(root, "wait", args, raise_transient=bool(forever))
            failures = 0
        except (ConnectionError, TimeoutError, OSError):
            if not forever:
                raise
            # 持续待命遇服务端重启或短暂断连时退避重连；业务错误（ValueError）不吞掉。
            failures += 1
            time.sleep(min(15, 2 ** min(failures - 1, 4)))
            continue
        args["ack_seq"] = None
        action = result.get("action")
        if action != "WAIT" and not (forever and action == "HOLD"):
            return result
        if deadline is not None and time.monotonic() >= deadline - 0.01:
            return {"action": "WAIT"}


def emit(result):
    if isinstance(result, dict):
        for key in ("ok", "next_step", "reply_instruction", "binding"):
            result.pop(key, None)
        if result.get("action") in ("WAIT", "HOLD") or (
            result.get("action") == "MESSAGE" and not result.get("dissolve")
        ):
            result.pop("hint", None)
        if result.get("action") in ("MESSAGE", "TASK"):
            for key in ("redelivered", "free_discussion", "context"):
                if not result.get(key):
                    result.pop(key, None)
            if result.get("channel_id") == "lobby":
                result.pop("channel_id")
        result = {k: v for k, v in result.items() if v is not None and v != ""}
    print(json.dumps("OK" if result == {} else result, ensure_ascii=False, separators=(",", ":")), flush=True)


def run():
    args = parse()
    op = args.pop("op")
    if op == "post" and args["strategy"] == "queue":
        args.pop("strategy")
    if op == "progress":
        op = "send"
        args["msg_type"] = "PROGRESS"
    session = args.pop("session")
    channel = args.pop("channel")
    managed = os.getenv("AM_MANAGED_WORKER") == "1"
    if managed and op in ("join", "wait"):
        raise ValueError("当前席位由 AI Meeting 托管，无需执行 am join 或 am wait，请直接使用 am send / reply / contact / status。")
    os.umask(0o077)
    root = default_data_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError(f"请确保数据目录仅本人可访问 (0700) {root}")
    if op not in ("stop", "channels", "create", "cancel", "presets"):
        args["channel_id"] = channel
    if op == "discussion":
        args["enabled"] = args["enabled"] == "on"
    if managed and (
        not os.getenv("AM_SESSION") or session != os.getenv("AM_SESSION") or channel != os.getenv("AM_CHANNEL")
    ):
        raise ValueError("托管席位身份缺失或不匹配，请使用本席专用 am")
    if op in ("spawn", "dismiss", "interrupt") or (managed and op == "status"):
        if not session:
            raise ValueError("主持人操作需要入席会话，请用 am -s 会话号 操作")
        key = hashlib.sha256(json.dumps([session, channel]).encode()).hexdigest()
        path = root / "sessions" / key
        if not path.exists():
            raise ValueError("找不到本会话的入席记录，请检查 -s 和 -c")
        state = json.loads(path.read_text())
        if not state.get("binding") or not state.get("seat"):
            raise ValueError("本地入席记录不完整，请重新拉起席位")
        if op != "status":
            args["binding"] = state["binding"]
    if op not in ("join", "wait", "send", "reply", "leave", "contact", "blind", "reveal"):
        emit(request(root, op, args))
        return

    generated = not session
    if generated and op != "join":
        raise ValueError("请用 am -s 会话号 操作本次入席")
    session = session or secrets.token_hex(6)
    key = hashlib.sha256(json.dumps([session, channel]).encode()).hexdigest()
    sessions = root / "sessions"
    sessions.mkdir(exist_ok=True)
    path = sessions / key
    with path.with_suffix(".lock").open("a") as lock:
        if op in ("join", "wait", "leave", "reply"):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("本会话已有操作等待中，请先结束原命令") from None
        state = json.loads(path.read_text()) if path.exists() else {}
        if op == "join":
            replace = args.pop("replace")
            if state and not replace:
                raise ValueError("已有记录，请直接 wait，失效后仅在明确授权时 --replace")
            if state and replace:
                if args["seat"] and args["seat"].upper() != state["seat"]:
                    raise ValueError("更换席位前必须先离席")
                args["seat"] = state["seat"]
            result = request(root, op, dict(args, adapter_type="cli"))
            state = {"binding": result.pop("binding"), "seat": result["seat"], "tasks": {}}
            result.pop("online_members", None)
            result.pop("member_id", None)
            if generated:
                result["session"] = session
        else:
            if not state:
                raise ValueError("找不到本会话的入席记录，请检查 -s 和 -c")
            args["binding"] = state["binding"]
            tasks = state["tasks"]
            if op == "contact":
                independent = args.pop("independent")
                if not args["delegate"] and (independent or args["parent_task_id"]):
                    raise ValueError("关联父任务或独立委派需要 --delegate")
                if not independent and args["delegate"] and not args["parent_task_id"]:
                    args["parent_task_id"] = state.get("active_task_id", "") if managed else ""
                if not args["parent_task_id"]:
                    args.pop("parent_task_id")
            if op == "wait":
                result = wait_for_event(root, args, state)
                if result.get("action") == "MESSAGE":
                    state["ack"] = result["seq"]
                else:
                    state.pop("ack", None)
                if result.get("action") == "TASK":
                    tasks[result["task_id"]] = [result["thread_id"], result.pop("reply_type")]
            else:
                if op == "reply":
                    task = args["task_id"]
                    if managed and not task:
                        raise ValueError("托管席位手动交卷须用 --task 指定原任务编号")
                    if not task and len(tasks) == 1:
                        task = next(iter(tasks))
                    if task not in tasks:
                        raise ValueError("请用 --task 指定已领取的任务")
                    args["ack_seq"] = state.pop("ack", None)
                    args["task_id"] = task
                    args["thread_id"], args["msg_type"] = tasks[task]
                result = request(root, op, args)
                if op == "reply":
                    tasks.pop(task)
        if op == "leave" or result.get("action") == "REMOVED":
            path.unlink(missing_ok=True)
        elif op in ("join", "reply", "wait"):
            # 消息交给终端后，下次等待才确认。中断时宁可重复，不提前丢弃。
            if result.get("action") == "MESSAGE":
                emit(result.copy())
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            tmp.replace(path)
            if result.get("action") == "MESSAGE":
                return
        emit(result)


def main():
    try:
        run()
    except (OSError, ValueError) as exc:
        sys.exit(f"am: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()

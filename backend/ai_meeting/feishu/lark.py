"""lark-cli 消息解析与回复/编辑异步封装。"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from typing import Any

from ai_meeting.launcher.runtime import build_runtime_env


@dataclass(slots=True)
class IncomingFeishuMessage:
    """规范化后的飞书入站消息。"""

    message_id: str
    root_id: str
    parent_id: str
    chat_id: str
    chat_type: str
    sender_open_id: str
    message_type: str
    text: str
    create_time_ms: int


def _clean_mentions(text: str, mentions: Any) -> str:
    cleaned = re.sub(r"@_user_\d+", "", text or "")
    if isinstance(mentions, list):
        for item in mentions:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            name = str(item.get("name") or "").strip()
            if key:
                cleaned = cleaned.replace(key, "")
            if name:
                cleaned = cleaned.replace(f"@{name}", "")
    return cleaned.strip()


def _extract_text(message_type: str, content_raw: str, mentions: Any = None) -> str:
    if not content_raw:
        return ""
    stripped = content_raw.strip()
    # lark-cli event consume 输出的 content 默认已是预渲染后的可读文本；若为原始 JSON 则按类型解包。
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            if message_type == "text" and "text" in parsed:
                return _clean_mentions(str(parsed.get("text") or ""), mentions)
            if message_type == "post" and ("content" in parsed or "title" in parsed):
                parts: list[str] = []
                title = str(parsed.get("title") or "").strip()
                if title:
                    parts.append(title)
                content_blocks = parsed.get("content")
                if isinstance(content_blocks, list):
                    for line in content_blocks:
                        if not isinstance(line, list):
                            continue
                        line_text = "".join(
                            str(node.get("text") or "")
                            for node in line
                            if isinstance(node, dict) and node.get("tag") in ("text", "a")
                        )
                        if line_text.strip():
                            parts.append(line_text.strip())
                return _clean_mentions("\n".join(parts), mentions)
    return _clean_mentions(content_raw, mentions)


def parse_event_message(payload: dict[str, Any]) -> IncomingFeishuMessage | None:
    """从 lark-cli event consume 输出的一行 JSON 解析 im.message.receive_v1 消息（兼容扁平与嵌套结构）。"""
    if not isinstance(payload, dict):
        return None

    # 1. lark-cli event consume 扁平格式（顶层直接含 message_id / sender_id / content）
    if "message_id" in payload or ("id" in payload and "sender_id" in payload):
        sender_type = str(payload.get("sender_type") or "").strip().lower()
        if sender_type in ("app", "bot"):
            return None
        message_id = str(payload.get("message_id") or payload.get("id") or "").strip()
        open_id = str(payload.get("sender_id") or "").strip()
        if not message_id or not open_id:
            return None
        msg_type = str(payload.get("message_type") or "text").strip().lower()
        text = _extract_text(msg_type, str(payload.get("content") or ""), payload.get("mentions"))
        try:
            create_time_ms = int(payload.get("create_time") or payload.get("timestamp") or 0)
        except (TypeError, ValueError):
            create_time_ms = 0
        return IncomingFeishuMessage(
            message_id=message_id,
            root_id=str(payload.get("root_id") or "").strip(),
            parent_id=str(payload.get("reply_to") or payload.get("parent_id") or "").strip(),
            chat_id=str(payload.get("chat_id") or "").strip(),
            chat_type=str(payload.get("chat_type") or "").strip().lower() or "p2p",
            sender_open_id=open_id,
            message_type=msg_type,
            text=text,
            create_time_ms=create_time_ms,
        )

    # 2. 兼容飞书原始嵌套结构（event.message / event.sender）
    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    if not isinstance(event, dict):
        return None
    msg = event.get("message")
    sender = event.get("sender")
    if not isinstance(msg, dict) or not isinstance(sender, dict):
        return None
    if str(sender.get("sender_type") or "").strip().lower() in ("app", "bot"):
        return None

    sender_id = sender.get("sender_id")
    open_id = str(sender_id.get("open_id") or "").strip() if isinstance(sender_id, dict) else ""
    message_id = str(msg.get("message_id") or "").strip()
    if not message_id or not open_id:
        return None

    msg_type = str(msg.get("message_type") or "").strip().lower()
    text = _extract_text(msg_type, str(msg.get("content") or ""), msg.get("mentions"))
    try:
        create_time_ms = int(msg.get("create_time") or 0)
    except (TypeError, ValueError):
        create_time_ms = 0

    return IncomingFeishuMessage(
        message_id=message_id,
        root_id=str(msg.get("root_id") or "").strip(),
        parent_id=str(msg.get("parent_id") or "").strip(),
        chat_id=str(msg.get("chat_id") or "").strip(),
        chat_type=str(msg.get("chat_type") or "").strip().lower() or "p2p",
        sender_open_id=open_id,
        message_type=msg_type,
        text=text,
        create_time_ms=create_time_ms,
    )


def split_markdown_chunks(text: str, max_chars: int = 3500) -> list[str]:
    """将超长 Markdown 按段落/换行安全切分为多段。"""
    body = (text or "").strip()
    if not body:
        return ["（无输出内容）"]
    limit = max(500, int(max_chars or 3500))
    if len(body) <= limit:
        return [body]

    chunks: list[str] = []
    remaining = body
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def _run_lark_cli(
    lark_bin: str,
    args: list[str],
    *,
    timeout: float = 30.0,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    env = build_runtime_env()
    env.setdefault("HOME", os.path.expanduser("~"))
    proc = await asyncio.create_subprocess_exec(
        lark_bin,
        *args,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    input_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(input=input_bytes), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "lark-cli 调用超时"
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


async def probe_lark_profile(lark_bin: str, profile: str) -> dict[str, Any]:
    """查询指定 lark-cli profile 的绑定 App ID 与机器人就绪状态。"""
    code, stdout, _ = await _run_lark_cli(
        lark_bin,
        ["--profile", profile, "auth", "status"],
        timeout=10.0,
    )
    if code != 0 or not stdout:
        return {"bound_app_id": "", "bot_ready": False}
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return {"bound_app_id": "", "bot_ready": False}
    if not isinstance(data, dict):
        return {"bound_app_id": "", "bot_ready": False}
    identities = data.get("identities") if isinstance(data.get("identities"), dict) else {}
    bot_info = identities.get("bot") if isinstance(identities.get("bot"), dict) else {}
    return {
        "bound_app_id": str(data.get("appId") or "").strip(),
        "bot_ready": bool(bot_info.get("available")),
    }


async def bind_lark_credentials(
    *,
    lark_bin: str,
    profile: str,
    app_id: str,
    app_secret: str,
    brand: str = "feishu",
) -> tuple[bool, str]:
    """通过 stdin 将 App ID / App Secret 写入 lark-cli 命名 profile（不覆盖默认 profile，不落明文）。"""
    clean_brand = "lark" if (brand or "").strip().lower() == "lark" else "feishu"
    args = [
        "config",
        "init",
        "--name",
        profile,
        "--app-id",
        app_id,
        "--app-secret-stdin",
        "--brand",
        clean_brand,
        "--force-init",
    ]
    code, stdout, stderr = await _run_lark_cli(
        lark_bin,
        args,
        timeout=20.0,
        stdin_text=f"{app_secret}\n",
    )
    if code != 0:
        return False, stderr or stdout or f"lark-cli exit {code}"
    return True, ""


def _extract_reply_message_id(stdout: str) -> str:
    if not stdout:
        return ""
    # 优先整体解析（支持 pretty-printed 多行 JSON），失败再按行兜底。
    candidates: list[Any] = []
    try:
        candidates.append(json.loads(stdout))
    except json.JSONDecodeError:
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    candidates.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    for data in candidates:
        if not isinstance(data, dict):
            continue
        if data.get("message_id"):
            return str(data["message_id"])
        inner = data.get("data")
        if isinstance(inner, dict) and inner.get("message_id"):
            return str(inner["message_id"])
    return ""


async def reply_feishu_message(
    *,
    lark_bin: str,
    profile: str,
    message_id: str,
    markdown: str,
    reply_in_thread: bool = False,
) -> tuple[bool, str, str]:
    """通过 lark-cli 回复指定飞书消息，返回 (ok, reply_message_id, error)。"""
    args = [
        "--profile",
        profile,
        "im",
        "+messages-reply",
        "--as",
        "bot",
        "--message-id",
        message_id,
        "--markdown",
        markdown,
    ]
    if reply_in_thread:
        args.append("--reply-in-thread")
    code, stdout, stderr = await _run_lark_cli(lark_bin, args)
    if code != 0:
        return False, "", stderr or stdout or f"lark-cli exit {code}"
    return True, _extract_reply_message_id(stdout), ""


async def edit_feishu_message(
    *,
    lark_bin: str,
    profile: str,
    message_id: str,
    markdown: str,
) -> tuple[bool, str]:
    """原地编辑已发出的机器人消息（支持 Markdown）。"""
    args = [
        "--profile",
        profile,
        "im",
        "+messages-edit",
        "--as",
        "bot",
        "--message-id",
        message_id,
        "--markdown",
        markdown,
    ]
    code, stdout, stderr = await _run_lark_cli(lark_bin, args)
    if code != 0:
        return False, stderr or stdout or f"lark-cli exit {code}"
    return True, ""

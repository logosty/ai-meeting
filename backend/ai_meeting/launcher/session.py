"""CLI 与常驻会话接口、轮次结果及进程控制。"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import signal
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

_ACP_STREAM_LIMIT = 8 * 1024 * 1024
_DEFAULT_MODEL_SENTINELS = {"", "default", "auto"}
EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _soft_cancel_timeout() -> float:
    """返回软中断（session/cancel 或 turn/interrupt）等待本轮优雅收尾的超时秒数。"""
    raw = (os.getenv("AI_MEETING_SOFT_CANCEL_TIMEOUT") or "5.0").strip()
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 5.0


def _truncate(text: str, limit: int = 800) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"...（已截断，共 {len(text)} 字符）"


def _is_explicit_model(model: str) -> bool:
    return (model or "").strip().lower() not in _DEFAULT_MODEL_SENTINELS


def _extract_command_text(raw_input: Any, title: str = "") -> str:
    if isinstance(raw_input, dict):
        for key in ("CommandLine", "command", "cmd", "script", "input"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list) and val:
                return shlex.join(str(x) for x in val)
    elif isinstance(raw_input, str) and raw_input.strip():
        return raw_input.strip()
    return (title or "").strip()


@dataclass(slots=True)
class TurnResult:
    """单轮 CLI 执行结果。"""

    conversation_id: str = ""
    response: str = ""
    status: str = ""
    cancelled: bool = False
    error: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    delegated: bool = False
    left: bool = False
    commands_run: list[str] = field(default_factory=list)


def _am_commands(command: str, depth: int = 0):
    """仅识别命令位置的 am，保留引号中的参数边界。"""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return
    words: list[str] = []
    for token in [*tokens, ";"]:
        if not re.fullmatch(r"[;&|\n]+", token):
            words.append(token)
            continue
        args, words = words, []
        while args and re.match(r"^[a-zA-Z_]\w*=", args[0]):
            args.pop(0)
        if not args:
            continue
        program = Path(args.pop(0)).name
        if program in {"sh", "zsh", "bash"} and depth < 3:
            for idx, arg in enumerate(args):
                if arg == "--" or not arg.startswith("-") or arg.startswith("--"):
                    break
                if arg == "-c" or "c" in arg[1:]:
                    if idx + 1 < len(args):
                        yield from _am_commands(args[idx + 1], depth + 1)
                    break
        elif program == "am":
            while args:
                if args[0] in {"-s", "-c", "--session", "--channel"}:
                    args = args[2:]
                elif args[0].startswith(("--session=", "--channel=", "-s=", "-c=")):
                    args = args[1:]
                else:
                    break
            if args:
                yield args


def _record_shell_command(
    result: TurnResult,
    command: str,
    *,
    seen_ids: set[str] | None = None,
    call_id: str = "",
) -> None:
    """记录执行过的 shell 命令并识别委派与离席指令。"""
    cmd = (command or "").strip()
    if not cmd:
        return
    if seen_ids is not None and call_id:
        if call_id in seen_ids:
            return
        seen_ids.add(call_id)
    result.commands_run.append(cmd)
    for args in _am_commands(cmd):
        if args[0] == "contact" and "--delegate" in args[1:]:
            result.delegated = True
        elif args == ["leave"]:
            result.left = True


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
        return
    except TimeoutError:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    await proc.wait()


class BasePersistentSession(ABC):
    """常驻 CLI 多轮会话抽象。"""

    @abstractmethod
    async def send_turn(
        self,
        *,
        prompt: str,
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> TurnResult:
        """向常驻进程发送一轮用户输入并等待本轮结束。"""

    @abstractmethod
    async def close(self) -> None:
        """关闭常驻子进程并回收进程组。"""


class BaseCliAdapter(ABC):
    """CLI 工具适配器基类。"""

    tool: str
    proxy_config: dict[str, Any] | None = None

    @abstractmethod
    def probe(self) -> dict[str, Any]:
        """探测本机 CLI 是否安装及路径。"""

    @abstractmethod
    async def list_models(self) -> list[dict[str, str]]:
        """获取可用模型列表。"""

    @abstractmethod
    async def open_session(
        self,
        *,
        cwd: str,
        model: str,
        effort: str = "",
        session_id: str = "",
        env: dict[str, str] | None = None,
    ) -> BasePersistentSession:
        """创建并启动一个常驻流式 CLI 会话。"""

    @abstractmethod
    def resume_command(self, session_id: str) -> str:
        """返回供用户在终端手动接管的 resume 命令。"""

"""本机 CLI 适配器抽象与 Antigravity CLI (agy) 常驻流式实现。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

DEFAULT_EXTRA_PATHS = (
    str(Path.home() / ".local/bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
)

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


def build_runtime_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构建补齐常用工具路径的子进程环境变量，兼容 GUI App 启动环境。"""
    env = dict(os.environ)
    raw_path = env.get("PATH", "")
    parts = [p for p in raw_path.split(os.pathsep) if p]
    for candidate in DEFAULT_EXTRA_PATHS:
        if candidate not in parts:
            parts.insert(0, candidate)
    env["PATH"] = os.pathsep.join(parts)
    if extra:
        env.update(extra)
    return env


def resolve_binary(name: str) -> str | None:
    """在补齐后的 PATH 中解析可执行文件路径。"""
    env = build_runtime_env()
    return shutil.which(name, path=env.get("PATH"))


def _truncate(text: str, limit: int = 800) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"...（已截断，共 {len(text)} 字符）"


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


class AgyPersistentSession(BasePersistentSession):
    """基于 agy --input-format stream-json 的常驻低延迟会话。"""

    def __init__(
        self,
        *,
        binary: str,
        cwd: str,
        model: str,
        effort: str = "",
        session_id: str = "",
        env: dict[str, str] | None = None,
    ) -> None:
        self._binary = binary
        self._cwd = cwd
        self._model = model
        self._effort = effort
        self._session_id = session_id
        self._env = env
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_lines: list[str] = []
        self._stderr_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        cmd = [
            self._binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            self._model,
            "--dangerously-skip-permissions",
            "--print-timeout",
            "0",
        ]
        if self._effort:
            cmd.extend(["--effort", self._effort])
        if self._session_id:
            cmd.extend(["--resume", self._session_id])

        self._stderr_lines = []
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self._cwd,
            env=build_runtime_env(self._env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_lines.append(line)
                    if len(self._stderr_lines) > 20:
                        self._stderr_lines.pop(0)
        except asyncio.CancelledError:
            pass

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if self._stderr_task is not None and not self._stderr_task.done():
            self._stderr_task.cancel()
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            await _terminate_process_group(proc)
        if self._stderr_task is not None:
            try:
                await self._stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            self._stderr_task = None

    async def send_turn(
        self,
        *,
        prompt: str,
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> TurnResult:
        async with self._lock:
            if self._proc is None or self._proc.returncode is not None:
                await self.start()
            proc = self._proc
            assert proc is not None and proc.stdin is not None and proc.stdout is not None

            result = TurnResult(conversation_id=self._session_id)
            text_chunks: list[str] = []

            async def _emit(entry: dict[str, Any]) -> None:
                if on_event is not None:
                    await on_event(entry)

            # 写入本轮 NDJSON 用户消息。
            payload_line = json.dumps(
                {"event": "user", "message": {"content": prompt}},
                ensure_ascii=False,
            ).encode("utf-8") + b"\n"
            try:
                proc.stdin.write(payload_line)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                await self.close()
                await self.start()
                proc = self._proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(payload_line)
                await proc.stdin.drain()

            async def _read_turn() -> None:
                assert proc.stdout is not None
                final_chunks: list[str] = []
                saw_tool = False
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
                        await _emit({"kind": "raw", "detail": _truncate(line)})
                        continue

                    event_type = payload.get("event")
                    if event_type == "init":
                        cid = str(payload.get("conversation_id") or "")
                        if cid:
                            result.conversation_id = cid
                            self._session_id = cid
                        init_info = payload.get("init") or {}
                        await _emit(
                            {
                                "kind": "init",
                                "detail": f"模型 {init_info.get('model') or self._model} · 目录 {init_info.get('cwd') or self._cwd}",
                                "conversation_id": cid,
                            }
                        )
                    elif event_type == "step_update":
                        step = payload.get("step_update") or {}
                        cid = str(step.get("conversation_id") or "")
                        if cid and not result.conversation_id:
                            result.conversation_id = cid
                            self._session_id = cid
                        step_type = str(step.get("step_type") or "")
                        state = str(step.get("state") or "")
                        if step_type == "tool":
                            saw_tool = True
                            final_chunks.clear()
                            tool_name = str(step.get("tool_name") or "tool")
                            info = step.get("tool_info") or {}
                            params = info.get("parameters") or {}
                            command = str(params.get("CommandLine") or "")
                            if tool_name == "run_command" and command and state == "ACTIVE":
                                result.commands_run.append(command)
                                if "am " in command and "--delegate" in command:
                                    result.delegated = True
                                if "am leave" in command:
                                    result.left = True
                            summary = command or json.dumps(params, ensure_ascii=False)
                            output = str(info.get("output") or "")
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": tool_name,
                                    "detail": _truncate(summary, 300),
                                    "output": _truncate(output, 600) if output else "",
                                }
                            )
                        elif step_type == "agent_response":
                            delta = str(step.get("text_delta") or "")
                            if delta:
                                text_chunks.append(delta)
                                final_chunks.append(delta)
                    elif event_type == "result":
                        res = payload.get("result") or {}
                        cid = str(res.get("conversation_id") or "")
                        if cid:
                            result.conversation_id = cid
                            self._session_id = cid
                        result.status = str(res.get("status") or "")
                        raw_response = str(res.get("response") or "")
                        tail_response = "".join(final_chunks).strip()
                        # 若本轮发生过工具调用且工具后有最终正文，仅保留工具完成后的结论，剔除过渡旁白。
                        result.response = tail_response if (saw_tool and tail_response) else raw_response
                        if res.get("error"):
                            result.error = _truncate(str(res["error"]), 500)
                        if isinstance(res.get("usage"), dict):
                            result.usage = res["usage"]
                        await _emit(
                            {
                                "kind": "result",
                                "status": result.status,
                                "detail": _truncate(result.response.strip() or "(无文本输出)", 800),
                                "usage": result.usage,
                            }
                        )
                        return

            read_task = asyncio.create_task(_read_turn())
            cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
            try:
                if cancel_task is None:
                    await read_task
                else:
                    done, pending = await asyncio.wait(
                        [read_task, cancel_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if cancel_task in done:
                        result.cancelled = True
                        read_task.cancel()
                        await self.close()
                        try:
                            await read_task
                        except (asyncio.CancelledError, Exception):
                            pass
                    else:
                        cancel_task.cancel()
                        try:
                            await cancel_task
                        except asyncio.CancelledError:
                            pass
            finally:
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()

            if not result.response and text_chunks:
                result.response = "".join(text_chunks)
            if result.cancelled:
                result.status = "CANCELLED"
            elif not result.status:
                # stdout 在未收到 result 前提前 EOF，说明常驻进程已退出。
                rc = proc.returncode
                if rc is None:
                    await asyncio.sleep(0.05)
                    rc = proc.returncode
                err_text = "\n".join(self._stderr_lines[-5:]).strip()
                result.error = _truncate(err_text or f"CLI 提前退出（码 {rc}）", 500)
                result.status = "ERROR"
                await self.close()
            return result


class AgyAdapter(BaseCliAdapter):
    """Google Antigravity CLI (agy) 无头适配器。"""

    tool = "agy"

    def _binary(self) -> str | None:
        override = (os.getenv("AI_MEETING_AGY_BIN") or "").strip()
        if override:
            path = Path(override).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
            return resolve_binary(override)
        return resolve_binary("agy")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {"tool": self.tool, "available": bool(path), "path": path or ""}

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"agy --resume {sid}" if sid else ""

    async def list_models(self) -> list[dict[str, str]]:
        binary = self._binary()
        if not binary:
            return []
        proc = await asyncio.create_subprocess_exec(
            binary,
            "models",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=build_runtime_env(),
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return []
        if proc.returncode != 0:
            return []
        models: list[dict[str, str]] = []
        for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or "\t" not in line:
                continue
            model_id, label = line.split("\t", 1)
            model_id = model_id.strip()
            label = label.strip()
            if model_id:
                models.append({"id": model_id, "label": label or model_id})
        return models

    async def open_session(
        self,
        *,
        cwd: str,
        model: str,
        effort: str = "",
        session_id: str = "",
        env: dict[str, str] | None = None,
    ) -> BasePersistentSession:
        binary = self._binary()
        if not binary:
            raise RuntimeError("未检测到 agy 命令，请先安装 Antigravity CLI。")
        session = AgyPersistentSession(
            binary=binary,
            cwd=cwd,
            model=model,
            effort=effort,
            session_id=session_id,
            env=env,
        )
        await session.start()
        return session

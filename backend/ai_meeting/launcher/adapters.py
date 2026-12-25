"""本机 CLI 适配器抽象与 Antigravity / Codex / Kiro / TRAE 托管实现。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import tomllib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

SUPPORTED_CLI_TOOLS: tuple[str, ...] = ("agy", "codex", "kiro", "trae")

TOOL_DISPLAY_NAMES: dict[str, str] = {
    "agy": "Antigravity",
    "codex": "Codex",
    "kiro": "Kiro",
    "trae": "TRAE",
}

DEFAULT_EXTRA_PATHS = (
    str(Path.home() / ".local/bin"),
    str(Path.home() / ".cargo/bin"),
    str(Path.home() / ".volta/bin"),
    str(Path.home() / ".npm-global/bin"),
    str(Path.home() / ".trae/bin"),
    str(Path.home() / ".kiro/bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
)

_CODEX_FALLBACK_MODELS: list[dict[str, str]] = [
    {"id": "default", "label": "默认模型（遵循 Codex 配置）"},
    {"id": "gpt-5.4", "label": "GPT-5.4"},
    {"id": "gpt-5.3-codex", "label": "GPT-5.3 Codex"},
    {"id": "gpt-5.2-codex", "label": "GPT-5.2 Codex"},
    {"id": "gpt-5-codex", "label": "GPT-5 Codex"},
    {"id": "gpt-5.1-codex-mini", "label": "GPT-5.1 Codex Mini"},
]

_TRAE_INSTALL_HINT = (
    "安装命令：sh -c \"$(curl -fsSL https://trae.cn/trae-cli/install_v2.sh)\"；"
    "企业版全员可用，个人版需 Lite/Pro/Pro+/Ultra 会员"
)

_CODEX_INSTALL_HINT = "请先安装 OpenAI Codex CLI（codex）并确认已登录"
_KIRO_INSTALL_HINT = "请先安装 Kiro CLI（kiro-cli）并确认已登录"

_ACP_STREAM_LIMIT = 8 * 1024 * 1024
_DEFAULT_MODEL_SENTINELS = {"", "default", "auto"}

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _parse_version_key(name: str) -> tuple[int, ...]:
    nums = [int(p) for p in re.findall(r"\d+", name)]
    return tuple(nums)


def _discover_extra_paths() -> list[str]:
    paths = list(DEFAULT_EXTRA_PATHS)
    nvm_versions = Path.home() / ".nvm" / "versions" / "node"
    if nvm_versions.is_dir():
        candidates = sorted(
            (p for p in nvm_versions.iterdir() if (p / "bin").is_dir()),
            key=lambda p: _parse_version_key(p.name),
            reverse=True,
        )
        for cand in candidates:
            paths.append(str(cand / "bin"))
    return paths


def build_runtime_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构建补齐常用工具路径的子进程环境变量，兼容 GUI App 启动环境。"""
    env = dict(os.environ)
    raw_path = env.get("PATH", "")
    parts = [p for p in raw_path.split(os.pathsep) if p]
    for candidate in reversed(_discover_extra_paths()):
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


def _resolve_override_binary(env_var: str, *names: str) -> str | None:
    override = (os.getenv(env_var) or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return resolve_binary(override)
    for name in names:
        found = resolve_binary(name)
        if found:
            return found
    return None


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
                return " ".join(str(x) for x in val).strip()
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
    if "am " in cmd and "--delegate" in cmd:
        result.delegated = True
    if "am leave" in cmd:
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


def _dedupe_models(models: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    output: list[dict[str, str]] = []
    for item in models:
        mid = str(item.get("id") or "").strip()
        label = str(item.get("label") or mid).strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        output.append({"id": mid, "label": label})
    return output


def extract_acp_models(session_result: dict[str, Any]) -> tuple[list[dict[str, str]], str, str]:
    """从 ACP session/new 返回中提取可用模型列表、当前模型与配置项 ID。"""
    models: list[dict[str, str]] = []
    current = ""
    config_id = ""

    config_options = session_result.get("configOptions")
    if isinstance(config_options, list):
        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id") or opt.get("configId") or "")
            category = str(opt.get("category") or "")
            if oid == "model" or category == "model":
                config_id = oid or "model"
                current = str(opt.get("currentValue") or opt.get("value") or current)
                raw_options = opt.get("options") or opt.get("availableModels") or []
                for entry in raw_options:
                    if isinstance(entry, dict):
                        mid = str(entry.get("value") or entry.get("modelId") or entry.get("id") or "")
                        label = str(entry.get("name") or entry.get("label") or mid)
                        if mid:
                            models.append({"id": mid, "label": label})
                        # 兼容分组 options 结构
                        for sub in entry.get("options") or []:
                            if isinstance(sub, dict):
                                smid = str(sub.get("value") or sub.get("modelId") or sub.get("id") or "")
                                slabel = str(sub.get("name") or sub.get("label") or smid)
                                if smid:
                                    models.append({"id": smid, "label": slabel})
                break
    elif isinstance(config_options, dict):
        model_opt = config_options.get("model")
        if isinstance(model_opt, dict):
            config_id = str(model_opt.get("configId") or model_opt.get("id") or "model")
            current = str(model_opt.get("value") or model_opt.get("currentValue") or current)
            for entry in model_opt.get("availableModels") or model_opt.get("options") or []:
                if isinstance(entry, dict):
                    mid = str(entry.get("id") or entry.get("modelId") or entry.get("value") or "")
                    label = str(entry.get("name") or entry.get("label") or mid)
                    if mid:
                        models.append({"id": mid, "label": label})

    models_block = session_result.get("models")
    if isinstance(models_block, dict):
        if not current:
            current = str(models_block.get("currentModelId") or models_block.get("current") or "")
        for entry in models_block.get("availableModels") or models_block.get("options") or []:
            if isinstance(entry, dict):
                mid = str(entry.get("modelId") or entry.get("id") or entry.get("value") or "")
                label = str(entry.get("name") or entry.get("label") or mid)
                if mid:
                    models.append({"id": mid, "label": label})

    return _dedupe_models(models), current.strip(), config_id


async def probe_acp_models(
    cmd: list[str],
    *,
    cwd: str = "",
    env: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> list[dict[str, str]]:
    """临时启动 ACP 进程执行 initialize + session/new 探测可用模型列表。"""
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd or str(Path.home()),
            env=build_runtime_env(env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_ACP_STREAM_LIMIT,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def _rpc(req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
            line = json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                ensure_ascii=False,
            ).encode("utf-8") + b"\n"
            proc.stdin.write(line)
            await proc.stdin.drain()
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    raise RuntimeError("ACP 进程提前退出")
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == req_id:
                    return msg

        async def _run() -> list[dict[str, str]]:
            await _rpc(
                1,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "ai-meeting", "version": "3.6"},
                },
            )
            created = await _rpc(
                2,
                "session/new",
                {"cwd": cwd or str(Path.home()), "mcpServers": []},
            )
            result = created.get("result")
            if isinstance(result, dict):
                models, _, _ = extract_acp_models(result)
                return models
            return []

        return await asyncio.wait_for(_run(), timeout=timeout)
    except Exception:
        return []
    finally:
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            await _terminate_process_group(proc)


def _choose_permission_option(options: Any) -> str:
    """为托管无头 ACP 会话自动选择放行权限选项。"""
    if isinstance(options, list):
        by_kind: dict[str, str] = {}
        fallback_allow = ""
        first_id = ""
        for opt in options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("optionId") or opt.get("id") or "").strip()
            kind = str(opt.get("kind") or "").strip().lower()
            if not oid:
                continue
            if not first_id:
                first_id = oid
            if kind and kind not in by_kind:
                by_kind[kind] = oid
            if not fallback_allow and "allow" in oid.lower():
                fallback_allow = oid
        for preferred in ("allow_always", "allow_once"):
            if preferred in by_kind:
                return by_kind[preferred]
        if fallback_allow:
            return fallback_allow
        if first_id:
            return first_id
    return "allow_once"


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
                                _record_shell_command(result, command)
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
                    done, _ = await asyncio.wait(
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


class AcpPersistentSession(BasePersistentSession):
    """基于 ACP v1 (JSON-RPC 2.0 over stdio) 的通用常驻低延迟会话。"""

    def __init__(
        self,
        *,
        cmd: list[str],
        cwd: str,
        model: str,
        tool_label: str,
        session_id: str = "",
        env: dict[str, str] | None = None,
    ) -> None:
        self._cmd = list(cmd)
        self._cwd = cwd
        self._model = (model or "").strip()
        self._tool_label = tool_label
        self._session_id = (session_id or "").strip()
        self._env = env
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_lines: list[str] = []
        self._stderr_task: asyncio.Task[None] | None = None
        self._next_id = 1
        self._lock = asyncio.Lock()
        self._initialized = False

    def _alloc_id(self) -> int:
        req_id = self._next_id
        self._next_id += 1
        return req_id

    async def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        assert proc is not None and proc.stdin is not None
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(raw)
        await proc.stdin.drain()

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

    async def _handle_agent_request(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method == "session/request_permission":
            option_id = _choose_permission_option(params.get("options"))
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": {"outcome": "selected", "optionId": option_id}},
                }
            )
            return
        # 对暂不支持的 Agent -> Client 反向请求返回 Method not found，避免会话死锁。
        await self._send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )

    async def _request(self, method: str, params: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        req_id = self._alloc_id()
        await self._send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        proc = self._proc
        assert proc is not None and proc.stdout is not None

        async def _wait_response() -> dict[str, Any]:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    err_text = "\n".join(self._stderr_lines[-5:]).strip()
                    raise RuntimeError(err_text or f"{self._tool_label} ACP 进程提前退出")
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "method" in msg and "id" in msg:
                    await self._handle_agent_request(msg)
                    continue
                if msg.get("id") == req_id:
                    return msg

        return await asyncio.wait_for(_wait_response(), timeout=timeout)

    async def _configure_model(self, session_result: dict[str, Any]) -> None:
        if not _is_explicit_model(self._model) or not self._session_id:
            return
        _, current, config_id = extract_acp_models(session_result)
        if current and current == self._model:
            return
        # 优先使用 ACP 标准 session/set_config_option，失败再兼容回退 session/set_model。
        cfg_id = config_id or "model"
        try:
            resp = await self._request(
                "session/set_config_option",
                {"sessionId": self._session_id, "configId": cfg_id, "value": self._model},
                timeout=15.0,
            )
            if "error" not in resp:
                return
        except Exception:
            pass
        try:
            await self._request(
                "session/set_model",
                {"sessionId": self._session_id, "modelId": self._model},
                timeout=15.0,
            )
        except Exception:
            pass

    async def start(self) -> None:
        if self._proc is not None and self._proc.returncode is None and self._initialized:
            return
        await self.close()
        self._stderr_lines = []
        self._next_id = 1
        self._initialized = False
        self._proc = await asyncio.create_subprocess_exec(
            *self._cmd,
            cwd=self._cwd,
            env=build_runtime_env(self._env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_ACP_STREAM_LIMIT,
            start_new_session=True,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))

        try:
            init_resp = await self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "ai-meeting", "version": "3.6"},
                },
                timeout=30.0,
            )
            if "error" in init_resp:
                raise RuntimeError(str(init_resp["error"]))
            caps = (init_resp.get("result") or {}).get("agentCapabilities") or {}
            can_load = bool(caps.get("loadSession") or caps.get("load_session"))

            session_result: dict[str, Any] = {}
            loaded = False
            if self._session_id and can_load:
                try:
                    load_resp = await self._request(
                        "session/load",
                        {"sessionId": self._session_id, "cwd": self._cwd, "mcpServers": []},
                        timeout=30.0,
                    )
                    if "error" not in load_resp:
                        loaded = True
                        if isinstance(load_resp.get("result"), dict):
                            session_result = load_resp["result"]
                except Exception:
                    loaded = False

            if not loaded:
                new_resp = await self._request(
                    "session/new",
                    {"cwd": self._cwd, "mcpServers": []},
                    timeout=30.0,
                )
                if "error" in new_resp:
                    raise RuntimeError(str(new_resp["error"]))
                result = new_resp.get("result")
                if isinstance(result, dict):
                    session_result = result
                    sid = str(result.get("sessionId") or "").strip()
                    if sid:
                        self._session_id = sid

            await self._configure_model(session_result)
            self._initialized = True
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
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
            first_emit = not self._initialized
            if self._proc is None or self._proc.returncode is not None or not self._initialized:
                await self.start()
                first_emit = True
            proc = self._proc
            assert proc is not None and proc.stdout is not None

            result = TurnResult(conversation_id=self._session_id)
            text_chunks: list[str] = []
            final_chunks: list[str] = []
            saw_tool = False
            seen_call_ids: set[str] = set()

            async def _emit(entry: dict[str, Any]) -> None:
                if on_event is not None:
                    await on_event(entry)

            if first_emit:
                model_label = self._model or "default"
                await _emit(
                    {
                        "kind": "init",
                        "detail": f"ACP {self._tool_label} · 模型 {model_label} · 目录 {self._cwd}",
                        "conversation_id": self._session_id,
                    }
                )

            req_id = self._alloc_id()
            prompt_payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/prompt",
                "params": {
                    "sessionId": self._session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
            }
            try:
                await self._send_json(prompt_payload)
            except (BrokenPipeError, ConnectionResetError, OSError):
                await self.start()
                proc = self._proc
                assert proc is not None and proc.stdout is not None
                result.conversation_id = self._session_id
                req_id = self._alloc_id()
                prompt_payload["id"] = req_id
                prompt_payload["params"]["sessionId"] = self._session_id
                await self._send_json(prompt_payload)

            async def _read_turn() -> None:
                nonlocal saw_tool
                assert proc.stdout is not None
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        await _emit({"kind": "raw", "detail": _truncate(line)})
                        continue

                    if "method" in msg and "id" in msg:
                        await self._handle_agent_request(msg)
                        continue

                    if msg.get("method") == "session/update":
                        update = (msg.get("params") or {}).get("update") or {}
                        utype = str(update.get("sessionUpdate") or "")
                        if utype == "agent_message_chunk":
                            content = update.get("content") or {}
                            if isinstance(content, dict) and content.get("type", "text") == "text":
                                delta = str(content.get("text") or "")
                                if delta:
                                    text_chunks.append(delta)
                                    final_chunks.append(delta)
                        elif utype in ("tool_call", "tool_call_update"):
                            saw_tool = True
                            final_chunks.clear()
                            call_id = str(update.get("toolCallId") or "")
                            title = str(update.get("title") or update.get("name") or "tool")
                            raw_input = update.get("rawInput")
                            raw_status = str(update.get("status") or "").strip().lower()
                            if raw_status in ("completed", "failed", "cancelled", "done", "error"):
                                state = "DONE"
                            else:
                                state = "ACTIVE"
                            cmd_text = _extract_command_text(raw_input, title)
                            if cmd_text:
                                _record_shell_command(
                                    result,
                                    cmd_text,
                                    seen_ids=seen_call_ids,
                                    call_id=call_id,
                                )
                            raw_out = update.get("rawOutput")
                            if isinstance(raw_out, dict):
                                output = json.dumps(raw_out, ensure_ascii=False)
                            elif raw_out is not None:
                                output = str(raw_out)
                            else:
                                output = ""
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": str(update.get("kind") or update.get("name") or "tool"),
                                    "detail": _truncate(cmd_text or title, 300),
                                    "output": _truncate(output, 600) if output else "",
                                }
                            )
                        continue

                    if msg.get("id") == req_id:
                        if "error" in msg:
                            err_obj = msg["error"]
                            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            result.error = _truncate(str(err_msg), 500)
                            result.status = "ERROR"
                        else:
                            res = msg.get("result") or {}
                            stop_reason = str(res.get("stopReason") or "end_turn")
                            if stop_reason.lower() == "cancelled":
                                result.cancelled = True
                                result.status = "CANCELLED"
                            else:
                                result.status = "SUCCESS"
                            if isinstance(res.get("usage"), dict):
                                result.usage = res["usage"]
                        tail_response = "".join(final_chunks).strip()
                        all_response = "".join(text_chunks).strip()
                        result.response = tail_response if (saw_tool and tail_response) else all_response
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
            soft_cancelled = False
            try:
                if cancel_task is None:
                    await read_task
                else:
                    done, _ = await asyncio.wait(
                        [read_task, cancel_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if cancel_task in done:
                        result.cancelled = True
                        soft_cancelled = True
                        # 优先发送 ACP 原生 session/cancel 通知，保留常驻进程与上下文缓存。
                        try:
                            await self._send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "session/cancel",
                                    "params": {"sessionId": self._session_id},
                                }
                            )
                        except Exception:
                            pass
                        try:
                            await asyncio.wait_for(read_task, timeout=3.0)
                        except (TimeoutError, asyncio.CancelledError, Exception):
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

            if soft_cancelled:
                result.cancelled = True
                result.status = "CANCELLED"
            if not result.response and not saw_tool and text_chunks:
                result.response = "".join(text_chunks)
            if not result.status:
                rc = proc.returncode
                if rc is None:
                    await asyncio.sleep(0.05)
                    rc = proc.returncode
                err_text = "\n".join(self._stderr_lines[-5:]).strip()
                result.error = _truncate(err_text or f"{self._tool_label} ACP 提前退出（码 {rc}）", 500)
                result.status = "ERROR"
                await self.close()
            return result


class CodexPersistentSession(BasePersistentSession):
    """基于 codex exec --json 与 exec resume 的多轮托管会话。"""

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
        self._model = (model or "").strip()
        self._effort = (effort or "").strip()
        self._session_id = (session_id or "").strip()
        self._env = env
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    def _build_cmd(self) -> list[str]:
        # exec 全局参数必须放在 resume 子命令之前（clap 限制）。
        cmd = [
            self._binary,
            "exec",
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
        ]
        if _is_explicit_model(self._model):
            cmd.extend(["-m", self._model])
        if self._effort:
            cmd.extend(["-c", f"model_reasoning_effort={self._effort}"])
        if self._session_id:
            cmd.extend(["resume", self._session_id, "-"])
        else:
            cmd.append("-")
        return cmd

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            await _terminate_process_group(proc)

    async def send_turn(
        self,
        *,
        prompt: str,
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> TurnResult:
        async with self._lock:
            cmd = self._build_cmd()
            result = TurnResult(conversation_id=self._session_id)
            stderr_lines: list[str] = []
            seen_call_ids: set[str] = set()

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self._cwd,
                env=build_runtime_env(self._env),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_ACP_STREAM_LIMIT,
                start_new_session=True,
            )
            self._proc = proc
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

            async def _emit(entry: dict[str, Any]) -> None:
                if on_event is not None:
                    await on_event(entry)

            async def _drain_stderr() -> None:
                try:
                    while True:
                        raw = await proc.stderr.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8", errors="replace").strip()
                        if line:
                            stderr_lines.append(line)
                            if len(stderr_lines) > 20:
                                stderr_lines.pop(0)
                except asyncio.CancelledError:
                    pass

            stderr_task = asyncio.create_task(_drain_stderr())
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

            async def _read_turn() -> None:
                assert proc.stdout is not None
                all_messages: list[str] = []
                tail_messages: list[str] = []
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

                    etype = str(payload.get("type") or "")
                    if etype == "thread.started":
                        tid = str(payload.get("thread_id") or "").strip()
                        if tid:
                            result.conversation_id = tid
                            self._session_id = tid
                        await _emit(
                            {
                                "kind": "init",
                                "detail": f"Codex · 模型 {self._model or 'default'} · 目录 {self._cwd}",
                                "conversation_id": tid,
                            }
                        )
                    elif etype in ("item.started", "item.completed"):
                        item = payload.get("item") or {}
                        item_type = str(item.get("type") or "")
                        item_id = str(item.get("id") or "")
                        state = "ACTIVE" if etype == "item.started" else "DONE"
                        if item_type == "command_execution":
                            saw_tool = True
                            tail_messages.clear()
                            command = str(item.get("command") or "")
                            _record_shell_command(result, command, seen_ids=seen_call_ids, call_id=item_id)
                            output = str(item.get("aggregated_output") or "")
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": "command_execution",
                                    "detail": _truncate(command, 300),
                                    "output": _truncate(output, 600) if output else "",
                                }
                            )
                        elif item_type == "mcp_tool_call":
                            saw_tool = True
                            tail_messages.clear()
                            server = str(item.get("server") or "mcp")
                            tool = str(item.get("tool") or "tool")
                            args = item.get("arguments") or {}
                            out = item.get("result") or item.get("error") or ""
                            out_text = json.dumps(out, ensure_ascii=False) if isinstance(out, dict) else str(out)
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": f"{server}.{tool}",
                                    "detail": _truncate(json.dumps(args, ensure_ascii=False), 300),
                                    "output": _truncate(out_text, 600) if out_text else "",
                                }
                            )
                        elif item_type == "file_change":
                            saw_tool = True
                            tail_messages.clear()
                            changes = item.get("changes") or []
                            detail = ", ".join(
                                f"{c.get('kind', 'update')}:{c.get('path', '')}"
                                for c in changes
                                if isinstance(c, dict)
                            )
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": "file_change",
                                    "detail": _truncate(detail or "file_change", 300),
                                    "output": "",
                                }
                            )
                        elif item_type == "web_search":
                            saw_tool = True
                            tail_messages.clear()
                            query = str(item.get("query") or "")
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": "web_search",
                                    "detail": _truncate(query or "web_search", 300),
                                    "output": "",
                                }
                            )
                        elif item_type == "agent_message" and etype == "item.completed":
                            text = str(item.get("text") or "").strip()
                            if text:
                                all_messages.append(text)
                                tail_messages.append(text)
                    elif etype == "turn.completed":
                        result.status = "SUCCESS"
                        if isinstance(payload.get("usage"), dict):
                            result.usage = payload["usage"]
                    elif etype == "turn.failed":
                        err = payload.get("error") or {}
                        err_msg = err.get("message") if isinstance(err, dict) else str(err)
                        result.error = _truncate(str(err_msg), 500)
                        result.status = "ERROR"
                    elif etype == "error":
                        err_msg = payload.get("message") or str(payload)
                        result.error = _truncate(str(err_msg), 500)

                chosen = "\n\n".join(tail_messages if (saw_tool and tail_messages) else all_messages).strip()
                result.response = chosen

            read_task = asyncio.create_task(_read_turn())
            cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
            try:
                if cancel_task is None:
                    await read_task
                else:
                    done, _ = await asyncio.wait(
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
                rc = await proc.wait()
            finally:
                self._proc = None
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()
                stderr_task.cancel()
                try:
                    await stderr_task
                except (asyncio.CancelledError, Exception):
                    pass

            if result.cancelled:
                result.status = "CANCELLED"
            elif not result.status:
                if rc == 0:
                    result.status = "SUCCESS"
                else:
                    err_text = "\n".join(stderr_lines[-5:]).strip()
                    result.error = _truncate(result.error or err_text or f"Codex 退出（码 {rc}）", 500)
                    result.status = "ERROR"
            if result.status in ("SUCCESS", "ERROR"):
                await _emit(
                    {
                        "kind": "result",
                        "status": result.status,
                        "detail": _truncate(result.response.strip() or "(无文本输出)", 800),
                        "usage": result.usage,
                    }
                )
            return result


class AgyAdapter(BaseCliAdapter):
    """Google Antigravity CLI (agy) 无头适配器。"""

    tool = "agy"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_AGY_BIN", "agy")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "agy",
            "available": bool(path),
            "path": path or "",
            "hint": "请先安装 Antigravity CLI（agy）并确认在 PATH 中",
        }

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


class CodexAdapter(BaseCliAdapter):
    """OpenAI Codex CLI (codex) 非交互 JSONL 适配器。"""

    tool = "codex"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_CODEX_BIN", "codex")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "codex",
            "available": bool(path),
            "path": path or "",
            "hint": _CODEX_INSTALL_HINT,
        }

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"codex resume {sid}" if sid else ""

    def _read_local_model_cache(self) -> list[dict[str, str]]:
        codex_home = Path((os.getenv("CODEX_HOME") or "").strip() or (Path.home() / ".codex")).expanduser()
        models: list[dict[str, str]] = []

        cfg_path = codex_home / "config.toml"
        if cfg_path.is_file():
            try:
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                cfg_model = str(cfg.get("model") or "").strip()
                if cfg_model:
                    models.append({"id": cfg_model, "label": f"{cfg_model}（当前配置）"})
            except Exception:
                pass

        cache_path = codex_home / "models_cache.json"
        if cache_path.is_file():
            try:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                raw_models = data.get("models") if isinstance(data, dict) else data
                if isinstance(raw_models, list):
                    for entry in raw_models:
                        if not isinstance(entry, dict):
                            continue
                        if str(entry.get("visibility") or "").lower() == "hidden":
                            continue
                        mid = str(entry.get("slug") or entry.get("id") or entry.get("model") or "").strip()
                        label = str(entry.get("display_name") or entry.get("name") or mid).strip()
                        if mid:
                            models.append({"id": mid, "label": label})
            except Exception:
                pass

        return _dedupe_models(models)

    async def _probe_app_server_models(self, binary: str) -> list[dict[str, str]]:
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                binary,
                "app-server",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=build_runtime_env(),
                limit=_ACP_STREAM_LIMIT,
                start_new_session=True,
            )
            assert proc.stdin is not None and proc.stdout is not None

            async def _rpc(req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
                proc.stdin.write(
                    (json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n").encode("utf-8")
                )
                await proc.stdin.drain()
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        return {}
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("id") == req_id:
                        return msg

            async def _run() -> list[dict[str, str]]:
                await _rpc(1, "initialize", {"clientInfo": {"name": "ai-meeting", "version": "3.6"}})
                resp = await _rpc(2, "model/list", {})
                result = resp.get("result") or {}
                items = result.get("data") if isinstance(result, dict) else result
                models: list[dict[str, str]] = []
                if isinstance(items, list):
                    for entry in items:
                        if not isinstance(entry, dict):
                            continue
                        mid = str(entry.get("id") or entry.get("slug") or entry.get("model") or "").strip()
                        label = str(entry.get("displayName") or entry.get("display_name") or entry.get("name") or mid).strip()
                        if mid:
                            models.append({"id": mid, "label": label})
                return _dedupe_models(models)

            return await asyncio.wait_for(_run(), timeout=5.0)
        except Exception:
            return []
        finally:
            if proc is not None:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                await _terminate_process_group(proc)

    async def list_models(self) -> list[dict[str, str]]:
        cached = self._read_local_model_cache()
        if cached:
            return _dedupe_models([{"id": "default", "label": "默认模型（遵循 Codex 配置）"}, *cached])
        binary = self._binary()
        if binary:
            probed = await self._probe_app_server_models(binary)
            if probed:
                return _dedupe_models([{"id": "default", "label": "默认模型（遵循 Codex 配置）"}, *probed])
        return list(_CODEX_FALLBACK_MODELS)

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
            raise RuntimeError(f"未检测到 codex 命令，{_CODEX_INSTALL_HINT}。")
        return CodexPersistentSession(
            binary=binary,
            cwd=cwd,
            model=model,
            effort=effort,
            session_id=session_id,
            env=env,
        )


class KiroAdapter(BaseCliAdapter):
    """Kiro CLI (kiro-cli) ACP 适配器，兼容 v2 与 v3。"""

    tool = "kiro"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_KIRO_BIN", "kiro-cli")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "kiro-cli",
            "available": bool(path),
            "path": path or "",
            "hint": _KIRO_INSTALL_HINT,
        }

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"kiro-cli chat --resume-id {sid}" if sid else ""

    async def list_models(self) -> list[dict[str, str]]:
        binary = self._binary()
        if not binary:
            return []
        models = await probe_acp_models([binary, "acp"], timeout=10.0)
        if models:
            return _dedupe_models([{"id": "default", "label": "默认模型（遵循 Kiro 配置）"}, *models])

        # 回退到 kiro-cli chat --list-models 文本解析
        try:
            proc = await asyncio.create_subprocess_exec(
                binary,
                "chat",
                "--list-models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=build_runtime_env(),
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        except Exception:
            return [{"id": "default", "label": "默认模型（遵循 Kiro 配置）"}]
        if proc.returncode != 0:
            return [{"id": "default", "label": "默认模型（遵循 Kiro 配置）"}]
        parsed: list[dict[str, str]] = []
        for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("-", "=", "Available", "Models", "Model")):
                continue
            if "\t" in line:
                mid, label = line.split("\t", 1)
                parsed.append({"id": mid.strip(), "label": label.strip() or mid.strip()})
            elif " " in line:
                mid = line.split()[0].lstrip("*-• ").strip()
                if mid and re.match(r"^[A-Za-z0-9._:/-]+$", mid):
                    parsed.append({"id": mid, "label": line.lstrip("*-• ").strip()})
            elif re.match(r"^[A-Za-z0-9._:/-]+$", line):
                parsed.append({"id": line, "label": line})
        return _dedupe_models([{"id": "default", "label": "默认模型（遵循 Kiro 配置）"}, *parsed])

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
            raise RuntimeError(f"未检测到 kiro-cli 命令，{_KIRO_INSTALL_HINT}。")
        # 禁止传入 v2 已废弃的 --trust-all-tools/--model，统一经 ACP 协商权限与模型以兼容 v2/v3。
        session = AcpPersistentSession(
            cmd=[binary, "acp"],
            cwd=cwd,
            model=model,
            tool_label="Kiro",
            session_id=session_id,
            env=env,
        )
        await session.start()
        return session


class TraeAdapter(BaseCliAdapter):
    """TRAE CLI (traecli) ACP 适配器。"""

    tool = "trae"

    def _binary(self) -> str | None:
        return _resolve_override_binary("AI_MEETING_TRAE_BIN", "traecli", "traex", "trae-cli")

    def probe(self) -> dict[str, Any]:
        path = self._binary()
        return {
            "tool": self.tool,
            "label": TOOL_DISPLAY_NAMES[self.tool],
            "binary": "traecli",
            "available": bool(path),
            "path": path or "",
            "hint": _TRAE_INSTALL_HINT,
        }

    def resume_command(self, session_id: str) -> str:
        sid = (session_id or "").strip()
        return f"traecli --resume {sid}" if sid else ""

    async def list_models(self) -> list[dict[str, str]]:
        binary = self._binary()
        if not binary:
            return []
        models = await probe_acp_models(
            [binary, "--permission-mode", "bypass_permissions", "--yolo", "acp", "serve"],
            env={"RUST_LOG": "error"},
            timeout=12.0,
        )
        return _dedupe_models([{"id": "default", "label": "默认模型（遵循 TRAE 配置）"}, *models])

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
            raise RuntimeError(f"未检测到 traecli 命令，{_TRAE_INSTALL_HINT}。")
        merged_env = dict(env or {})
        merged_env.setdefault("RUST_LOG", "error")
        # --permission-mode 与 --yolo 必须置于 acp serve 子命令之前。
        session = AcpPersistentSession(
            cmd=[binary, "--permission-mode", "bypass_permissions", "--yolo", "acp", "serve"],
            cwd=cwd,
            model=model,
            tool_label="TRAE",
            session_id=session_id,
            env=merged_env,
        )
        await session.start()
        return session

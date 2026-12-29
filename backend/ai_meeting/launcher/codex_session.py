"""Codex app-server 常驻会话与流式轮次处理。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ai_meeting import __version__
from ai_meeting.launcher.command_guard import CommandGuard
from ai_meeting.launcher.runtime import build_runtime_env
from ai_meeting.launcher.session import (
    BasePersistentSession,
    EventCallback,
    TurnResult,
    _ACP_STREAM_LIMIT,
    _is_explicit_model,
    _record_shell_command,
    _soft_cancel_timeout,
    _terminate_process_group,
    _truncate,
)


class CodexAppServerSession(BasePersistentSession):
    """基于 codex app-server (JSON-RPC over stdio) 的常驻低延迟会话，支持 turn/interrupt 软中断。"""

    def __init__(
        self,
        *,
        binary: str,
        cwd: str,
        model: str,
        effort: str = "",
        session_id: str = "",
        env: dict[str, str] | None = None,
        proxy_config: dict[str, Any] | None = None,
    ) -> None:
        self._binary = binary
        self._cwd = cwd
        self._model = (model or "").strip()
        self._effort = (effort or "").strip()
        self._session_id = (session_id or "").strip()
        self._env = env
        self._proxy_config = proxy_config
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

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        if method in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        ):
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"decision": "acceptForSession"},
                }
            )
            return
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
                    raise RuntimeError(err_text or "Codex app-server 进程提前退出")
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "method" in msg and "id" in msg:
                    await self._handle_server_request(msg)
                    continue
                if msg.get("id") == req_id:
                    return msg

        return await asyncio.wait_for(_wait_response(), timeout=timeout)

    async def start(self) -> None:
        if self._proc is not None and self._proc.returncode is None and self._initialized:
            return
        await self.close()
        self._stderr_lines = []
        self._next_id = 1
        self._initialized = False
        self._proc = await asyncio.create_subprocess_exec(
            self._binary,
            "app-server",
            cwd=self._cwd,
            env=build_runtime_env(self._env, proxy_config=self._proxy_config, tool="codex"),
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
                {"clientInfo": {"name": "ai-meeting", "version": __version__}},
                timeout=30.0,
            )
            if "error" in init_resp:
                raise RuntimeError(str(init_resp["error"]))
            await self._send_json({"jsonrpc": "2.0", "method": "initialized", "params": {}})

            common_params: dict[str, Any] = {
                "cwd": self._cwd,
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
            }
            if _is_explicit_model(self._model):
                common_params["model"] = self._model

            loaded = False
            if self._session_id:
                try:
                    res = await self._request(
                        "thread/resume",
                        {**common_params, "threadId": self._session_id},
                        timeout=30.0,
                    )
                    if "error" not in res:
                        thread = (res.get("result") or {}).get("thread") or {}
                        tid = str(thread.get("id") or self._session_id).strip()
                        if tid:
                            self._session_id = tid
                            loaded = True
                except Exception:
                    loaded = False

            if not loaded:
                res = await self._request("thread/start", common_params, timeout=30.0)
                if "error" in res:
                    raise RuntimeError(str(res["error"]))
                thread = (res.get("result") or {}).get("thread") or {}
                tid = str(thread.get("id") or "").strip()
                if not tid:
                    raise RuntimeError("Codex app-server 未返回 thread.id")
                self._session_id = tid

            self._initialized = True
        except (Exception, asyncio.CancelledError):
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
        async with self._lock, CommandGuard(self._cwd) as commands:
            first_emit = not self._initialized
            if self._proc is None or self._proc.returncode is not None or not self._initialized:
                await self.start()
                first_emit = True
            proc = self._proc
            assert proc is not None and proc.stdout is not None

            await commands.begin(proc.pid)
            if cancel_event is not None and cancel_event.is_set():
                return TurnResult(cancelled=True, status="CANCELLED")
            result = TurnResult(conversation_id=self._session_id)
            all_messages: list[str] = []
            tail_messages: list[str] = []
            delta_chunks: list[str] = []
            tail_deltas: list[str] = []
            saw_tool = False
            seen_call_ids: set[str] = set()
            pending_commands: dict[str, str] = {}
            active_turn_id = ""
            turn_id_ready = asyncio.Event()

            async def _emit(entry: dict[str, Any]) -> None:
                if on_event is not None:
                    await on_event(entry)

            if first_emit:
                await _emit(
                    {
                        "kind": "init",
                        "detail": f"Codex app-server · 模型 {self._model or 'default'} · 目录 {self._cwd}",
                        "conversation_id": self._session_id,
                    }
                )

            def _make_turn_payload(req_id: int) -> dict[str, Any]:
                params: dict[str, Any] = {
                    "threadId": self._session_id,
                    "input": [{"type": "text", "text": prompt}],
                }
                if _is_explicit_model(self._model):
                    params["model"] = self._model
                if _is_explicit_model(self._effort):
                    params["effort"] = self._effort
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "turn/start",
                    "params": params,
                }

            turn_req_id = self._alloc_id()
            try:
                await self._send_json(_make_turn_payload(turn_req_id))
            except (BrokenPipeError, ConnectionResetError, OSError):
                await self.start()
                proc = self._proc
                assert proc is not None and proc.stdout is not None
                await commands.begin(proc.pid)
                result.conversation_id = self._session_id
                turn_req_id = self._alloc_id()
                await self._send_json(_make_turn_payload(turn_req_id))

            def _capture_turn_id(turn_obj: Any) -> None:
                nonlocal active_turn_id
                if isinstance(turn_obj, dict):
                    tid = str(turn_obj.get("id") or "").strip()
                    if tid and not active_turn_id:
                        active_turn_id = tid
                        turn_id_ready.set()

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
                        await self._handle_server_request(msg)
                        continue

                    method = str(msg.get("method") or "")
                    if not method and msg.get("id") == turn_req_id:
                        if "error" in msg:
                            err_obj = msg["error"]
                            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            result.error = _truncate(str(err_msg), 500)
                            result.status = "ERROR"
                            await _emit(
                                {
                                    "kind": "result",
                                    "status": result.status,
                                    "detail": _truncate(result.error or "(启动轮次失败)", 800),
                                    "usage": result.usage,
                                }
                            )
                            return
                        _capture_turn_id((msg.get("result") or {}).get("turn"))
                        continue

                    if not method:
                        # 忽略 turn/interrupt 等控制请求的 ACK 响应，等待 turn/completed。
                        continue

                    params = msg.get("params") or {}
                    if method in ("turn/started", "item/started", "item/completed") or method.endswith("/delta"):
                        await _emit({"kind": "progress"})
                    if method == "turn/started":
                        _capture_turn_id(params.get("turn"))
                    elif method == "item/agentMessage/delta":
                        delta = str(params.get("delta") or "")
                        if delta:
                            delta_chunks.append(delta)
                            tail_deltas.append(delta)
                    elif method in ("item/started", "item/completed"):
                        item = params.get("item") or {}
                        item_type = str(item.get("type") or "")
                        item_id = str(item.get("id") or "")
                        state = "ACTIVE" if method == "item/started" else "DONE"
                        if item_type == "commandExecution":
                            saw_tool = True
                            tail_messages.clear()
                            tail_deltas.clear()
                            command = str(item.get("command") or "")
                            if state == "ACTIVE" and item_id:
                                pending_commands[item_id] = command
                            elif state == "DONE":
                                command = command or pending_commands.get(item_id, "")
                                pending_commands.pop(item_id, None)
                                if item.get("exitCode") in (None, 0) and item.get("status", "completed") == "completed":
                                    _record_shell_command(result, command, seen_ids=seen_call_ids, call_id=item_id)
                            output = str(item.get("aggregatedOutput") or "")
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": "commandExecution",
                                    "detail": _truncate(command, 300),
                                    "output": _truncate(output, 600) if output else "",
                                }
                            )
                        elif item_type == "mcpToolCall":
                            saw_tool = True
                            tail_messages.clear()
                            tail_deltas.clear()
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
                        elif item_type == "fileChange":
                            saw_tool = True
                            tail_messages.clear()
                            tail_deltas.clear()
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
                                    "tool": "fileChange",
                                    "detail": _truncate(detail or "fileChange", 300),
                                    "output": "",
                                }
                            )
                        elif item_type == "webSearch":
                            saw_tool = True
                            tail_messages.clear()
                            tail_deltas.clear()
                            query = str(item.get("query") or "")
                            await _emit(
                                {
                                    "kind": "tool",
                                    "state": state,
                                    "tool": "webSearch",
                                    "detail": _truncate(query or "webSearch", 300),
                                    "output": "",
                                }
                            )
                        elif item_type == "agentMessage" and method == "item/completed":
                            text = str(item.get("text") or "").strip()
                            if text:
                                all_messages.append(text)
                                tail_messages.append(text)
                    elif method == "thread/tokenUsage/updated":
                        usage = params.get("tokenUsage") or params.get("usage")
                        if isinstance(usage, dict):
                            result.usage = usage
                            await _emit({"kind": "progress", "usage": usage})
                    elif method == "error":
                        err_obj = params.get("error") or params
                        err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                        result.error = _truncate(str(err_msg), 500)
                    elif method == "turn/completed":
                        turn = params.get("turn") or {}
                        tstatus = str(turn.get("status") or "").strip().lower()
                        if tstatus == "interrupted":
                            result.cancelled = True
                            result.status = "CANCELLED"
                        elif tstatus == "failed":
                            err_obj = turn.get("error") or {}
                            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            if err_msg:
                                result.error = _truncate(str(err_msg), 500)
                            result.status = "ERROR"
                        else:
                            result.status = "SUCCESS"
                        if tail_messages and saw_tool:
                            result.response = "\n\n".join(tail_messages).strip()
                        elif all_messages:
                            result.response = "\n\n".join(all_messages).strip()
                        elif tail_deltas and saw_tool:
                            result.response = "".join(tail_deltas).strip()
                        else:
                            result.response = "".join(delta_chunks).strip()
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
                        await commands.capture()
                        if not active_turn_id:
                            try:
                                await asyncio.wait_for(turn_id_ready.wait(), timeout=0.5)
                            except TimeoutError:
                                pass
                        interrupted_sent = False
                        if active_turn_id:
                            try:
                                await self._send_json(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": self._alloc_id(),
                                        "method": "turn/interrupt",
                                        "params": {
                                            "threadId": self._session_id,
                                            "turnId": active_turn_id,
                                        },
                                    }
                                )
                                interrupted_sent = True
                            except Exception:
                                interrupted_sent = False
                        if interrupted_sent:
                            try:
                                await asyncio.wait_for(read_task, timeout=_soft_cancel_timeout())
                            except asyncio.CancelledError:
                                await self.close()
                                raise
                            except Exception:
                                await self.close()
                        else:
                            read_task.cancel()
                            await self.close()
                    else:
                        await read_task
            finally:
                tasks = [read_task] if cancel_task is None else [read_task, cancel_task]
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

            if soft_cancelled:
                result.cancelled = True
                result.status = "CANCELLED"
            if not result.response and not saw_tool:
                if all_messages:
                    result.response = "\n\n".join(all_messages).strip()
                elif delta_chunks:
                    result.response = "".join(delta_chunks).strip()
            if not result.status:
                rc = proc.returncode
                if rc is None:
                    await asyncio.sleep(0.05)
                    rc = proc.returncode
                err_text = "\n".join(self._stderr_lines[-5:]).strip()
                result.error = _truncate(err_text or f"Codex app-server 提前退出（码 {rc}）", 500)
                result.status = "ERROR"
                await self.close()
            if result.status == "ERROR":
                result.response = ""
            return result

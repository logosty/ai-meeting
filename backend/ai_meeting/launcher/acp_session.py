"""ACP 常驻会话与流式轮次处理。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ai_meeting import __version__
from ai_meeting.launcher.acp_models import (
    _choose_permission_option,
    _extract_effort_option,
    extract_acp_models,
)
from ai_meeting.launcher.command_guard import CommandGuard
from ai_meeting.launcher.runtime import build_runtime_env
from ai_meeting.launcher.session import (
    BasePersistentSession,
    EventCallback,
    TurnResult,
    _ACP_STREAM_LIMIT,
    _extract_command_text,
    _is_explicit_model,
    _record_shell_command,
    _soft_cancel_timeout,
    _terminate_process_group,
    _truncate,
)


class AcpPersistentSession(BasePersistentSession):
    """基于 ACP v1 (JSON-RPC 2.0 over stdio) 的通用常驻低延迟会话。"""

    def __init__(
        self,
        *,
        cmd: list[str],
        cwd: str,
        model: str,
        tool_label: str,
        effort: str = "",
        session_id: str = "",
        env: dict[str, str] | None = None,
        proxy_config: dict[str, Any] | None = None,
        tool: str = "",
    ) -> None:
        self._cmd = list(cmd)
        self._cwd = cwd
        self._model = (model or "").strip()
        self._effort = (effort or "").strip()
        self._tool_label = tool_label
        self._session_id = (session_id or "").strip()
        self._env = env
        self._proxy_config = proxy_config
        self._tool = tool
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
        if not self._session_id:
            return
        latest_config_options = session_result.get("configOptions")
        if _is_explicit_model(self._model):
            _, current, config_id = extract_acp_models(session_result)
            if not (current and current == self._model):
                # 优先使用 ACP 标准 session/set_config_option，失败再兼容回退 session/set_model。
                cfg_id = config_id or "model"
                switched = False
                try:
                    resp = await self._request(
                        "session/set_config_option",
                        {"sessionId": self._session_id, "configId": cfg_id, "value": self._model},
                        timeout=15.0,
                    )
                    if "error" not in resp:
                        switched = True
                        res_obj = resp.get("result")
                        if isinstance(res_obj, dict) and isinstance(res_obj.get("configOptions"), list):
                            latest_config_options = res_obj["configOptions"]
                except Exception:
                    pass
                if not switched:
                    try:
                        await self._request(
                            "session/set_model",
                            {"sessionId": self._session_id, "modelId": self._model},
                            timeout=15.0,
                        )
                    except Exception:
                        pass

        # 模型切换后，按最新返回的 configOptions 下发思考强度（如 Kiro effortLevel / TRAE reasoning_effort）。
        if _is_explicit_model(self._effort):
            effort_cfg_id, effort_current, effort_options = _extract_effort_option(latest_config_options)
            if effort_cfg_id and effort_current != self._effort:
                if not effort_options or self._effort in effort_options:
                    try:
                        await self._request(
                            "session/set_config_option",
                            {
                                "sessionId": self._session_id,
                                "configId": effort_cfg_id,
                                "value": self._effort,
                            },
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
            env=build_runtime_env(self._env, proxy_config=self._proxy_config, tool=self._tool),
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
                    "clientInfo": {"name": "ai-meeting", "version": __version__},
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
            text_chunks: list[str] = []
            final_chunks: list[str] = []
            saw_tool = False
            seen_call_ids: set[str] = set()
            pending_commands: dict[str, str] = {}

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
                await commands.begin(proc.pid)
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
                        if utype in ("agent_message_chunk", "agent_thought_chunk", "plan", "usage_update"):
                            await _emit({"kind": "progress", "usage": update.get("usage")})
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
                            raw_cmd = _extract_command_text(raw_input)
                            cmd_text = raw_cmd or (title or "").strip()
                            if call_id and state == "ACTIVE":
                                if raw_cmd:
                                    pending_commands[call_id] = raw_cmd
                                elif call_id not in pending_commands and cmd_text:
                                    pending_commands[call_id] = cmd_text
                            if state == "DONE":
                                cached = pending_commands.pop(call_id, "")
                                cmd_text = raw_cmd or cached or cmd_text
                            if raw_status in ("completed", "done") and cmd_text:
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
                            elif isinstance(res.get("_meta"), dict) and isinstance(res["_meta"].get("usage"), dict):
                                result.usage = res["_meta"]["usage"]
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
                        await commands.capture()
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
                            await asyncio.wait_for(read_task, timeout=_soft_cancel_timeout())
                        except asyncio.CancelledError:
                            await self.close()
                            raise
                        except Exception:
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
            if result.status == "ERROR":
                result.response = ""
            return result

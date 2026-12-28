"""通过独立的 app-server 进程执行只读查询。"""

import asyncio
import json
from typing import Any

from ai_meeting import __version__
from ai_meeting.launcher.runtime import build_runtime_env
from ai_meeting.launcher.session import _ACP_STREAM_LIMIT, _terminate_process_group


async def read_app_server(binary: str, tool: str, proxy_config: dict | None, method: str, timeout: float) -> Any:
    """初始化 CLI 后读取一次 RPC 结果，退出时回收进程组。"""
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            "app-server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=build_runtime_env(proxy_config=proxy_config, tool=tool),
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

        async with asyncio.timeout(timeout):
            init = await _rpc(1, "initialize", {"clientInfo": {"name": "ai-meeting", "version": __version__}})
            if "result" not in init:
                return None
            return (await _rpc(2, method, {})).get("result")
    finally:
        if proc is not None:
            if proc.stdin is not None:
                proc.stdin.close()
            await _terminate_process_group(proc)

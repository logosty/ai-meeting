"""轻量 Stdio -> Streamable HTTP MCP 转接器。

用于仅支持 stdio 的 MCP 客户端，将所有工具发现与调用透明转发至本机单进程服务（不另起数据库或调度器）。
"""

from __future__ import annotations

import os
from typing import Any

import anyio
import mcp.types as types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def run_stdio_bridge(target_url: str) -> None:
    """运行 stdio MCP server 并透明转发到 target_url。"""
    async with (
        streamable_http_client(target_url) as (remote_read, remote_write),
        ClientSession(remote_read, remote_write) as remote_session,
    ):
        await remote_session.initialize()

        async def handle_list_tools(_ctx: Any, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
            return await remote_session.list_tools()

        async def handle_call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            return await remote_session.call_tool(params.name, params.arguments or {})

        server = Server(
            "ai-meeting-stdio-bridge",
            version="0.1.0",
            on_list_tools=handle_list_tools,
            on_call_tool=handle_call_tool,
        )

        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )


def main() -> None:
    target_url = os.environ.get("AI_MEETING_MCP_URL", "http://127.0.0.1:8765/mcp")
    anyio.run(run_stdio_bridge, target_url)


if __name__ == "__main__":
    main()

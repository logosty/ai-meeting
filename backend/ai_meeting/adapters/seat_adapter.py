"""混合席位适配器抽象层：支持当前 MCP 长轮询席位，并预留 CLI / API 自动托管席位扩展点。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class SeatDispatchContext:
    """向席位派发待办任务时的统一上下文。"""

    channel_id: str
    seat: str
    display_name: str
    thread_id: str
    task_id: str
    phase: str
    prompt: str
    meta: dict[str, Any]


class SeatAdapter(ABC):
    """席位接入适配器基类（mcp / cli / api）。"""

    adapter_type: str

    @abstractmethod
    def supports_push(self) -> bool:
        """是否支持服务端主动拉起执行（MCP 为 False，需客户端长轮询；CLI/API 为 True）。"""

    @abstractmethod
    async def dispatch(self, ctx: SeatDispatchContext) -> bool:
        """派发或唤醒目标席位。返回 True 表示已投递或已拉起。"""


class McpSeatAdapter(SeatAdapter):
    """基于 MCP 长轮询的 IDE 会话席位适配器（通知唤醒由 RoomNotifier 完成）。"""

    adapter_type = "mcp"

    def supports_push(self) -> bool:
        return False

    async def dispatch(self, ctx: SeatDispatchContext) -> bool:
        # MCP 协议不支持服务端主动唤醒空闲聊天窗口，实际领取发生在客户端调用 chat_wait 时
        return True


class SeatAdapterRegistry:
    """席位适配器注册表，后续新增 headless CLI 或 LLM API 适配器时在此注册。"""

    def __init__(self) -> None:
        self._adapters: dict[str, SeatAdapter] = {}
        self.register(McpSeatAdapter())

    def register(self, adapter: SeatAdapter) -> None:
        self._adapters[adapter.adapter_type] = adapter

    def get(self, adapter_type: str) -> SeatAdapter:
        if adapter_type in self._adapters:
            return self._adapters[adapter_type]
        return self._adapters["mcp"]

    def list_types(self) -> list[str]:
        return sorted(self._adapters.keys())

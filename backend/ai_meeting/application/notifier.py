"""会议事件异步通知器，用于 CLI 长轮询唤醒。"""

import asyncio
from weakref import WeakValueDictionary


class RoomNotifier:
    """同一频道的等待者共享一次性事件，最后一个等待者退出后自动回收。"""

    def __init__(self) -> None:
        self._events: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()

    def current_token(self, room_id: str) -> asyncio.Event:
        """查库前保留当前事件，即使通知早于等待也能感知变化。"""
        event = self._events.get(room_id)
        if event is None:
            event = asyncio.Event()
            self._events[room_id] = event
        return event

    async def notify(self, room_id: str) -> None:
        """提交后唤醒旧事件的所有等待者，新请求使用下一次事件。"""
        event = self._events.pop(room_id, None)
        if event is not None:
            event.set()

    async def wait_for_change(self, room_id: str, since_token: asyncio.Event, timeout: float) -> bool:
        """等待查库前取得的事件，超时返回 False。"""
        if since_token.is_set():
            return True
        try:
            async with asyncio.timeout(timeout):
                return await since_token.wait()
        except TimeoutError:
            return False

"""会议事件异步通知器，用于 CLI 长轮询唤醒。"""

import asyncio
from collections import defaultdict


class RoomNotifier:
    """按 room_id 管理内存态 asyncio.Condition，提交事务完成后再触发通知。"""

    def __init__(self) -> None:
        self._versions: dict[str, int] = defaultdict(int)
        self._conditions: dict[str, asyncio.Condition] = {}

    def _get_condition(self, room_id: str) -> asyncio.Condition:
        cond = self._conditions.get(room_id)
        if cond is None:
            cond = asyncio.Condition()
            self._conditions[room_id] = cond
        return cond

    def current_token(self, room_id: str) -> int:
        """获取当前房间通知版本号，用于防止查库与等待之间的竞态遗漏。"""
        return self._versions[room_id]

    async def notify(self, room_id: str) -> None:
        """在写事务提交后唤醒所有等待该房间的长轮询连接。"""
        cond = self._get_condition(room_id)
        async with cond:
            self._versions[room_id] += 1
            cond.notify_all()

    async def wait_for_change(self, room_id: str, since_token: int, timeout: float) -> bool:
        """等待房间版本号变化，超时返回 False，被唤醒返回 True。"""
        if self._versions[room_id] != since_token:
            return True
        cond = self._get_condition(room_id)
        try:
            async with cond:
                if self._versions[room_id] != since_token:
                    return True
                await asyncio.wait_for(
                    cond.wait_for(lambda: self._versions[room_id] != since_token),
                    timeout=timeout,
                )
                return True
        except TimeoutError:
            return False

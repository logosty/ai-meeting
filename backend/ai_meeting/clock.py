"""可控时钟抽象，确保所有超时与租约测试可确定性执行。"""

from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    """UTC 时钟接口。"""

    def now(self) -> datetime:
        """返回当前 UTC 时间。"""
        ...


class SystemClock:
    """生产环境系统 UTC 时钟。"""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock:
    """测试环境可控时钟。"""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float = 0, minutes: float = 0, hours: float = 0) -> datetime:
        """推进时间并返回推进后的 UTC 时间。"""
        self._now = self._now + timedelta(seconds=seconds, minutes=minutes, hours=hours)
        return self._now

    def set_now(self, dt: datetime) -> None:
        """设置指定 UTC 时间。"""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        self._now = dt.astimezone(timezone.utc)

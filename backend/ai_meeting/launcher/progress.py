"""托管轮次的进度与停止回执。"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import datetime


class TurnProgress:
    """记录当前或最近结束轮次的时间和停止状态。

    @author ganyingle
    @date: 2026-12-29 20:31
    """

    def __init__(self) -> None:
        self.turn_id = ""
        self.stop_state = "NONE"
        self.started = self.last_event = self.finished = 0.0
        self.last_progress_at = ""
        self.warned = False
        self._timer: asyncio.TimerHandle | None = None
        try:
            self.threshold = max(1, int(os.getenv("AI_MEETING_STALL_SECONDS", "120")))
        except ValueError:
            self.threshold = 120

    def begin(self, on_stall) -> None:
        self.turn_id = uuid.uuid4().hex
        self.stop_state = "NONE"
        self.started = time.monotonic()
        self.finished = 0.0
        self.warned = False
        self.touch()
        self._timer = asyncio.get_running_loop().call_later(self.threshold, self._check, on_stall)

    def touch(self) -> None:
        self.last_event = time.monotonic()
        self.last_progress_at = datetime.now().astimezone().isoformat(timespec="seconds")

    def _check(self, on_stall) -> None:
        # 使用单个定时器，流式输出不需要反复创建回调。
        remaining = self.threshold - (time.monotonic() - self.last_event)
        if remaining <= 0:
            if not self.warned:
                self.warned = True
                on_stall(self.threshold)
            return
        self._timer = asyncio.get_running_loop().call_later(remaining, self._check, on_stall)

    def finish(self, *, failed: bool) -> None:
        self.finished = time.monotonic()
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self.stop_state == "STOPPING":
            self.stop_state = "FAILED" if failed else "STOPPED"

    def snapshot(self) -> dict:
        now = self.finished or time.monotonic()
        idle = max(0, int(now - self.last_event)) if self.turn_id else 0
        return {
            "turn_id": self.turn_id,
            "stop_state": self.stop_state,
            "elapsed_seconds": max(0, int(now - self.started)) if self.turn_id else 0,
            "idle_seconds": idle,
            "last_progress_at": self.last_progress_at,
            "stalled": not self.finished and idle >= self.threshold,
        }

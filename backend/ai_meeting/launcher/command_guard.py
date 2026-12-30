"""为仍有外部命令收尾的 CLI 工作区暂缓后续轮次。"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from pathlib import Path

_log = logging.getLogger(__name__)
_draining: set[CommandGuard] = set()
_POLL_SECONDS = 0.5
type ProcessRow = tuple[int, int, str] | tuple[int, int, str, str]
type ProcessTable = dict[int, ProcessRow]
_CLI_SELF_HELPER_NAMES = frozenset({"traecli"})


def _row_comm_name(row: ProcessRow) -> str:
    if len(row) < 4 or not row[3]:
        return ""
    return Path(row[3]).name.lower()


def _is_cli_self_helper(rows: ProcessTable, root: int, pid: int) -> bool:
    """排除 CLI 惰性拉起的同名常驻辅助进程（如 traecli --bdms-sign）。"""
    if pid == root or root not in rows or pid not in rows:
        return False
    root_name = _row_comm_name(rows[root])
    if root_name not in _CLI_SELF_HELPER_NAMES:
        return False
    row = rows[pid]
    return row[0] == root and _row_comm_name(row) == root_name


def _process_table() -> ProcessTable:
    """只读取本用户进程的父子关系、进程组、启动时间与可执行名，避免采集命令参数。"""
    result = subprocess.run(
        ["/bin/ps", "-x", "-o", "pid=,ppid=,pgid=,stat=,lstart=,comm="],
        env={"LC_ALL": "C"}, capture_output=True, text=True, timeout=1, check=True,
    )
    rows: ProcessTable = {}
    for line in result.stdout.splitlines():
        parts = line.strip().split(maxsplit=9)
        if len(parts) < 9:
            continue
        pid, ppid, pgid, status = parts[:4]
        started = " ".join(parts[4:9])
        comm = parts[9].strip() if len(parts) > 9 else ""
        if not status.startswith("Z"):
            rows[int(pid)] = (int(ppid), int(pgid), started, comm)
    if not rows:
        raise ValueError("进程表为空")
    return rows


def _children(rows: ProcessTable, root: int, known: dict[int, str]) -> dict[int, str]:
    """跟踪 CLI 专用进程组以及已观察到的独立子进程，排除复用的 PID 与 CLI 自生辅助进程。"""
    children: dict[int, list[int]] = {}
    stack = [
        pid for pid, row in rows.items()
        if (row[1] == root or known.get(pid) == row[2]) and not _is_cli_self_helper(rows, root, pid)
    ]
    for pid, row in rows.items():
        if not _is_cli_self_helper(rows, root, pid):
            children.setdefault(row[0], []).append(pid)
    found = {}
    while stack:
        pid = stack.pop()
        if pid not in found:
            found[pid] = rows[pid][2]
            stack.extend(children.get(pid, ()))
    found.pop(root, None)
    return found


def workspace_busy(cwd: str) -> bool:
    """工作区相同或互相包含时，共享旧轮次的收尾状态。"""
    if not _draining:
        return False
    path = Path(cwd).resolve()
    return any(path.is_relative_to(g.cwd) or g.cwd.is_relative_to(path) for g in _draining)


async def wait_workspace_idle(cwd: str, *, cancel_event: asyncio.Event | None = None) -> bool:
    """等待冲突命令自行结束，可随时取消等待。"""
    while workspace_busy(cwd):
        if cancel_event is None:
            await asyncio.sleep(_POLL_SECONDS)
        else:
            try:
                await asyncio.wait_for(cancel_event.wait(), _POLL_SECONDS)
                return False
            except TimeoutError:
                pass
    return cancel_event is None or not cancel_event.is_set()


class CommandGuard:
    """按轮次记录新增子进程，收尾期间只观察进程，不发送终止信号。"""

    def __init__(self, cwd: str) -> None:
        self.cwd = Path(cwd).resolve()
        self._root = 0
        self._started: str | None = None
        self._baseline: dict[int, str] = {}
        self._remaining: dict[int, str] = {}
        self._poller: asyncio.Task[None] | None = None

    async def __aenter__(self) -> CommandGuard:
        return self

    async def begin(self, pid: int) -> None:
        # CLI 启动时已有的常驻辅助进程不属于本轮外部命令。
        if self._root == pid:
            return
        self._root = pid
        self._started = None
        self._baseline = await self._snapshot() or {}

    async def _snapshot(self) -> dict[int, str] | None:
        try:
            rows = await asyncio.to_thread(_process_table)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        root = self._root
        if root in rows:
            started = rows[root][2]
            if self._started is None:
                self._started = started
            elif self._started != started:
                # 原组长 PID 已复用，只跟踪之前明确识别过的进程。
                root = -1
        return _children(rows, root, self._remaining)

    async def capture(self) -> bool:
        """在中断前记录子进程，避免 CLI 退出后无法再从父进程定位。"""
        current = await self._snapshot()
        if current is None:
            return True
        self._remaining = {
            pid: start for pid, start in current.items() if self._baseline.get(pid) != start
        }
        return bool(self._remaining)

    async def __aexit__(self, *exc: object) -> None:
        if not self._root:
            return
        _draining.add(self)
        try:
            if not await self.capture():
                _draining.discard(self)
                return
        finally:
            if self in _draining:
                _log.warning(
                    "CLI 外部命令尚未确认结束，暂缓工作区写入 cwd=%s pid=%s remaining=%s",
                    self.cwd, self._root, sorted(self._remaining),
                )
                self._poller = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        try:
            while True:
                await asyncio.sleep(_POLL_SECONDS)
                if not await self.capture():
                    _log.info("CLI 外部命令收尾完成 cwd=%s pid=%s", self.cwd, self._root)
                    return
        finally:
            _draining.discard(self)

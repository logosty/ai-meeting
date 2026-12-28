"""从 Kiro V3 内置的交互式用量面板读取套餐剩余额度。"""

import asyncio
import logging
import os
import pty
import re
import select
import tempfile
import termios
import time
from datetime import date
from decimal import Decimal

from ai_meeting.launcher.runtime import build_runtime_env
from ai_meeting.launcher.session import _terminate_process_group

_LOG = logging.getLogger(__name__)
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*?(?:\x07|\x1b\\)|[78])")
_MENU = re.compile(r"/usage\s+Show plan usage and billing information\s+─+\s+esc to cancel\s+·\s+↵ to select")
_PANEL = re.compile(
    r"Estimated Usage\s*\|\s*resets on (\d{4}-\d\d-\d\d)\s*\|\s*(KIRO [^|]{1,64}?)\s+"
    r"Credits\s*\(([\d,.]+) of ([\d,.]+) covered in plan\)"
)


def _wait_for(fd: int, pattern: re.Pattern, timeout: float, stage: str) -> re.Match:
    """只匹配当前交互阶段的新输出，限制启动动画占用的内存。"""
    deadline = time.monotonic() + timeout
    data = b""
    while (left := deadline - time.monotonic()) > 0 and select.select([fd], [], [], left)[0]:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        data = (data + chunk)[-65536:]
        screen = " ".join(_ANSI.sub("", data.decode(errors="ignore")).split())
        match = pattern.search(screen)
        if match:
            return match
    _LOG.warning("Kiro 用量查询未识别预期界面 stage=%s", stage)
    raise TimeoutError(stage)


def _read_panel(fd: int) -> list[dict]:
    _wait_for(fd, re.compile(r"› ask a question or describe a task"), 55, "ready")
    os.write(fd, b"/usage")
    # 绝不向普通输入框提交文本，只有内置用量菜单明确选中时才按回车。
    _wait_for(fd, _MENU, 5, "menu")
    os.write(fd, b"\r")
    reset, plan, used, total = _wait_for(fd, _PANEL, 15, "panel").groups()
    spent, limit = (Decimal(value.replace(",", "")) for value in (used, total))
    if limit <= 0:
        return []
    remaining = max(Decimal(0), limit - spent)
    _LOG.debug("已读取 Kiro 套餐用量面板")
    return [{
        "name": plan, "windows": [], "balance": f"{remaining:.2f}",
        "remainingPercent": float(round(remaining * 100 / limit, 1)),
        "resetDate": date.fromisoformat(reset).isoformat(),
    }]


async def kiro_usage(binary: str, proxy: dict) -> list[dict]:
    """使用一次性空工作区和独立终端，查询后退出并回收 CLI。"""
    env = build_runtime_env({"TERM": "xterm-256color"}, proxy_config=proxy, tool="kiro")
    with tempfile.TemporaryDirectory(prefix="ai-meeting-quota-") as cwd:
        master, slave = pty.openpty()
        try:
            termios.tcsetwinsize(slave, (36, 120))
            proc = await asyncio.create_subprocess_exec(
                binary, "chat", "--v3", "--trust-workspace", cwd=cwd, env=env,
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
            )
            try:
                os.close(slave)
                slave = None
                result = await asyncio.to_thread(_read_panel, master)
                # 关闭用量面板并正常退出，超时再终止进程组。
                try:
                    os.write(master, b"\x1b")
                    await asyncio.sleep(0.2)
                    os.write(master, b"\x03\x03")
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except (TimeoutError, OSError):
                    _LOG.debug("Kiro 用量面板退出时回收进程组")
                return result
            finally:
                await _terminate_process_group(proc)
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)

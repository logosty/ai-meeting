"""托管模型结束轮次后仍在运行的外部命令。"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_meeting.launcher import command_guard as guard
from ai_meeting.launcher.acp_session import AcpPersistentSession
from ai_meeting.launcher.codex_session import CodexAppServerSession


@pytest.mark.parametrize("adapter", ["codex", "acp"])
async def test_interrupt_waits_for_detached_command_only_in_overlapping_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str,
) -> None:
    cwd = str(tmp_path / "repo")
    rows = {10: (1, 10, "cli"), 11: (10, 10, "helper")}
    monkeypatch.setattr(guard, "_process_table", rows.copy)
    monkeypatch.setattr(guard, "_POLL_SECONDS", 0.01)
    if adapter == "codex":
        session = CodexAppServerSession(binary="mock", cwd=cwd, model="default")
    else:
        session = AcpPersistentSession(cmd=["mock"], cwd=cwd, model="default", tool_label="mock")
    reader = asyncio.StreamReader()
    session._proc = SimpleNamespace(pid=10, returncode=None, stdout=reader)
    session._initialized = True
    monkeypatch.setattr(session, "close", AsyncMock())
    cancel = asyncio.Event()
    active_id = None

    async def send(payload: dict) -> None:
        nonlocal active_id
        if payload["method"] in ("turn/start", "session/prompt"):
            active_id = payload["id"]
            rows[12] = (10, 12, "writer")
            if adapter == "codex":
                reader.feed_data(b'{"method":"turn/started","params":{"turn":{"id":"t"}}}\n')
            cancel.set()
            return
        assert payload["method"] in ("turn/interrupt", "session/cancel")
        rows[12] = (1, 12, "writer")
        if adapter == "codex":
            reply = {"method": "turn/completed", "params": {"turn": {"status": "interrupted"}}}
        else:
            reply = {"id": active_id, "result": {"stopReason": "cancelled"}}
        reader.feed_data((json.dumps(reply) + "\n").encode())

    monkeypatch.setattr(session, "_send_json", send)
    result = await session.send_turn(prompt="写入", cancel_event=cancel)
    assert result.cancelled
    assert guard.workspace_busy(cwd)
    assert guard.workspace_busy(str(tmp_path))
    assert guard.workspace_busy(str(tmp_path / "repo" / "subdir"))
    assert not guard.workspace_busy(str(tmp_path / "repo-other"))
    assert not await guard.wait_workspace_idle(cwd, cancel_event=cancel)
    assert guard.workspace_busy(cwd)
    # 已经脱离的命令退出，同 PID 的无关进程应当放行。
    rows[12] = (1, 12, "new-process")
    assert await asyncio.wait_for(guard.wait_workspace_idle(cwd), 1)


async def test_normal_turn_waits_for_background_command_even_if_probe_fails_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd = str(tmp_path)
    rows = {10: (1, 10, "cli"), 11: (10, 10, "helper")}
    monkeypatch.setattr(guard, "_process_table", rows.copy)
    monkeypatch.setattr(guard, "_POLL_SECONDS", 0.01)
    async with guard.CommandGuard(cwd) as commands:
        await commands.begin(10)
        rows[12] = (1, 10, "writer")
    assert guard.workspace_busy(cwd)
    with monkeypatch.context() as patch:
        def unavailable():
            raise OSError("进程信息暂时不可用")

        patch.setattr(guard, "_process_table", unavailable)
        assert await commands.capture()
        assert guard.workspace_busy(cwd)
    del rows[12]
    assert await asyncio.wait_for(guard.wait_workspace_idle(cwd), 1)
    assert not guard.workspace_busy(cwd)


async def test_cli_lazy_self_helper_does_not_block_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd = str(tmp_path)
    rows = {10: (1, 10, "cli", "/Users/test/.local/bin/traecli")}
    monkeypatch.setattr(guard, "_process_table", rows.copy)
    monkeypatch.setattr(guard, "_POLL_SECONDS", 0.01)
    async with guard.CommandGuard(cwd) as commands:
        await commands.begin(10)
        # 轮次期间 traecli 惰性拉起同名签名辅助进程（如 traecli --bdms-sign）
        rows[11] = (10, 10, "signer", "/Users/test/.local/bin/traecli")
    assert not guard.workspace_busy(cwd)

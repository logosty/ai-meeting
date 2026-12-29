"""本机 CLI 启动器、ACP/app-server 软中断、分级哨兵与主持拉起单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from ai_meeting.application.chatroom import ChatRoomService
from ai_meeting.config import AppConfig
from ai_meeting.domain.errors import MeetingError
from ai_meeting.launcher import LauncherManager
from ai_meeting.storage.database import Database


def _write_mock_script(path: Path, body: str) -> Path:
    script = "#!/usr/bin/env python3\n" + textwrap.dedent(body)
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _make_agy_acp_mock(
    path: Path,
    *,
    handler_body: str,
    setup_body: str = "",
    session_id: str = "conv-123",
    models_stdout: str = "",
) -> Path:
    """生成最小可用的 agy acp JSON-RPC mock 可执行脚本。"""
    indented_setup = textwrap.indent(textwrap.dedent(setup_body), "        ")
    indented_handler = textwrap.indent(textwrap.dedent(handler_body), "                ")
    body = f"""
        import json, os, sys, threading
        args = sys.argv[1:]
        if args == ["models"]:
            sys.stdout.write({models_stdout!r})
            sys.stdout.flush()
            sys.exit(0)
        assert args == ["acp", "--dangerously-skip-permissions"], f"unexpected args: {{args}}"
        pid = os.getpid()
        cwd = os.getcwd()
        write_lock = threading.Lock()
        state = {{"turn": 0, "active_rid": None, "config": [], "cancel_event": threading.Event()}}
        def write(obj):
            with write_lock:
                sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
                sys.stdout.flush()
        def send_text(text):
            write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": {session_id!r}, "update": {{
                "sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": text}}
            }}}}}})
        def send_tool(call_id, command, state_name="in_progress", output=""):
            if state_name == "completed":
                write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": {session_id!r}, "update": {{
                    "sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed", "rawOutput": output
                }}}}}})
            else:
                write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": {session_id!r}, "update": {{
                    "sessionUpdate": "tool_call", "toolCallId": call_id, "title": "run", "kind": "execute",
                    "status": "in_progress", "rawInput": {{"command": command}}
                }}}}}})
        def finish(rid, stop_reason="end_turn", usage=None):
            res = {{"stopReason": stop_reason}}
            if usage:
                res["usage"] = usage
            write({{"jsonrpc": "2.0", "id": rid, "result": res}})
            state["active_rid"] = None
{indented_setup}
        for line in sys.stdin:
            if not line.strip():
                continue
            msg = json.loads(line)
            method = msg.get("method")
            rid = msg.get("id")
            params = msg.get("params") or {{}}
            if method == "initialize":
                write({{"jsonrpc": "2.0", "id": rid, "result": {{
                    "protocolVersion": 1, "agentCapabilities": {{"loadSession": True}}
                }}}})
            elif method == "session/new":
                write({{"jsonrpc": "2.0", "id": rid, "result": {{
                    "sessionId": {session_id!r},
                    "configOptions": [
                        {{"id": "model", "category": "model", "type": "select", "currentValue": "gemini-4-hydrogen", "options": [
                            {{"value": "gemini-4-hydrogen", "name": "Gemini Hydrogen"}},
                            {{"value": "gemini-4-neon", "name": "Gemini Neon"}}
                        ]}},
                        {{"id": "thought_level", "category": "thought_level", "type": "select", "currentValue": "high", "options": [
                            {{"value": "low", "name": "Low"}},
                            {{"value": "medium", "name": "Medium"}},
                            {{"value": "high", "name": "High"}}
                        ]}}
                    ]
                }}}})
            elif method == "session/load":
                write({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
            elif method == "session/set_config_option":
                state["config"].append(params)
                write({{"jsonrpc": "2.0", "id": rid, "result": {{"configOptions": [
                    {{"id": "thought_level", "category": "thought_level", "type": "select", "currentValue": "high", "options": [
                        {{"value": "low", "name": "Low"}},
                        {{"value": "medium", "name": "Medium"}},
                        {{"value": "high", "name": "High"}}
                    ]}}
                ]}}}})
            elif method == "session/set_model":
                state["config"].append({{"set_model": params}})
                write({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
            elif method == "session/cancel":
                state["cancel_event"].set()
                active = state["active_rid"]
                if active is not None:
                    finish(active, "cancelled")
            elif method == "session/prompt":
                state["turn"] += 1
                state["cancel_event"].clear()
                state["active_rid"] = rid
                prompt = params["prompt"][0]["text"]
{indented_handler}
    """
    return _write_mock_script(path, body)


def _make_env(tmp_path: Path) -> tuple[AppConfig, ChatRoomService, LauncherManager]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700, exist_ok=True)
    cfg = AppConfig(data_dir=data_dir)
    db = Database(cfg.db_path)
    chat = ChatRoomService(db=db, config=cfg)
    chat.ensure_default_channel()
    launcher = LauncherManager(chat=chat, config=cfg)
    return cfg, chat, launcher


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("等待条件超时")


def test_presets_and_workspace_crud(tmp_path: Path) -> None:
    _, chat, _ = _make_env(tmp_path)
    presets = chat.list_cli_presets()
    assert [p["preset_id"] for p in presets] == [
        "agy-neon-high",
        "agy-carbon-high",
        "agy-hydrogen-high",
        "codex-default",
        "kiro-default",
        "trae-default",
    ]

    ws = tmp_path / "repo"
    ws.mkdir()
    res = chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    assert res["workspace_path"] == str(ws.resolve())
    st = chat.get_public_status("lobby", desktop=True)
    assert st["workspace_path"] == str(ws.resolve())
    assert st["allow_host_spawn"] is True
    assert len(st["cli_presets"]) == 6

    saved = chat.save_cli_preset(
        name="Custom Fast",
        tool="agy",
        model="gemini-4-hydrogen-low",
        display_name="Antigravity (Fast)",
        default_cwd=str(ws),
    )["preset"]
    assert saved["preset_id"].startswith("agy-")
    assert chat.get_cli_preset(saved["preset_id"])["model"] == "gemini-4-hydrogen-low"

    for tool_name, model_name in (("codex", "gpt-5.4"), ("kiro", "default"), ("trae", "default")):
        created = chat.save_cli_preset(
            name=f"{tool_name} custom",
            tool=tool_name,
            model=model_name,
            default_cwd=str(ws),
        )["preset"]
        assert created["preset_id"].startswith(f"{tool_name}-")
        assert chat.get_cli_preset(created["preset_id"])["tool"] == tool_name
        chat.delete_cli_preset(preset_id=created["preset_id"])

    chat.delete_cli_preset(preset_id=saved["preset_id"])
    assert chat.get_cli_preset(saved["preset_id"]) is None

    with pytest.raises(MeetingError):
        chat.set_channel_workspace(channel_id="lobby", workspace_path=str(tmp_path / "missing"))


def test_managed_worker_blocks_join_and_wait(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    env = dict(os.environ)
    env["AI_MEETING_DATA_DIR"] = str(data_dir)
    env["AM_MANAGED_WORKER"] = "1"
    env["AM_CHANNEL"] = "lobby"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "backend")

    for cmd in (["join", "Antigravity"], ["wait"]):
        proc = subprocess.run(
            [sys.executable, "-m", "ai_meeting.cli", *cmd],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert "托管" in proc.stderr


async def test_spawn_persistent_acp_and_auto_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    seen_turns = tmp_path / "seen.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        models_stdout=(
            "gemini-4-hydrogen-low\tGemini Hydrogen (Low)\n"
            "gemini-4-hydrogen-high\tGemini Hydrogen (High)\n"
            "gemini-pro-orchestrator\tOrchestrator (Carbon)\n"
        ),
        handler_body=f"""
            with open({str(seen_turns)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"pid": pid, "turn": state["turn"], "cwd": cwd, "managed": os.getenv("AM_MANAGED_WORKER")}}) + "\\n")
            reply = "第一轮直出结论" if state["turn"] == 1 else "第二轮常驻续聊结论"
            send_text(reply)
            finish(rid, usage={{"total_tokens": 10}})
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    models = await launcher.list_models(tool="agy")
    assert models["models"] == [
        {"id": "gemini-4-hydrogen", "label": "Gemini Hydrogen", "efforts": ["low", "high"]},
        {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
    ]

    manual = await chat.join_channel(channel_id="lobby", seat="A", display_name="Trae CN")
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high")
    assert spawned["seat"] == "B"
    assert manual["seat"] == "A"

    await chat.user_send(channel_id="lobby", text="请回答 1+1", mode="qa", target_seats=["B"])
    await _wait_until(lambda: any("第一轮直出结论" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"]))

    await chat.user_send(channel_id="lobby", text="继续确认", mode="qa", target_seats=["B"])
    await _wait_until(lambda: any("第二轮常驻续聊结论" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"]))

    records = [json.loads(line) for line in seen_turns.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert records[0]["pid"] == records[1]["pid"]
    assert records[0]["cwd"] == str(ws.resolve())
    assert records[0]["managed"] == "1"

    logs = launcher.read_logs(member_id=spawned["member_id"])
    assert logs["resume_command"] == "agy --resume conv-123"
    assert any(e["kind"] == "reply" for e in logs["entries"])

    await launcher.shutdown()


async def test_host_delegate_skips_auto_reply_and_agy_acp_soft_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    acp_log = tmp_path / "agy_soft.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        session_id="conv-host",
        handler_body=f"""
            if "SLEEP_TEST" in prompt:
                with open({str(acp_log)!r}, "a", encoding="utf-8") as f:
                    f.write(json.dumps({{"event": "sleep", "pid": pid}}) + "\\n")
                continue
            if "AFTER_CANCEL" in prompt:
                with open({str(acp_log)!r}, "a", encoding="utf-8") as f:
                    f.write(json.dumps({{"event": "after_cancel", "pid": pid}}) + "\\n")
                send_text("agy软停后继续")
                finish(rid)
                continue
            send_tool("tc1", "am contact B '帮忙查下' --delegate")
            send_tool("tc1", "am contact B '帮忙查下' --delegate", "completed", "ok")
            send_text("已委派，等待 B 返回")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")

    await chat.user_send(channel_id="lobby", text="请主持分工", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("暂缓父任务" in e["detail"] for e in launcher.read_logs(member_id=spawned["member_id"])["entries"])
    )
    msgs = chat.get_public_history(channel_id="lobby")["messages"]
    assert not any("已委派，等待 B 返回" in m["content"] for m in msgs)

    # agy acp 软停止后常驻进程 PID 不变，下一轮无缝继续。
    await chat.user_send(channel_id="lobby", text="SLEEP_TEST", mode="chat", target_seats=["A"])
    await _wait_until(lambda: acp_log.exists() and launcher._workers[spawned["member_id"]].running)
    res = launcher.stop_turn(member_id=spawned["member_id"])
    assert res["requested"] is True and res["stopped"] is False
    await _wait_until(lambda: not launcher._workers[spawned["member_id"]].running)
    assert spawned["member_id"] in launcher._workers

    await chat.user_send(channel_id="lobby", text="AFTER_CANCEL", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any("agy软停后继续" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    ev = [json.loads(line) for line in acp_log.read_text(encoding="utf-8").splitlines()]
    assert ev[0]["pid"] == ev[1]["pid"]

    status = launcher.enrich_status(chat.get_public_status("lobby", desktop=True))
    member_a = next(m for m in status["online_members"] if m["seat"] == "A")
    assert member_a["managed"]["tool"] == "agy"
    assert member_a["listening"] is True

    await launcher.shutdown()


async def test_leave_clears_chat_pending_so_next_member_does_not_get_old_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    received = tmp_path / "received.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        session_id="conv-fresh",
        handler_body=f"""
            with open({str(received)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"content": prompt}}, ensure_ascii=False) + "\\n")
            send_text("新成员正常回复")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))

    old = await chat.join_channel(channel_id="lobby", seat="A", display_name="OldA")
    await chat.user_send(channel_id="lobby", text="你下线吧", mode="chat", target_seats=["A"])
    got_old = await chat.wait_next(channel_id="lobby", binding=old["binding"], wait_seconds=1)
    assert got_old["content"] == "你下线吧"
    await chat.leave_channel(channel_id="lobby", binding=old["binding"])

    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await asyncio.sleep(0.2)
    assert spawned["member_id"] in launcher._workers
    assert not received.exists()

    await chat.user_send(channel_id="lobby", text="你是谁", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any("新成员正常回复" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    prompts = [json.loads(line)["content"] for line in received.read_text(encoding="utf-8").splitlines()]
    assert len(prompts) == 1
    assert "你下线吧" not in prompts[0]
    assert "你是谁" in prompts[0]
    await launcher.shutdown()


async def test_silent_host_change_roster_in_prompt_and_tool_done_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    received = tmp_path / "received.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        session_id="conv-opt",
        handler_body=f"""
            with open({str(received)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"content": prompt}}, ensure_ascii=False) + "\\n")
            send_text("已收到")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await chat.join_channel(channel_id="lobby", seat="B", display_name="Trae CN")

    await chat.set_channel_host(channel_id="lobby", seat="A")
    await _wait_until(
        lambda: any(
            "静默确认主持人变更通知" in e["detail"]
            for e in launcher.read_logs(member_id=spawned["member_id"])["entries"]
        )
    )
    assert not received.exists()

    await chat.user_send(channel_id="lobby", text="你好", mode="chat", target_seats=["A"])
    await _wait_until(lambda: received.exists())
    prompts = [json.loads(line)["content"] for line in received.read_text(encoding="utf-8").splitlines()]
    assert len(prompts) == 1
    assert "当前在线席位：" in prompts[0]
    assert "A:" in prompts[0] and "[主持]" in prompts[0]
    assert "B: Trae CN" in prompts[0]

    worker = launcher._workers[spawned["member_id"]]
    await worker._on_adapter_event({"kind": "tool", "state": "ACTIVE", "tool": "run_command", "detail": "am status"})
    assert "am status" in worker.phase
    await worker._on_adapter_event({"kind": "tool", "state": "DONE", "tool": "run_command", "detail": "am status"})
    assert worker.phase == "思考与回复中…"

    await launcher.shutdown()


async def test_workspace_switch_during_warmup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧预热在收到取消后才返回会话时，仍须关闭旧会话并使用新目录。"""
    from unittest.mock import AsyncMock
    from ai_meeting.launcher.tools.agy import AgyAdapter

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    started = asyncio.Event()
    late_session = AsyncMock()
    original_open = AgyAdapter.open_session

    async def delayed_open(self, **kwargs):
        if kwargs["cwd"] == str(old.resolve()):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return late_session
        return await original_open(self, **kwargs)

    mock_agy = _make_agy_acp_mock(tmp_path / "mock_agy", handler_body="send_text(cwd)\nfinish(rid)")
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))
    monkeypatch.setattr(AgyAdapter, "open_session", delayed_open)
    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(old))
    try:
        await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
        await asyncio.wait_for(started.wait(), 3)
        chat.set_channel_workspace(channel_id="lobby", workspace_path=str(new))
        await asyncio.wait_for(launcher.sync_channel_workspace("lobby"), 3)
        late_session.close.assert_awaited_once()
        await chat.user_send(channel_id="lobby", text="当前目录", mode="qa", target_seats=["A"])
        await _wait_until(lambda: any(
            msg["content"] == str(new.resolve()) for msg in chat.get_public_history(channel_id="lobby")["messages"]
        ))
    finally:
        await launcher.shutdown()


async def test_workspace_switch_reloads_active_worker_and_global_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_ws = tmp_path / "global_ws"
    channel_ws = tmp_path / "channel_ws"
    global_ws.mkdir()
    channel_ws.mkdir()
    seen = tmp_path / "ws_seen.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        session_id="conv-ws",
        handler_body=f"""
            with open({str(seen)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"pid": pid, "cwd": cwd}}) + "\\n")
            send_text(cwd)
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_global_workspace(workspace_path=str(global_ws))
    st = chat.get_public_status("lobby", desktop=True)
    assert st["global_workspace"] == str(global_ws.resolve())

    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await chat.user_send(channel_id="lobby", text="你在哪", mode="qa", target_seats=["A"])
    await _wait_until(lambda: seen.exists())

    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(channel_ws))
    reloaded = await launcher.sync_channel_workspace("lobby")
    assert reloaded == 1
    assert launcher._workers[spawned["member_id"]].cwd == str(channel_ws.resolve())

    await chat.user_send(channel_id="lobby", text="现在在哪", mode="qa", target_seats=["A"])
    await _wait_until(lambda: len(seen.read_text(encoding="utf-8").splitlines()) >= 2)

    records = [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]
    assert records[0]["cwd"] == str(global_ws.resolve())
    assert records[1]["cwd"] == str(channel_ws.resolve())
    assert records[0]["pid"] != records[1]["pid"]
    assert any(
        "工作区已切换至" in e["detail"]
        for e in launcher.read_logs(member_id=spawned["member_id"])["entries"]
    )
    await launcher.shutdown()


async def test_shutdown_leaves_managed_seats_and_bridge_service_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    import tempfile

    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _make_agy_acp_mock(tmp_path / "mock_agy", handler_body="finish(rid)")
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    assert any(
        m["member_id"] == spawned["member_id"]
        for m in chat.get_public_status("lobby", desktop=True)["online_members"]
    )

    await launcher.shutdown()
    assert not any(
        m["member_id"] == spawned["member_id"]
        for m in chat.get_public_status("lobby", desktop=True)["online_members"]
    )

    bridge_path = Path(__file__).resolve().parents[2] / "macos" / "bridge.py"
    spec = importlib.util.spec_from_file_location("ai_meeting_bridge", bridge_path)
    assert spec is not None and spec.loader is not None
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="am_t_") as td:
        iso_root = Path(td)
        iso_root.chmod(0o700)
        monkeypatch.setenv("AI_MEETING_DATA_DIR", str(iso_root))
        try:
            started = bridge.dispatch(iso_root, "start-service", {})
            assert started["ok"] is True and started["started"] is True
            assert (iso_root / "am.sock").exists()

            snap = bridge.dispatch(iso_root, "snapshot", {"channel_id": "lobby", "start": False})
            assert snap["state"]["channel_id"] == "lobby"
            assert snap["state"]["allow_host_spawn"] is True

            stopped = bridge.dispatch(iso_root, "stop-service", {})
            assert stopped["ok"] is True and stopped["stopped"] is True
            assert not (iso_root / "am.sock").exists()

            with pytest.raises(ValueError, match="本地服务已停止"):
                bridge.dispatch(iso_root, "snapshot", {"channel_id": "lobby", "start": False})

            import socket
            with socket.socket(socket.AF_UNIX) as stale:
                stale.bind(str(iso_root / "am.sock"))
            with pytest.raises(ValueError, match="服务未运行"):
                bridge.dispatch(iso_root, "snapshot", {"channel_id": "lobby", "start": False})
            (iso_root / "am.sock").unlink()
        finally:
            bridge.dispatch(iso_root, "stop-service", {})


async def test_managed_priority_pauses_then_resumes_same_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证托管席位中断旧轮次后先交付紧急任务，恢复时交回原线程。"""
    started = tmp_path / "running"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_priority",
        handler_body=f"""
            if state["turn"] == 1:
                import pathlib
                pathlib.Path({str(started)!r}).touch()
                continue
            send_text("紧急回复" if "topic: 紧急问题" in prompt else "恢复后回复")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))
    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(tmp_path))
    try:
        await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
        first = await chat.user_send(text="原问题", mode="qa", target_seats=["A"])
        await _wait_until(started.exists)
        urgent = await chat.user_send(text="紧急问题", mode="qa", target_seats=["A"], strategy="priority")

        def delivered(post, text):
            return any(m["thread_id"] == post["thread"]["thread_id"] and m["content"] == text
                       for m in chat.get_public_history(channel_id="lobby")["messages"])

        await _wait_until(lambda: delivered(urgent, "紧急回复"))
        paused = chat.get_public_status()["active_threads"][0]["tasks"][0]
        assert paused["execution_state"] == "PAUSED"
        await chat.resume_task(channel_id="lobby", task_id=paused["task_id"])
        await _wait_until(lambda: delivered(first, "恢复后回复"))
        assert chat.get_public_status()["active_threads"] == []
    finally:
        await launcher.shutdown()


async def test_midway_reminder_auto_soft_interrupts_and_completes_pending_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L2 哨兵：执行 TASK 期间收到主持定向提醒时，自动软中断、保留热进程并立刻补交原任务。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    flag = tmp_path / "b_entered.flag"
    acp_log = tmp_path / "b_l2.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        session_id="conv-b",
        handler_body=f"""
            import pathlib
            with open({str(acp_log)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"turn": state["turn"], "pid": pid, "prompt": prompt}}, ensure_ascii=False) + "\\n")
            if state["turn"] == 1:
                pathlib.Path({str(flag)!r}).write_text("1", encoding="utf-8")
                # 不主动 finish，等待哨兵触发 session/cancel 软中断
                continue
            send_text("按新分工调整后的正式结论")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    host = await chat.join_channel(channel_id="lobby", seat="A", display_name="HostA")
    await chat.set_channel_host(channel_id="lobby", seat="A")
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="B")

    delegated = await chat.contact_seat(
        channel_id="lobby", binding=host["binding"], to_seat="B", content="原任务：查 5h", delegate=True
    )
    await _wait_until(lambda: flag.exists())
    # 在 B 执行期间发送主持定向提醒，哨兵应自动发 session/cancel 软中断。
    await chat.contact_seat(
        channel_id="lobby", binding=host["binding"], to_seat="B", content="改查 T-5h~T-3.5h"
    )

    await _wait_until(
        lambda: any(
            m["type"] == "RESULT" and m["thread_id"] == delegated["thread_id"]
            for m in chat.get_public_history(channel_id="lobby", limit=20)["messages"]
        ),
        timeout=5.0,
    )
    msgs = chat.get_public_history(channel_id="lobby", limit=20)["messages"]
    results = [m for m in msgs if m["type"] == "RESULT" and m["thread_id"] == delegated["thread_id"]]
    assert len(results) == 1
    assert "按新分工调整后的正式结论" in results[0]["content"]
    assert not any(m["type"] == "CHAT" and m["seat"] == "B" and "按新分工调整后的正式结论" in m["content"] for m in msgs)

    turns = [json.loads(line) for line in acp_log.read_text(encoding="utf-8").splitlines()]
    assert len(turns) == 2
    assert turns[0]["pid"] == turns[1]["pid"]
    assert "改查 T-5h~T-3.5h" in turns[1]["prompt"]

    with chat.db.read() as conn:
        row = conn.execute("SELECT status FROM chat_threads WHERE thread_id = ?", (delegated["thread_id"],)).fetchone()
        assert row is not None and row["status"] == "DONE"
    logs = launcher.read_logs(member_id=spawned["member_id"])["entries"]
    assert any("收到中途定向提醒，已触发软中断" in e["detail"] for e in logs)
    assert any("已结合中途提醒自动代为交卷" in e["detail"] for e in logs)
    await launcher.shutdown()


async def test_host_contact_still_auto_sends_summary_and_strips_pre_tool_narration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg, chat, launcher = _make_env(tmp_path)
    db_path = cfg.db_path
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        session_id="conv-a",
        handler_body=f"""
            import sqlite3
            send_text("正在查询并安排分工…")
            cmd = "am contact B '帮忙查一下' --delegate"
            send_tool("tc1", cmd)
            conn = sqlite3.connect({str(db_path)!r})
            seq = conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM chat_messages WHERE channel_id='lobby'").fetchone()[0]
            conn.execute(
                "INSERT INTO chat_messages(channel_id, seq, sender_type, sender_seat, sender_name, msg_type, visibility, target_seats_json, content, meta_json, created_at) "
                "VALUES ('lobby', ?, 'AI', 'A', 'Host', 'DELEGATE', 'PUBLIC', '[\\"B\\"]', '帮忙查一下', '{{}}', '2026-12-25T08:00:00+00:00')",
                (seq,),
            )
            conn.commit()
            conn.close()
            send_tool("tc1", cmd, "completed", "ok")
            send_text("已分工给 B，请稍候。")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    await chat.join_channel(channel_id="lobby", seat="B", display_name="WorkerB")
    await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await chat.user_send(channel_id="lobby", text="安排分工", mode="chat", target_seats=["A"])

    await _wait_until(
        lambda: any(
            m["type"] == "CHAT" and m["seat"] == "A"
            for m in chat.get_public_history(channel_id="lobby", limit=20)["messages"]
        )
    )
    a_chats = [
        m["content"]
        for m in chat.get_public_history(channel_id="lobby", limit=20)["messages"]
        if m["type"] == "CHAT" and m["seat"] == "A"
    ]
    assert a_chats == ["已分工给 B，请稍候。"]
    assert "正在查询" not in a_chats[0]
    await launcher.shutdown()


async def test_batch_ready_messages_delivered_in_single_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    turn1_entered = tmp_path / "t1.flag"
    turn1_go = tmp_path / "t1_go.flag"
    seen = tmp_path / "batch_seen.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy",
        session_id="conv-batch",
        handler_body=f"""
            import pathlib, time
            with open({str(seen)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"turn": state["turn"], "content": prompt}}, ensure_ascii=False) + "\\n")
            if state["turn"] == 1:
                pathlib.Path({str(turn1_entered)!r}).write_text("1", encoding="utf-8")
                while not pathlib.Path({str(turn1_go)!r}).exists():
                    time.sleep(0.05)
                send_text("第1轮完成")
                finish(rid)
            else:
                send_text("已一次性汇总两条消息")
                finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    b = await chat.join_channel(channel_id="lobby", seat="B", display_name="B")
    c = await chat.join_channel(channel_id="lobby", seat="C", display_name="C")
    await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")

    await chat.user_send(channel_id="lobby", text="先处理这条", mode="chat", target_seats=["A"])
    await _wait_until(lambda: turn1_entered.exists())

    # 普通非主持同伴消息属于 L3，不打断当前轮次，结束后合并为单轮交付。
    await chat.contact_seat(channel_id="lobby", binding=b["binding"], to_seat="A", content="B的报告")
    await chat.contact_seat(channel_id="lobby", binding=c["binding"], to_seat="A", content="C的报告")
    turn1_go.write_text("1", encoding="utf-8")

    await _wait_until(
        lambda: any(
            "已一次性汇总两条消息" in m["content"]
            for m in chat.get_public_history(channel_id="lobby", limit=20)["messages"]
        )
    )
    records = [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert "合并到达的 2 条待处理消息" in records[1]["content"]
    assert "B的报告" in records[1]["content"] and "C的报告" in records[1]["content"]
    await launcher.shutdown()


async def test_codex_app_server_persistent_soft_interrupt_and_delegate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Codex app-server 常驻多轮同 PID、turn/interrupt 软中断、委派识别与模型缓存读取。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")
    (codex_home / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.3-codex",
                        "display_name": "GPT-5.3 Codex",
                        "visibility": "list",
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}],
                    },
                    {"slug": "internal-hidden", "display_name": "Hidden", "visibility": "hidden"},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    calls_log = tmp_path / "codex_rpc.jsonl"
    mock_codex = _write_mock_script(
        tmp_path / "mock_codex",
        f"""
        import json, os, sys
        args = sys.argv[1:]
        assert args == ["app-server"], f"unexpected args: {{args}}"
        pid = os.getpid()
        turn_no = 0
        active_turn_id = None
        def write(obj):
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
            sys.stdout.flush()
        def log(entry):
            with open({str(calls_log)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"pid": pid, **entry}}, ensure_ascii=False) + "\\n")
        for line in sys.stdin:
            if not line.strip():
                continue
            msg = json.loads(line)
            method = msg.get("method")
            rid = msg.get("id")
            params = msg.get("params") or {{}}
            if method == "initialize":
                log({{"event": "initialize"}})
                write({{"id": rid, "result": {{"userAgent": "mock"}}}})
            elif method == "initialized":
                continue
            elif method == "thread/start":
                log({{"event": "thread/start", "params": params}})
                write({{"id": rid, "result": {{"thread": {{"id": "thr-codex-1"}}}}}})
            elif method == "thread/resume":
                log({{"event": "thread/resume", "params": params}})
                write({{"id": rid, "result": {{"thread": {{"id": params["threadId"]}}}}}})
            elif method == "turn/interrupt":
                log({{"event": "turn/interrupt", "params": params}})
                write({{"id": rid, "result": {{}}}})
                if active_turn_id:
                    write({{"method": "turn/completed", "params": {{"threadId": "thr-codex-1", "turn": {{"id": active_turn_id, "status": "interrupted"}}}}}})
                    active_turn_id = None
            elif method == "turn/start":
                turn_no += 1
                tid = f"turn-{{turn_no}}"
                active_turn_id = tid
                text = params["input"][0]["text"]
                log({{"event": "turn/start", "turn": turn_no, "model": params.get("model"), "effort": params.get("effort")}})
                write({{"id": rid, "result": {{"turn": {{"id": tid, "status": "inProgress"}}}}}})
                write({{"method": "turn/started", "params": {{"threadId": "thr-codex-1", "turn": {{"id": tid, "status": "inProgress"}}}}}})
                if "SLEEP_TEST" in text:
                    continue
                if "FAILED_TURN" in text:
                    write({{"method": "item/completed", "params": {{"item": {{"type": "agentMessage", "text": "错误前的中间旁白"}}}}}})
                    write({{"method": "turn/completed", "params": {{"turn": {{"id": tid, "status": "failed", "error": {{"message": "模拟失败"}}}}}}}})
                    continue
                if "DELEGATE_TEST" in text:
                    write({{"method": "item/completed", "params": {{"threadId": "thr-codex-1", "turnId": tid, "item": {{"id": "i1", "type": "agentMessage", "text": "过渡旁白"}}}}}})
                    write({{"method": "item/started", "params": {{"threadId": "thr-codex-1", "turnId": tid, "item": {{"id": "i2", "type": "commandExecution", "command": "am contact B '查一下' --delegate"}}}}}})
                    write({{"method": "item/completed", "params": {{"threadId": "thr-codex-1", "turnId": tid, "item": {{"id": "i2", "type": "commandExecution", "command": "am contact B '查一下' --delegate", "aggregatedOutput": "ok"}}}}}})
                    write({{"method": "item/completed", "params": {{"threadId": "thr-codex-1", "turnId": tid, "item": {{"id": "i3", "type": "agentMessage", "text": "已委派给 B"}}}}}})
                    write({{"method": "turn/completed", "params": {{"threadId": "thr-codex-1", "turn": {{"id": tid, "status": "completed"}}}}}})
                    active_turn_id = None
                    continue
                reply = "Codex第一轮结论" if turn_no == 1 else ("Codex续轮结论" if turn_no == 2 else "Codex软停后继续")
                write({{"method": "item/completed", "params": {{"threadId": "thr-codex-1", "turnId": tid, "item": {{"id": "m0", "type": "agentMessage", "text": "正在查询…"}}}}}})
                write({{"method": "item/completed", "params": {{"threadId": "thr-codex-1", "turnId": tid, "item": {{"id": "c1", "type": "commandExecution", "command": "ls -la", "aggregatedOutput": "README.md"}}}}}})
                write({{"method": "item/completed", "params": {{"threadId": "thr-codex-1", "turnId": tid, "item": {{"id": "m1", "type": "agentMessage", "text": reply}}}}}})
                write({{"method": "thread/tokenUsage/updated", "params": {{"threadId": "thr-codex-1", "tokenUsage": {{"total": 18}}}}}})
                write({{"method": "turn/completed", "params": {{"threadId": "thr-codex-1", "turn": {{"id": tid, "status": "completed"}}}}}})
                active_turn_id = None
        """,
    )
    monkeypatch.setenv("AI_MEETING_CODEX_BIN", str(mock_codex))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))

    models = await launcher.list_models(tool="codex")
    model_ids = [m["id"] for m in models["models"]]
    assert "default" in model_ids and "gpt-5.4" in model_ids and "gpt-5.3-codex" in model_ids
    assert "internal-hidden" not in model_ids
    codex_53 = next(m for m in models["models"] if m["id"] == "gpt-5.3-codex")
    assert codex_53["efforts"] == ["low", "medium", "high"]
    assert codex_53["default_effort"] == "medium"

    preset = chat.save_cli_preset(name="Codex 5.4", tool="codex", model="gpt-5.4", effort="high")["preset"]
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id=preset["preset_id"], seat="A")
    assert spawned["display_name"] == "Codex (Codex 5.4)"

    await chat.user_send(channel_id="lobby", text="你好", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("Codex第一轮结论" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    await chat.user_send(channel_id="lobby", text="继续", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("Codex续轮结论" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )

    hist = chat.get_public_history(channel_id="lobby")["messages"]
    assert not any("正在查询…" in m["content"] for m in hist)

    # 委派检测
    await chat.user_send(channel_id="lobby", text="DELEGATE_TEST", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("暂缓父任务" in e["detail"] for e in launcher.read_logs(member_id=spawned["member_id"])["entries"])
    )

    # turn/interrupt 软中断后同 PID 继续
    await chat.user_send(channel_id="lobby", text="SLEEP_TEST", mode="chat", target_seats=["A"])
    await _wait_until(lambda: launcher._workers[spawned["member_id"]].running)
    assert launcher.stop_turn(member_id=spawned["member_id"])["requested"] is True
    await _wait_until(lambda: not launcher._workers[spawned["member_id"]].running)

    await chat.user_send(channel_id="lobby", text="AFTER_INT", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any("Codex软停后继续" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )

    events = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    pids = {e["pid"] for e in events}
    assert len(pids) == 1
    assert any(e["event"] == "turn/interrupt" for e in events)
    turn_starts = [e for e in events if e["event"] == "turn/start"]
    assert turn_starts[0]["model"] == "gpt-5.4"
    assert turn_starts[0]["effort"] == "high"

    logs = launcher.read_logs(member_id=spawned["member_id"])
    assert logs["resume_command"] == "codex resume thr-codex-1"
    await chat.user_send(channel_id="lobby", text="FAILED_TURN", mode="qa", target_seats=["A"])
    worker = launcher._workers[spawned["member_id"]]
    await _wait_until(lambda: not worker.running and "模拟失败" in worker.last_error)
    assert not any("错误前的中间旁白" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    await launcher.shutdown()


async def test_kiro_acp_session_permission_and_soft_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    acp_log = tmp_path / "kiro_acp.jsonl"
    mock_kiro = _write_mock_script(
        tmp_path / "mock_kiro",
        f"""
        import json, os, sys, threading
        args = sys.argv[1:]
        assert args == ["acp"], f"unexpected args: {{args}}"
        pid = os.getpid()
        active_prompt_id = None
        lock = threading.Lock()
        def write(obj):
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
            sys.stdout.flush()
        def log(entry):
            with open({str(acp_log)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"pid": pid, **entry}}, ensure_ascii=False) + "\\n")
        for line in sys.stdin:
            msg = json.loads(line)
            method = msg.get("method")
            rid = msg.get("id")
            params = msg.get("params") or {{}}
            if method == "initialize":
                log({{"event": "init"}})
                write({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1, "agentCapabilities": {{"loadSession": True}}}}}})
            elif method == "session/new":
                write({{"jsonrpc": "2.0", "id": rid, "result": {{
                    "sessionId": "kiro-sess-1",
                    "configOptions": [
                        {{"id": "model", "name": "Model", "type": "select", "currentValue": "auto", "options": [
                            {{"value": "claude-sonnet-4", "name": "Claude Sonnet 4"}},
                            {{"value": "deepseek-coder", "name": "DeepSeek Coder"}}
                        ]}},
                        {{"id": "effortLevel", "category": "thought_level", "type": "select", "currentValue": "medium", "options": [
                            {{"value": "low", "name": "Low"}},
                            {{"value": "medium", "name": "Medium"}},
                            {{"value": "high", "name": "High"}}
                        ]}}
                    ]
                }}}})
            elif method == "session/set_config_option":
                log({{"event": "set_config_option", "params": params}})
                write({{"jsonrpc": "2.0", "id": rid, "result": {{"configOptions": [
                    {{"id": "effortLevel", "category": "thought_level", "type": "select", "currentValue": "medium", "options": [
                        {{"value": "low", "name": "Low"}},
                        {{"value": "medium", "name": "Medium"}},
                        {{"value": "high", "name": "High"}}
                    ]}}
                ]}}}})
            elif method == "session/cancel":
                log({{"event": "cancel"}})
                with lock:
                    if active_prompt_id is not None:
                        write({{"jsonrpc": "2.0", "id": active_prompt_id, "result": {{"stopReason": "cancelled"}}}})
                        active_prompt_id = None
            elif method == "session/prompt":
                text = params["prompt"][0]["text"]
                if "SLEEP_TEST" in text:
                    with lock:
                        active_prompt_id = rid
                    continue
                if "PERM_TEST" in text:
                    write({{"jsonrpc": "2.0", "id": 9001, "method": "session/request_permission", "params": {{
                        "sessionId": "kiro-sess-1",
                        "options": [
                            {{"optionId": "deny", "kind": "reject_once"}},
                            {{"optionId": "allow_once", "kind": "allow_once"}},
                            {{"optionId": "allow_all", "kind": "allow_always"}}
                        ]
                    }}}})
                    perm_resp = json.loads(sys.stdin.readline())
                    log({{"event": "perm_resp", "resp": perm_resp}})
                    write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "kiro-sess-1", "update": {{
                        "sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "先看看…"}}
                    }}}}}})
                    write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "kiro-sess-1", "update": {{
                        "sessionUpdate": "tool_call", "toolCallId": "tc1", "title": "run", "kind": "execute", "status": "in_progress",
                        "rawInput": {{"command": "am contact B '协助' --delegate"}}
                    }}}}}})
                    write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "kiro-sess-1", "update": {{
                        "sessionUpdate": "tool_call_update", "toolCallId": "tc1", "status": "completed", "rawOutput": "done"
                    }}}}}})
                    write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "kiro-sess-1", "update": {{
                        "sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "Kiro已委派"}}
                    }}}}}})
                    write({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn"}}}})
                else:
                    log({{"event": "prompt", "text": text}})
                    write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "kiro-sess-1", "update": {{
                        "sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "Kiro软停后正常回复"}}
                    }}}}}})
                    write({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn"}}}})
        """,
    )
    monkeypatch.setenv("AI_MEETING_KIRO_BIN", str(mock_kiro))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))

    models = await launcher.list_models(tool="kiro")
    assert [m["id"] for m in models["models"]] == ["default", "claude-sonnet-4", "deepseek-coder"]
    assert models["models"][1]["efforts"] == ["low", "medium", "high"]

    preset = chat.save_cli_preset(name="Kiro Sonnet", tool="kiro", model="claude-sonnet-4", effort="high")["preset"]
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id=preset["preset_id"], seat="A")

    await chat.user_send(channel_id="lobby", text="PERM_TEST", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("暂缓父任务" in e["detail"] for e in launcher.read_logs(member_id=spawned["member_id"])["entries"])
    )

    await chat.user_send(channel_id="lobby", text="SLEEP_TEST", mode="chat", target_seats=["A"])
    await _wait_until(lambda: launcher._workers[spawned["member_id"]].running)
    assert launcher.stop_turn(member_id=spawned["member_id"])["requested"] is True
    await _wait_until(lambda: not launcher._workers[spawned["member_id"]].running)

    await chat.user_send(channel_id="lobby", text="FOLLOWUP", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any("Kiro软停后正常回复" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )

    events = [json.loads(line) for line in acp_log.read_text(encoding="utf-8").splitlines()]
    set_cfgs = [e["params"] for e in events if e["event"] == "set_config_option"]
    assert {"sessionId": "kiro-sess-1", "configId": "model", "value": "claude-sonnet-4"} in set_cfgs
    assert {"sessionId": "kiro-sess-1", "configId": "effortLevel", "value": "high"} in set_cfgs
    perm = next(e for e in events if e["event"] == "perm_resp")
    assert perm["resp"]["result"]["outcome"] == {"outcome": "selected", "optionId": "allow_all"}
    cancel_ev = next(e for e in events if e["event"] == "cancel")
    followup_ev = next(e for e in events if e["event"] == "prompt")
    assert cancel_ev["pid"] == followup_ev["pid"]

    logs = launcher.read_logs(member_id=spawned["member_id"])
    assert logs["resume_command"] == "kiro-cli chat --resume-id kiro-sess-1"
    await launcher.shutdown()


async def test_trae_acp_serve_and_models_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    trae_log = tmp_path / "trae_acp.jsonl"
    mock_trae = _write_mock_script(
        tmp_path / "mock_trae",
        f"""
        import json, os, sys
        args = sys.argv[1:]
        assert args == ["--permission-mode", "bypass_permissions", "--yolo", "acp", "serve"], f"unexpected args: {{args}}"
        assert os.getenv("RUST_LOG") == "error"
        pid = os.getpid()
        def write(obj):
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
            sys.stdout.flush()
        def log(entry):
            with open({str(trae_log)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"pid": pid, **entry}}, ensure_ascii=False) + "\\n")
        turn = 0
        for line in sys.stdin:
            msg = json.loads(line)
            method = msg.get("method")
            rid = msg.get("id")
            params = msg.get("params") or {{}}
            if method == "initialize":
                write({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1, "agentCapabilities": {{"loadSession": True}}}}}})
            elif method == "session/new":
                write({{"jsonrpc": "2.0", "id": rid, "result": {{
                    "sessionId": "trae-sess-9",
                    "models": {{"currentModelId": "trae-default", "availableModels": [
                        {{"modelId": "trae-pro", "name": "TRAE Pro"}},
                        {{"modelId": "trae-lite", "name": "TRAE Lite"}}
                    ]}}
                }}}})
            elif method == "session/set_config_option":
                write({{"jsonrpc": "2.0", "id": rid, "error": {{"code": -32601, "message": "not supported"}}}})
            elif method == "session/set_model":
                log({{"event": "set_model", "params": params}})
                write({{"jsonrpc": "2.0", "id": rid, "result": {{}}}})
            elif method == "session/prompt":
                turn += 1
                log({{"event": "prompt", "turn": turn}})
                text = "TRAE第一轮" if turn == 1 else "TRAE第二轮"
                write({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "trae-sess-9", "update": {{
                    "sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": text}}
                }}}}}})
                write({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn"}}}})
        """,
    )
    monkeypatch.setenv("AI_MEETING_TRAE_BIN", str(mock_trae))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))

    probe = launcher.list_tools()["trae"]
    assert probe["available"] is True
    assert "install_v2.sh" in probe["hint"]

    models = await launcher.list_models(tool="trae")
    assert [m["id"] for m in models["models"]] == ["default", "trae-pro", "trae-lite"]

    preset = chat.save_cli_preset(name="TRAE Pro", tool="trae", model="trae-pro")["preset"]
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id=preset["preset_id"], seat="A")

    await chat.user_send(channel_id="lobby", text="第一句", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("TRAE第一轮" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    await chat.user_send(channel_id="lobby", text="第二句", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("TRAE第二轮" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )

    events = [json.loads(line) for line in trae_log.read_text(encoding="utf-8").splitlines()]
    set_model = next(e for e in events if e["event"] == "set_model")
    assert set_model["params"] == {"sessionId": "trae-sess-9", "modelId": "trae-pro"}
    prompts = [e for e in events if e["event"] == "prompt"]
    assert len(prompts) == 2
    assert prompts[0]["pid"] == prompts[1]["pid"]

    logs = launcher.read_logs(member_id=spawned["member_id"])
    assert logs["resume_command"] == "traecli --resume trae-sess-9"
    await launcher.shutdown()


def test_build_runtime_env_inherits_reachable_system_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    from ai_meeting.launcher.adapters import build_runtime_env, extract_acp_models

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "AI_MEETING_DISABLE_SYSTEM_PROXY"):
        monkeypatch.delenv(key, raising=False)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        monkeypatch.setattr(
            "urllib.request.getproxies",
            lambda: {"http": f"http://127.0.0.1:{port}", "https": f"http://127.0.0.1:{port}", "no": "corp.example.test"},
        )
        env = build_runtime_env()
        assert env["HTTP_PROXY"] == f"http://127.0.0.1:{port}"
        assert env["HTTPS_PROXY"] == f"http://127.0.0.1:{port}"
        assert env["NODE_USE_ENV_PROXY"] == "1"
        no_proxy_set = {item.strip() for item in env["NO_PROXY"].split(",") if item.strip()}
        assert {
            "localhost",
            "127.0.0.1",
            "::1",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            ".local",
            "corp.example.test",
        }.issubset(no_proxy_set)

    models, current, config_id = extract_acp_models(
        {
            "configOptions": [
                {
                    "id": "model",
                    "category": "model",
                    "currentValue": "Auto",
                    "options": [
                        {"value": "Auto", "name": "Auto"},
                        {"value": "DeepSeek-V4.1-Flash-1214", "name": "DeepSeek-V4.1-Flash-1214"},
                        {"value": "Seed-2.2-Turbo", "name": "Seed-2.2-Turbo"},
                    ],
                }
            ],
            "models": {
                "currentModelId": "auto",
                "availableModels": [
                    {"modelId": "deepseek-v4.1-flash-1214/low", "name": "DS low"},
                    {"modelId": "deepseek-v4.1-flash-1214/high", "name": "DS high"},
                    {"modelId": "deepseek-v4.1-flash-1214/max/xhigh", "name": "DS xhigh"},
                    {"modelId": "doubao-seed-2.2-turbo/low", "name": "Seed low"},
                    {"modelId": "doubao-seed-2.2-turbo/high", "name": "Seed high"},
                ],
            },
        }
    )
    assert config_id == "model" and current == "Auto"
    assert [m["id"] for m in models] == ["Auto", "DeepSeek-V4.1-Flash-1214", "Seed-2.2-Turbo"]
    assert models[1]["efforts"] == ["low", "high", "xhigh"]
    assert models[2]["efforts"] == ["low", "high"]


async def test_agy_strips_legacy_effort_suffix_and_sets_acp_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证旧 agy 预设模型带 -medium 后缀且显式指定 effort 时会拆分并通过 ACP set_config_option 下发。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_log = tmp_path / "agy_cfg.json"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_agy_effort",
        session_id="conv-eff",
        handler_body=f"""
            import pathlib
            pathlib.Path({str(cfg_log)!r}).write_text(json.dumps(state["config"]), encoding="utf-8")
            send_text("ok")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    preset = chat.save_cli_preset(name="Neon Custom", tool="agy", model="gemini-4-neon-medium", effort="low")["preset"]
    await launcher.spawn_seat(channel_id="lobby", preset_id=preset["preset_id"], seat="A")
    await chat.user_send(channel_id="lobby", text="hi", mode="qa", target_seats=["A"])
    await _wait_until(lambda: cfg_log.exists())
    cfgs = json.loads(cfg_log.read_text(encoding="utf-8"))
    assert {"sessionId": "conv-eff", "configId": "model", "value": "gemini-4-neon"} in cfgs
    assert {"sessionId": "conv-eff", "configId": "thought_level", "value": "low"} in cfgs
    await launcher.shutdown()


async def test_models_cache_background_prefetch_and_manual_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, chat, launcher = _make_env(tmp_path)
    counts = {"agy": 0, "codex": 0}

    def _make_fake_adapter(tool_name: str, ver: list[int]):
        class _FakeAdapter:
            tool = tool_name

            def probe(self):
                return {"tool": tool_name, "label": tool_name, "binary": tool_name, "available": True, "path": f"/bin/{tool_name}", "hint": ""}

            async def list_models(self):
                counts[tool_name] += 1
                return [{"id": f"{tool_name}-m{ver[0]}", "label": f"{tool_name} M{ver[0]}"}]

        return _FakeAdapter()

    ver = [1]
    launcher.adapters = {
        "agy": _make_fake_adapter("agy", ver),
        "codex": _make_fake_adapter("codex", ver),
    }

    launcher.start_background_tasks()
    await _wait_until(lambda: launcher._models_updated_at > 0 and set(launcher._models_cache.keys()) == {"agy", "codex"})
    assert counts == {"agy": 1, "codex": 1}

    cached = await launcher.list_models(tool="agy")
    assert cached["models"] == [{"id": "agy-m1", "label": "agy M1"}]
    assert counts == {"agy": 1, "codex": 1}

    st = launcher.enrich_status(chat.get_public_status("lobby", desktop=True))
    assert st["cli_models_updated_at"] > 0
    assert st["cli_models_cache"]["codex"] == [{"id": "codex-m1", "label": "codex M1"}]

    restarted = LauncherManager(chat=chat, config=cfg)
    assert restarted._models_cache["agy"] == [{"id": "agy-m1", "label": "agy M1"}]
    assert restarted._models_updated_at > 0

    ver[0] = 2
    refreshed = await launcher.list_models(tool="", refresh=True)
    assert counts == {"agy": 2, "codex": 2}
    assert refreshed["models_by_tool"]["agy"] == [{"id": "agy-m2", "label": "agy M2"}]
    assert refreshed["models_by_tool"]["codex"] == [{"id": "codex-m2", "label": "codex M2"}]

    await launcher.shutdown()


def test_proxy_config_persistence_and_per_tool_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_meeting.launcher.adapters import build_runtime_env

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy", "AI_MEETING_DISABLE_SYSTEM_PROXY"):
        monkeypatch.delenv(key, raising=False)

    cfg, chat, launcher = _make_env(tmp_path)
    with pytest.raises(MeetingError):
        launcher.set_proxy_config(mode="custom", url="")

    saved = launcher.set_proxy_config(
        mode="custom",
        url="http://127.0.0.1:7890",
        no_proxy="*.internal.example, git.corp.test\n*.local.test",
        tools=["agy", "codex", "kiro"],
    )["proxy_config"]
    assert saved["mode"] == "custom"
    assert saved["no_proxy"] == ".internal.example, git.corp.test, .local.test"
    assert saved["tools"] == ["agy", "codex", "kiro"]

    env_kiro = build_runtime_env(proxy_config=saved, tool="kiro")
    assert env_kiro["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env_kiro["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert ".internal.example" in env_kiro["NO_PROXY"]
    assert "git.corp.test" in env_kiro["NO_PROXY"]
    assert ".local.test" in env_kiro["NO_PROXY"]

    env_trae = build_runtime_env(proxy_config=saved, tool="trae")
    assert "HTTP_PROXY" not in env_trae and "HTTPS_PROXY" not in env_trae

    restarted = LauncherManager(chat=chat, config=cfg)
    assert restarted.get_proxy_config() == saved
    assert restarted.adapters["kiro"].proxy_config == saved

    st = restarted.enrich_status(chat.get_public_status("lobby", desktop=True))
    assert st["cli_proxy_config"] == saved
    assert "detected_system_proxy" in st

    off_cfg = restarted.set_proxy_config(mode="off")["proxy_config"]
    env_off = build_runtime_env(proxy_config=off_cfg, tool="agy")
    assert "HTTP_PROXY" not in env_off and "HTTPS_PROXY" not in env_off


async def test_free_discussion_auto_sends_user_and_peer_ai_messages_and_supports_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEETING_FD_DEBOUNCE_SECONDS", "0.05")
    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_fd",
        session_id="conv-fd",
        handler_body="""
            if "发起讨论" in prompt and "我是 A" not in prompt:
                reply = "我是 A，已开场"
            elif "我是 A，已开场" in prompt:
                reply = "我是 B，接话补充"
            else:
                reply = "[SKIP]"
            send_text(reply)
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    await chat.set_free_discussion(channel_id="lobby", enabled=True, limit=10)
    a = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="B")

    await chat.user_send(channel_id="lobby", text="发起讨论", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any("我是 A，已开场" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    await _wait_until(
        lambda: any("我是 B，接话补充" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    await _wait_until(
        lambda: any("本轮选择静默跳过发送" in e["detail"] for e in launcher.read_logs(member_id=a["member_id"])["entries"])
    )

    msgs = chat.get_public_history(channel_id="lobby")["messages"]
    assert not any("[SKIP]" in m["content"] for m in msgs)
    await launcher.shutdown()


async def test_free_discussion_peer_debounce_batches_concurrent_broadcasts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEETING_FD_DEBOUNCE_SECONDS", "0.35")
    ws = tmp_path / "ws"
    ws.mkdir()
    seen = tmp_path / "fd_debounce_seen.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_fd_debounce",
        session_id="conv-deb",
        handler_body=f"""
            with open({str(seen)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"turn": state["turn"], "content": prompt}}, ensure_ascii=False) + "\\n")
            send_text("[SKIP]")
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    await chat.set_free_discussion(channel_id="lobby", enabled=True, limit=10)
    b = await chat.join_channel(channel_id="lobby", seat="B", display_name="B")
    c = await chat.join_channel(channel_id="lobby", seat="C", display_name="C")
    await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await asyncio.sleep(0.1)

    await chat.submit_reply(channel_id="lobby", binding=b["binding"], content="B的观点")
    await asyncio.sleep(0.05)
    await chat.submit_reply(channel_id="lobby", binding=c["binding"], content="C的补充")

    await _wait_until(lambda: seen.exists(), timeout=5.0)
    await asyncio.sleep(0.2)
    records = [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert "合并到达的 2 条待处理消息" in records[0]["content"]
    assert "B的观点" in records[0]["content"] and "C的补充" in records[0]["content"]
    await launcher.shutdown()


async def test_free_discussion_convergence_triggers_host_final_wrapup_without_rebroadcast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEETING_FD_DEBOUNCE_SECONDS", "0.05")
    monkeypatch.setenv("AI_MEETING_FD_WRAPUP_IDLE_SECONDS", "0.15")
    monkeypatch.setenv("AI_MEETING_FD_MONITOR_INTERVAL", "0.1")
    ws = tmp_path / "ws"
    ws.mkdir()
    b_turns = tmp_path / "b_turns.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_fd_wrapup",
        session_id="conv-wrap",
        setup_body='state["seat_hint"] = ""',
        handler_body=f"""
            if "你是 A 席" in prompt or "席位 A（" in prompt or "主持 A 席" in prompt:
                state["seat_hint"] = "A"
            elif "你是 B 席" in prompt or "席位 B（" in prompt:
                state["seat_hint"] = "B"
            if state["seat_hint"] == "B":
                with open({str(b_turns)!r}, "a", encoding="utf-8") as f:
                    f.write(json.dumps({{"prompt": prompt[:80]}}, ensure_ascii=False) + "\\n")
            if "自由讨论已全员静默收敛" in prompt:
                reply = "【最终总结】综合 B 的最新勘误，最终结论如下。"
            elif state["seat_hint"] == "A" and "发起测试" in prompt:
                reply = "A 先开场"
            elif state["seat_hint"] == "B" and "A 先开场" in prompt:
                reply = "B 补充一条勘误"
            else:
                reply = "[SKIP]"
            send_text(reply)
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    await chat.set_free_discussion(channel_id="lobby", enabled=True, limit=10)
    await chat.set_channel_host(channel_id="lobby", seat="A")
    a = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="B")
    launcher.start_background_tasks()

    await chat.user_send(channel_id="lobby", text="发起测试", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any(
            "【最终总结】综合 B 的最新勘误" in m["content"]
            for m in chat.get_public_history(channel_id="lobby")["messages"]
        ),
        timeout=8.0,
    )
    b_count_after_wrapup = len(b_turns.read_text(encoding="utf-8").splitlines())
    await asyncio.sleep(0.5)
    assert len(b_turns.read_text(encoding="utf-8").splitlines()) == b_count_after_wrapup
    wrapups = [
        m
        for m in chat.get_public_history(channel_id="lobby")["messages"]
        if "【最终总结】综合 B 的最新勘误" in m["content"]
    ]
    assert len(wrapups) == 1
    assert any(
        "自动输出主持最终结论" in e["detail"]
        for e in launcher.read_logs(member_id=a["member_id"])["entries"]
    )
    with chat.db.read() as conn:
        row = conn.execute(
            "SELECT meta_json FROM chat_messages WHERE channel_id = 'lobby' AND seq = ?",
            (wrapups[0]["seq"],),
        ).fetchone()
        meta = json.loads(row["meta_json"])
        assert meta.get("free_discussion_wrapup") is True
        assert not meta.get("pending")
    await launcher.shutdown()


async def test_worker_sentinel_l1_cancel_thread_dissolve_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L1 哨兵：cancel_thread、dissolve、remove 都能立即软中断运行中的轮次。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    started = tmp_path / "l1_started.jsonl"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_l1",
        session_id="conv-l1",
        handler_body=f"""
            with open({str(started)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"turn": state["turn"]}}) + "\\n")
            # 保持挂起，等待 L1 中断信号
            continue
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    a = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")

    # 1) cancel_thread 联动中止任务
    sent = await chat.user_send(channel_id="lobby", text="长耗时任务", mode="qa", target_seats=["A"])
    thread_id = sent["thread"]["thread_id"]
    await _wait_until(lambda: started.exists() and launcher._workers[a["member_id"]].running)
    await chat.cancel_thread(thread_id=thread_id)
    launcher.interrupt_thread(thread_id)
    await _wait_until(lambda: not launcher._workers[a["member_id"]].running)
    assert any("任务已取消" in e["detail"] for e in launcher.read_logs(member_id=a["member_id"])["entries"])

    # 2) dissolve 立即中断并离席退出
    await chat.user_send(channel_id="lobby", text="再挂起", mode="chat", target_seats=["A"])
    await _wait_until(lambda: launcher._workers[a["member_id"]].running)
    await chat.dissolve_channel(channel_id="lobby")
    await _wait_until(lambda: a["member_id"] not in launcher._workers)
    assert not any(m["seat"] == "A" for m in chat.get_public_status("lobby")["online_members"])

    # 3) remove 立即中断并退出（先解除解散后重拉）
    b = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="B")
    await chat.user_send(channel_id="lobby", text="B挂起", mode="chat", target_seats=["B"])
    await _wait_until(lambda: launcher._workers[b["member_id"]].running)
    await chat.remove_member(channel_id="lobby", seat="B")
    await _wait_until(lambda: b["member_id"] not in launcher._workers)
    assert any("移出" in e["detail"] for e in launcher.read_logs(member_id=b["member_id"])["entries"])
    await launcher.shutdown()


async def test_worker_sentinel_l3_peer_broadcast_does_not_interrupt_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L3 不打断：执行 TASK 期间的自由讨论同伴广播不应触发软中断。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    entered = tmp_path / "l3_entered.flag"
    go = tmp_path / "l3_go.flag"
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_l3",
        session_id="conv-l3",
        handler_body=f"""
            import pathlib, time
            if state["turn"] == 1:
                pathlib.Path({str(entered)!r}).write_text("1", encoding="utf-8")
                while not pathlib.Path({str(go)!r}).exists():
                    time.sleep(0.05)
                send_text("任务正常完成")
                finish(rid)
            else:
                # 若因交付前有未确认的同伴广播而触发补交，则直接输出任务结论。
                send_text("补交任务正常完成" if "仍有未交卷任务" in prompt else "[SKIP]")
                finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    await chat.set_free_discussion(channel_id="lobby", enabled=True, limit=10)
    b = await chat.join_channel(channel_id="lobby", seat="B", display_name="B")
    a = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")

    sent = await chat.user_send(channel_id="lobby", text="执行重要任务", mode="qa", target_seats=["A"])
    thread_id = sent["thread"]["thread_id"]
    await _wait_until(lambda: entered.exists())
    # B 在自由讨论中广播一条普通发言，不应打断 A 的任务。
    await chat.submit_reply(channel_id="lobby", binding=b["binding"], content="顺便聊一句")
    await asyncio.sleep(0.25)
    assert launcher._workers[a["member_id"]].running is True
    assert not any("触发软中断" in e["detail"] for e in launcher.read_logs(member_id=a["member_id"])["entries"])

    go.write_text("1", encoding="utf-8")
    await _wait_until(
        lambda: any(
            m["type"] in ("OPINION", "RESULT") and m["thread_id"] == thread_id and "任务正常完成" in m["content"]
            for m in chat.get_public_history(channel_id="lobby")["messages"]
        )
    )
    await launcher.shutdown()


async def test_host_spawn_presets_tags_switch_and_dismiss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证主持拉起全链路：预设过滤、默认开启开关、非主持拦截、标签、防顶替、解散边界。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _make_agy_acp_mock(tmp_path / "mock_agy", handler_body="send_text('ok')\nfinish(rid)")
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))
    monkeypatch.setenv("AI_MEETING_CODEX_BIN", str(tmp_path / "nonexistent_codex"))
    monkeypatch.setenv("AI_MEETING_KIRO_BIN", str(tmp_path / "nonexistent_kiro"))
    monkeypatch.setenv("AI_MEETING_TRAE_BIN", str(tmp_path / "nonexistent_trae"))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    # 屏蔽 PATH 中可能已安装的真实 codex/kiro/trae
    monkeypatch.setattr(launcher.adapters["codex"], "probe", lambda: {"tool": "codex", "available": False, "binary": "codex", "hint": ""})
    monkeypatch.setattr(launcher.adapters["kiro"], "probe", lambda: {"tool": "kiro", "available": False, "binary": "kiro-cli", "hint": ""})
    monkeypatch.setattr(launcher.adapters["trae"], "probe", lambda: {"tool": "trae", "available": False, "binary": "traecli", "hint": ""})

    avail = launcher.list_available_presets()
    assert avail["presets"] and all(p["tool"] == "agy" for p in avail["presets"])

    host = await chat.join_channel(channel_id="lobby", seat="A", display_name="HostIDE")
    peer = await chat.join_channel(channel_id="lobby", seat="B", display_name="PeerIDE")
    await chat.set_channel_host(channel_id="lobby", seat="A")

    # 非主持人禁止拉起
    with pytest.raises(MeetingError, match="仅当前频道主持人"):
        await launcher.spawn_seat(channel_id="lobby", preset_id="Hydrogen", binding=peer["binding"])

    # 主持人按预设名拉起并打标签
    spawned = await launcher.spawn_seat(
        channel_id="lobby",
        preset_id="Hydrogen",
        binding=host["binding"],
        tags=["前端", "排查"],
    )
    assert spawned["seat"] == "C"
    assert spawned["spawned_by"] == "A"
    assert spawned["tags"] == ["前端", "排查"]
    st = chat.get_public_status("lobby")
    c_member = next(m for m in st["online_members"] if m["seat"] == "C")
    assert c_member["spawned_by"] == "A"
    assert "前端" in c_member["tags"] and "排查" in c_member["tags"]
    assert any("主持 A 席拉起了 C 席" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])

    # 禁止顶替已有在线席位
    with pytest.raises(MeetingError, match="已有在线成员"):
        await launcher.spawn_seat(channel_id="lobby", preset_id="Hydrogen", seat="B", binding=host["binding"])

    # 关闭开关后拦截主持拉起
    chat.set_allow_host_spawn(channel_id="lobby", enabled=False)
    assert chat.get_public_status("lobby")["allow_host_spawn"] is False
    with pytest.raises(MeetingError, match="已关闭「允许主持自动拉起」"):
        await launcher.spawn_seat(channel_id="lobby", preset_id="Hydrogen", binding=host["binding"])
    chat.set_allow_host_spawn(channel_id="lobby", enabled=True)

    # 用户手动拉起的托管席位 D，主持禁止解散
    user_d = await launcher.spawn_seat(channel_id="lobby", preset_id="Hydrogen", seat="D")
    with pytest.raises(MeetingError, match="仅可解散由主持人拉起"):
        await launcher.dismiss_seat(channel_id="lobby", seat="B", binding=host["binding"])
    with pytest.raises(MeetingError, match="仅可解散由主持人拉起"):
        await launcher.dismiss_seat(channel_id="lobby", seat=user_d["seat"], binding=host["binding"])

    # 主持可正常解散自己拉起的临时席位 C（且不进黑名单）
    dismissed = await launcher.dismiss_seat(channel_id="lobby", seat="C", binding=host["binding"])
    assert dismissed["seat"] == "C"
    assert not any(m["seat"] == "C" for m in chat.get_public_status("lobby")["online_members"])
    assert not chat.get_public_status("lobby", desktop=True)["removed_seats"]
    assert any("已解散临时协助席位 C" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])

    await launcher.shutdown()


async def test_host_interrupt_seat_and_manual_stop_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证主持/用户 am interrupt <seat> 权限校验、非托管席位拒绝与手动停止后不重跑任务。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_int",
        session_id="conv-int",
        handler_body="""
            if "NEW_MESSAGE" in prompt:
                send_text("独立消息已处理")
                finish(rid)
            continue
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    host = await chat.join_channel(channel_id="lobby", seat="A", display_name="HostIDE")
    peer = await chat.join_channel(channel_id="lobby", seat="B", display_name="PeerIDE")
    await chat.set_channel_host(channel_id="lobby", seat="A")
    c = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="C")

    # 非主持人禁止中断
    with pytest.raises(MeetingError, match="仅当前频道主持人"):
        await launcher.interrupt_seat(channel_id="lobby", seat="C", binding=peer["binding"])

    # 非托管席位拒绝中断
    with pytest.raises(MeetingError, match="不是本机托管 CLI 成员"):
        await launcher.interrupt_seat(channel_id="lobby", seat="B", binding=host["binding"])

    # 派发任务给 C，运行中由主持中断
    original = await chat.user_send(channel_id="lobby", text="停不下来的任务", mode="qa", target_seats=["C"])
    await _wait_until(lambda: launcher._workers[c["member_id"]].running)
    res = await launcher.interrupt_seat(channel_id="lobby", seat="C", binding=host["binding"])
    assert res["requested"] is True and res["stopped"] is False
    await _wait_until(lambda: not launcher._workers[c["member_id"]].running)
    assert any("主持 A 席已请求停止 C 席" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    assert any("已手动停止，等待新指示" in e["detail"] for e in launcher.read_logs(member_id=c["member_id"])["entries"])
    # 稍等片刻确认不会自动重新领取同一任务
    await asyncio.sleep(0.25)
    assert launcher._workers[c["member_id"]].running is False

    # 不先取消旧线程，验证下一条普通消息不会变成旧任务的交卷。
    await chat.user_send(channel_id="lobby", text="NEW_MESSAGE", mode="chat", target_seats=["C"])
    await _wait_until(lambda: any(
        m["content"] == "独立消息已处理" and m["thread_id"] is None
        for m in chat.get_public_history(channel_id="lobby")["messages"]
    ))
    assert not launcher._workers[c["member_id"]]._read_session()["tasks"]
    assert any(t["thread_id"] == original["thread"]["thread_id"]
               for t in chat.get_public_status("lobby")["active_threads"])
    await chat.cancel_thread(thread_id=original["thread"]["thread_id"])
    await launcher.shutdown()


def test_record_shell_command_boundaries_and_resolve_binary_skips_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 shell 命令解析防误判，以及 resolve_binary 不触发系统代理探测。"""
    from ai_meeting.launcher import adapters, proxy, runtime

    r1 = adapters.TurnResult()
    adapters._record_shell_command(r1, 'rg "am leave" backend/')
    adapters._record_shell_command(r1, 'echo "不要调用 am leave"')
    adapters._record_shell_command(r1, 'rg "am --delegate" tests/')
    adapters._record_shell_command(r1, "echo '示例：foo; am leave && exit'")
    adapters._record_shell_command(r1, "echo '示例; am contact B hello --delegate'")
    assert r1.left is False and r1.delegated is False

    r2 = adapters.TurnResult()
    adapters._record_shell_command(r2, "am send 'bye' && am leave")
    adapters._record_shell_command(r2, "am -s s1 contact B '核查' --delegate")
    assert r2.left is True and r2.delegated is True

    r3 = adapters.TurnResult()
    adapters._record_shell_command(r3, "/bin/zsh -lc 'am --session abc leave'")
    assert r3.left

    r4 = adapters.TurnResult()
    adapters._record_shell_command(r4, "am --session=abc leave")
    assert r4.left is True

    r5 = adapters.TurnResult()
    adapters._record_shell_command(r5, "am --channel=lobby --session=s1 contact B '核查' --delegate")
    assert r5.delegated is True

    r6 = adapters.TurnResult()
    adapters._record_shell_command(r6, "/bin/zsh -l -c 'am leave'")
    assert r6.left is True

    r7 = adapters.TurnResult()
    adapters._record_shell_command(r7, "bash -e -c \"am contact B '核查' --delegate\"")
    assert r7.delegated is True

    called = False

    def _fail_proxy(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("resolve_binary 不应触发代理探测")

    monkeypatch.setattr(runtime, "_build_proxy_env", _fail_proxy)
    monkeypatch.setattr(proxy, "detect_system_proxy_url", _fail_proxy)
    assert adapters.resolve_binary("python3") is not None
    assert called is False


async def test_spawn_seat_rejects_invalid_tags_without_leaving_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 spawn_seat 传入非法标签时提前失败，不在频道残留僵尸在线席位。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _make_agy_acp_mock(tmp_path / "mock_bad_tags", session_id="conv-bad", handler_body="continue")
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))

    with pytest.raises(MeetingError):
        await launcher.spawn_seat(
            channel_id="lobby",
            preset_id="agy-hydrogen-high",
            seat="A",
            tags=["主要负责人", "执行主力"],  # 互斥职责标签
        )
    assert chat.get_public_status("lobby")["online_members"] == []
    assert launcher._workers == {}
    await launcher.shutdown()


async def test_worker_survives_send_turn_exception_and_processes_next_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 SeatWorker 在 send_turn 抛出异常时不崩溃、记录错误并继续处理后续消息。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _make_agy_acp_mock(
        tmp_path / "mock_recover",
        session_id="conv-rec",
        handler_body="""
            if "SECOND" in prompt:
                send_text("已恢复并回复")
                finish(rid)
                continue
            finish(rid)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    worker = launcher._workers[spawned["member_id"]]

    from ai_meeting.launcher.adapters import AcpPersistentSession

    orig_send_turn = AcpPersistentSession.send_turn
    failed_once = False

    async def _flaky_send_turn(self, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("模拟 CLI 瞬时崩溃")
        return await orig_send_turn(self, **kwargs)

    monkeypatch.setattr(AcpPersistentSession, "send_turn", _flaky_send_turn)

    await chat.user_send(channel_id="lobby", text="FIRST", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any("模拟 CLI 瞬时崩溃" in e["detail"] for e in launcher.read_logs(member_id=spawned["member_id"])["entries"])
    )
    assert worker.member_id in launcher._workers
    assert "模拟 CLI 瞬时崩溃" in worker.last_error

    await chat.user_send(channel_id="lobby", text="SECOND", mode="chat", target_seats=["A"])
    await _wait_until(
        lambda: any("已恢复并回复" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    await launcher.shutdown()


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_spawn_rolls_back_after_join(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure) -> None:
    monkeypatch.setenv("AI_MEETING_AGY_BIN", sys.executable)
    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(tmp_path))

    async def fail_tags(**kwargs):
        assert chat.get_online_member_by_seat(channel_id="lobby", seat="A")
        raise failure()

    monkeypatch.setattr(chat, "set_seat_tags", fail_tags)
    with pytest.raises(failure):
        await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A", tags=["主要负责人"])
    assert not chat.get_public_status("lobby")["online_members"]
    assert not launcher._workers
    await launcher.shutdown()


@pytest.mark.parametrize("tool", ["codex", "acp"])
async def test_cancel_session_start_reaps_process(tmp_path: Path, tool: str) -> None:
    from ai_meeting.launcher.adapters import AcpPersistentSession, CodexAppServerSession

    binary = str(_write_mock_script(tmp_path / "stalled", "import time; time.sleep(30)"))
    if tool == "codex":
        session = CodexAppServerSession(binary=binary, cwd=str(tmp_path), model="default")
    else:
        session = AcpPersistentSession(cmd=[binary], cwd=str(tmp_path), model="default", tool_label="mock")
    task = asyncio.create_task(session.start())
    try:
        await _wait_until(lambda: session._proc is not None)
        proc = session._proc
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proc.returncode is not None
        assert session._proc is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await session.close()


async def test_wrapup_redirect_preserves_next_cancel_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_meeting.launcher.adapters import AcpPersistentSession, TurnResult

    binary = _make_agy_acp_mock(tmp_path / "mock_wrap", handler_body="continue")
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(binary))
    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(tmp_path))
    events = []

    async def hold_turn(self, *, cancel_event, **kwargs):
        events.append(cancel_event)
        await asyncio.wait_for(cancel_event.wait(), 5)
        return TurnResult(cancelled=True)

    monkeypatch.setattr(AcpPersistentSession, "send_turn", hold_turn)
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    worker = launcher._workers[spawned["member_id"]]
    seq = chat.latest_channel_seq("lobby")
    monkeypatch.setattr(chat, "get_free_discussion_convergence_state", lambda **kw: {"eligible": True, "latest_seq": seq})
    wrap = asyncio.create_task(worker.run_wrapup_turn(latest_seq=seq))
    try:
        await _wait_until(lambda: len(events) == 1)
        await chat.user_send(channel_id="lobby", text="新指令", mode="chat", target_seats=["A"])
        await _wait_until(lambda: len(events) == 2)
        assert not await wrap
        assert events[0].is_set() and not events[1].is_set()
        assert worker.stop_turn() and events[1].is_set()
    finally:
        await launcher.shutdown()
        await asyncio.gather(wrap, return_exceptions=True)


@pytest.mark.parametrize("op", ["spawn", "dismiss", "interrupt"])
def test_host_commands_require_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str) -> None:
    from ai_meeting import cli

    monkeypatch.setenv("AI_MEETING_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AM_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(sys, "argv", ["am", op, "B"])
    with pytest.raises(ValueError, match="主持人操作需要入席会话"):
        cli.run()


async def test_acp_done_raw_input_overrides_active_title(tmp_path: Path) -> None:
    """验证 ACP tool_call ACTIVE 仅含占位 title 时，DONE 阶段的 rawInput 不被旧 title 覆盖。"""
    from ai_meeting.launcher.adapters import AcpPersistentSession

    binary = _make_agy_acp_mock(
        tmp_path / "mock_acp_cmd",
        session_id="conv-cmd",
        handler_body="""
            write({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "conv-cmd",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-1",
                        "title": "Bash",
                        "kind": "execute",
                        "status": "in_progress",
                    },
                },
            })
            write({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "conv-cmd",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-1",
                        "title": "Bash",
                        "kind": "execute",
                        "status": "completed",
                        "rawInput": {"command": "am contact B '核查' --delegate"},
                    },
                },
            })
            send_text("已委派")
            finish(rid)
        """,
    )
    session = AcpPersistentSession(cmd=[str(binary), "acp", "--dangerously-skip-permissions"], cwd=str(tmp_path), model="default", tool_label="mock")
    try:
        result = await session.send_turn(prompt="测试")
        assert result.status == "SUCCESS"
        assert result.delegated is True
    finally:
        await session.close()


async def test_prompt_compact_message_and_task_formatting(tmp_path: Path) -> None:
    """验证 MESSAGE/TASK 改为紧凑纯文本，去掉协议冗余壳并保留关键业务字段。"""
    from ai_meeting.launcher.adapters import BaseCliAdapter
    from ai_meeting.launcher.worker import SeatWorker

    _, chat, _ = _make_env(tmp_path)
    joined = await chat.join_channel(channel_id="lobby", seat="B", display_name="Codex")

    class _DummyAdapter(BaseCliAdapter):
        tool = "dummy"

        def probe(self):
            return {"available": True}

        def list_models(self):
            return []

        def resume_command(self, session_id: str) -> str:
            return ""

        async def open_session(self, **kwargs):
            raise NotImplementedError

    worker = SeatWorker(
        chat=chat,
        data_dir=tmp_path / "data",
        channel_id="lobby",
        seat="B",
        member_id=joined["member_id"],
        binding=joined["binding"],
        session="test-session",
        display_name="Codex",
        preset={"model": "mock-model", "effort": "high"},
        cwd=str(tmp_path),
        adapter=_DummyAdapter(),
    )

    msg = {
        "ok": True,
        "action": "MESSAGE",
        "channel_id": "lobby",
        "from": "USER",
        "seq": 113,
        "content": "你是谁",
        "thread_id": None,
        "type": "CHAT",
        "target_seats": ["A", "B"],
        "host_seat": "A",
        "redelivered": False,
        "free_discussion": True,
        "broadcast_left": 60,
        "hint": "",
    }
    p1 = worker._build_prompt(msg, first_turn=True)
    assert "[#113 USER -> @A,@B]\n你是谁" in p1
    assert "\"action\": \"MESSAGE\"" not in p1
    assert "free_discussion" not in p1
    assert "broadcast_left" not in p1

    special_msg = {
        "ok": True,
        "action": "MESSAGE",
        "channel_id": "lobby",
        "from": "C",
        "seq": 114,
        "content": "第一行\n第二行",
        "thread_id": "t-1",
        "type": "RESULT",
        "target_seats": [],
        "redelivered": True,
        "hint": "广播仅剩 2 条",
    }
    p2 = worker._build_prompt(special_msg, first_turn=False)
    assert "[#114 C | RESULT | thread=t-1 | 重投]\n第一行\n第二行" in p2
    assert "（提示：广播仅剩 2 条）" in p2

    p_batch = worker._build_prompt(msg, first_turn=False, extra_events=[special_msg])
    assert "合并到达的 2 条待处理消息" in p_batch
    assert "[#113 USER -> @A,@B]\n你是谁" in p_batch
    assert "[#114 C | RESULT | thread=t-1 | 重投]\n第一行\n第二行" in p_batch

    task_event = {
        "ok": True,
        "action": "TASK",
        "channel_id": "lobby",
        "thread_id": "th-9",
        "task_id": "tk-42",
        "redelivered": True,
        "kind": "REVIEW",
        "phase": "INDEPENDENT",
        "topic": "审查日志",
        "target_path": "backend/app.py",
        "host_seat": "A",
        "prompt": "请只读审查",
        "reply_type": "REVIEW_FINDING",
        "context": [
            {"seq": 10, "from": "USER", "seat": "", "type": "CHAT", "text": "背景说明"},
            {"seq": 11, "from": "C", "seat": "C", "type": "OPINION", "text": "初步想法"},
        ],
    }
    p_task = worker._build_prompt(task_event, first_turn=False)
    assert "\"action\": \"TASK\"" not in p_task
    assert "task_id=tk-42 | thread=th-9 | kind=REVIEW | phase=INDEPENDENT | host=A | reply_type=REVIEW_FINDING | 重投" in p_task
    assert "target_path: backend/app.py" in p_task
    assert "topic: 审查日志" in p_task
    assert "prompt:\n请只读审查" in p_task
    assert "- [#10 USER] 背景说明" in p_task
    assert "- [#11 C | OPINION] 初步想法" in p_task


async def test_prompt_roster_only_sent_on_change_or_reset(tmp_path: Path) -> None:
    """验证在线席位仅在首轮、变更或会话重置后附带。"""
    from ai_meeting.launcher.adapters import BaseCliAdapter
    from ai_meeting.launcher.worker import SeatWorker

    _, chat, _ = _make_env(tmp_path)
    joined_b = await chat.join_channel(channel_id="lobby", seat="B", display_name="Codex")

    class _DummyAdapter(BaseCliAdapter):
        tool = "dummy"

        def probe(self):
            return {"available": True}

        def list_models(self):
            return []

        def resume_command(self, session_id: str) -> str:
            return ""

        async def open_session(self, **kwargs):
            raise NotImplementedError

    worker = SeatWorker(
        chat=chat,
        data_dir=tmp_path / "data",
        channel_id="lobby",
        seat="B",
        member_id=joined_b["member_id"],
        binding=joined_b["binding"],
        session="test-session",
        display_name="Codex",
        preset={"model": "mock-model", "effort": "high"},
        cwd=str(tmp_path),
        adapter=_DummyAdapter(),
    )
    msg = {"action": "MESSAGE", "from": "USER", "seq": 1, "content": "hi", "type": "CHAT"}

    p1 = worker._build_prompt(msg, first_turn=True)
    assert "当前在线席位：" in p1
    assert "B: Codex" in p1

    # 席位未变化时不再重复附带
    p2 = worker._build_prompt(msg, first_turn=False)
    assert "当前在线席位：" not in p2

    # 新增席位后重新附带
    await chat.join_channel(channel_id="lobby", seat="C", display_name="Trae")
    p3 = worker._build_prompt(msg, first_turn=False)
    assert "当前在线席位：" in p3
    assert "C: Trae" in p3

    # 再次未变化则省略
    p4 = worker._build_prompt(msg, first_turn=False)
    assert "当前在线席位：" not in p4

    # 更换主持人后重新附带
    await chat.set_channel_host(channel_id="lobby", seat="C")
    p5 = worker._build_prompt(msg, first_turn=False)
    assert "当前在线席位：" in p5
    assert "C: Trae [主持]" in p5

    # switch_workspace 重置后重新附带
    new_ws = tmp_path / "new_ws"
    new_ws.mkdir()
    worker.stopped = True
    await worker.switch_workspace(str(new_ws))
    p6 = worker._build_prompt(msg, first_turn=False)
    assert "当前在线席位：" in p6

    # 模拟取消/异常重置 _last_sent_roster 后重新附带
    worker._last_sent_roster = ""
    p7 = worker._build_prompt(msg, first_turn=False)
    assert "当前在线席位：" in p7


def test_usage_normalization_and_kiro_fallback(tmp_path: Path) -> None:
    """验证各 CLI 消耗标准化口径及 Kiro 本地积分尾读降级。"""
    from ai_meeting.launcher.usage import normalize_turn_usage

    # Antigravity: inputTokens 是新增未缓存输入，总输入需加 cachedReadTokens
    agy, _ = normalize_turn_usage(
        "agy",
        {"inputTokens": 2369, "cachedReadTokens": 14631, "outputTokens": 47, "thoughtTokens": 43},
    )
    assert agy == {
        "input_tokens": 17000,
        "cached_input_tokens": 14631,
        "output_tokens": 47,
        "thought_tokens": 43,
    }

    # Codex: 取 last 单轮值，不取 total
    codex, _ = normalize_turn_usage(
        "codex",
        {
            "total": {"inputTokens": 35161, "cachedInputTokens": 29003, "outputTokens": 50},
            "last": {"inputTokens": 17675, "cachedInputTokens": 17483, "outputTokens": 8, "reasoningOutputTokens": 0},
        },
    )
    assert codex == {
        "input_tokens": 17675,
        "cached_input_tokens": 17483,
        "output_tokens": 8,
    }

    # TRAE: 无缓存字段时不写入 cached_input_tokens，避免误显示 0%缓存
    trae, _ = normalize_turn_usage(
        "trae",
        {"totalTokens": 24582, "inputTokens": 24479, "outputTokens": 103, "thoughtTokens": 48},
    )
    assert trae == {
        "input_tokens": 24479,
        "output_tokens": 103,
        "thought_tokens": 48,
    }
    assert "cached_input_tokens" not in trae

    # Kiro: 本地尾读 messages.jsonl 的 credits 与 contextUsage
    sess_dir = tmp_path / "sessions" / "group1" / "sess_abc-123"
    sess_dir.mkdir(parents=True)
    msg_file = sess_dir / "messages.jsonl"
    msg_file.write_text(
        "\n".join([
            json.dumps({"payload": {"type": "usage_summary", "promptTurnSummaries": [{"usage": 0.9577}]}}),
            json.dumps({"payload": {"type": "session_metadata", "key": "contextUsage", "value": {"usagePercentage": 1.312}}}),
            json.dumps({"payload": {"type": "usage_summary", "promptTurnSummaries": [{"usage": 0.13234}]}}),
            json.dumps({"payload": {"type": "session_metadata", "key": "contextUsage", "value": {"usagePercentage": 1.356}}}),
        ]) + "\n",
        encoding="utf-8",
    )
    kiro, resolved = normalize_turn_usage("kiro", {}, cli_session_id="abc-123", kiro_home=tmp_path)
    assert kiro == {"credits": 0.1323, "context_pct": 1.36}
    assert resolved == msg_file

    # 缺失会话文件时静默返回空字典
    missing, _ = normalize_turn_usage("kiro", {}, cli_session_id="non-existent", kiro_home=tmp_path)
    assert missing == {}


async def test_usage_accumulate_and_history_exposure(tmp_path: Path) -> None:
    """验证累计统计含 [SKIP]，且群聊/任务交卷仅向公开历史透出 usage。"""
    from ai_meeting.launcher.usage import accumulate_usage

    total: dict = {}
    accumulate_usage(total, {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50})
    accumulate_usage(total, {"input_tokens": 1200, "cached_input_tokens": 1000, "output_tokens": 10}, skipped=True)
    assert total == {
        "turns": 2,
        "skip_turns": 1,
        "input_tokens": 2200,
        "cached_input_tokens": 1800,
        "output_tokens": 60,
    }

    _, chat, _ = _make_env(tmp_path)
    member = await chat.join_channel(channel_id="lobby", seat="A", display_name="Codex")
    chat_usage = {"input_tokens": 17831, "cached_input_tokens": 17672, "output_tokens": 117}
    await chat.submit_reply(channel_id="lobby", binding=member["binding"], content="群聊回复", usage=chat_usage)

    # 线程任务交卷场景
    await chat.user_send(channel_id="lobby", text="审查一下", mode="review", target_seats=["A"])
    task_event = await chat.wait_next(channel_id="lobby", binding=member["binding"], wait_seconds=2)
    assert task_event["action"] == "TASK"
    task_usage = {"credits": 0.42, "context_pct": 2.5}
    await chat.submit_reply(
        channel_id="lobby",
        binding=member["binding"],
        content="审查结论",
        thread_id=task_event["thread_id"],
        task_id=task_event["task_id"],
        msg_type=task_event["reply_type"],
        usage=task_usage,
    )

    hist = chat.get_public_history(channel_id="lobby", limit=20)["messages"]
    chat_msg = next(m for m in hist if m["content"] == "群聊回复")
    task_msg = next(m for m in hist if m["content"] == "审查结论")
    assert chat_msg["usage"] == chat_usage
    assert task_msg["usage"] == task_usage
    assert "meta_json" not in chat_msg
    assert "receipt" not in task_msg

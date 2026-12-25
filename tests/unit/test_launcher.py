"""本机 CLI 启动器与 agy 常驻流式托管 Worker 单元测试。"""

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


def _write_mock_agy(path: Path, body: str) -> Path:
    script = "#!/usr/bin/env python3\n" + textwrap.dedent(body)
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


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


async def test_spawn_persistent_stream_and_auto_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    seen_turns = tmp_path / "seen.jsonl"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
        import json, os, sys
        args = sys.argv[1:]
        if args == ["models"]:
            print("gemini-4-hydrogen-low\\tGemini Hydrogen (Low)")
            print("gemini-4-hydrogen-high\\tGemini Hydrogen (High)")
            print("gemini-pro-orchestrator\\tOrchestrator (Carbon)")
            sys.exit(0)
        assert "--input-format" in args and "stream-json" in args
        pid = os.getpid()
        cid = "conv-123"
        turn_no = 0
        for line in sys.stdin:
            msg = json.loads(line)
            assert msg["event"] == "user"
            turn_no += 1
            with open({str(seen_turns)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"pid": pid, "turn": turn_no, "cwd": os.getcwd(), "managed": os.getenv("AM_MANAGED_WORKER")}}) + "\\n")
            if turn_no == 1:
                print(json.dumps({{"event": "init", "conversation_id": cid, "init": {{"model": "gemini-4-hydrogen-high", "cwd": os.getcwd()}}}}), flush=True)
            reply = "第一轮直出结论" if turn_no == 1 else "第二轮常驻续聊结论"
            print(json.dumps({{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "response": reply, "usage": {{"total_tokens": 10}}}}}}), flush=True)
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

    # 外部手动入席成员与托管席位共存。
    manual = await chat.join_channel(channel_id="lobby", seat="A", display_name="Trae CN")
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high")
    assert spawned["seat"] == "B"
    assert manual["seat"] == "A"

    # 第一轮与第二轮复用同一个常驻 agy 进程 PID。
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


async def test_host_delegate_skips_auto_reply_and_stop_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        """
        import json, sys, time
        for line in sys.stdin:
            msg = json.loads(line)
            prompt = msg["message"]["content"]
            if "SLEEP_TEST" in prompt:
                print(json.dumps({"event": "init", "conversation_id": "conv-stop", "init": {"model": "m", "cwd": "."}}), flush=True)
                time.sleep(30)
                sys.exit(0)
            print(json.dumps({"event": "init", "conversation_id": "conv-host", "init": {"model": "m", "cwd": "."}}), flush=True)
            print(json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-host", "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "am contact B '帮忙查下' --delegate"}}}}), flush=True)
            print(json.dumps({"event": "result", "result": {"conversation_id": "conv-host", "status": "SUCCESS", "response": "已委派，等待 B 返回"}}), flush=True)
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

    # stop_turn 仅终止当前轮次，席位仍保持托管在线。
    await chat.user_send(channel_id="lobby", text="SLEEP_TEST", mode="chat", target_seats=["A"])
    await _wait_until(lambda: launcher._workers[spawned["member_id"]].running)
    res = launcher.stop_turn(member_id=spawned["member_id"])
    assert res["stopped"] is True
    await _wait_until(lambda: not launcher._workers[spawned["member_id"]].running)
    assert spawned["member_id"] in launcher._workers

    status = launcher.enrich_status(chat.get_public_status("lobby", desktop=True))
    member_a = next(m for m in status["online_members"] if m["seat"] == "A")
    assert member_a["managed"]["tool"] == "agy"
    assert member_a["listening"] is True

    await launcher.shutdown()


async def test_leave_clears_chat_pending_so_next_member_does_not_get_old_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前任收到普通消息「你下线吧」未 ACK 就离席后，新入席同席位的成员不得收到该旧消息。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    received = tmp_path / "received.jsonl"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
        import json, sys
        for line in sys.stdin:
            msg = json.loads(line)
            content = msg["message"]["content"]
            with open({str(received)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"content": content}}, ensure_ascii=False) + "\\n")
            print(json.dumps({{"event": "init", "conversation_id": "conv-fresh", "init": {{"model": "m", "cwd": "."}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-fresh", "status": "SUCCESS", "response": "新成员正常回复"}}}}), flush=True)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))

    old = await chat.join_channel(channel_id="lobby", seat="A", display_name="OldA")
    await chat.user_send(channel_id="lobby", text="你下线吧", mode="chat", target_seats=["A"])
    # 前任收到后直接离席（不带 ack_seq）。
    got_old = await chat.wait_next(channel_id="lobby", binding=old["binding"], wait_seconds=1)
    assert got_old["content"] == "你下线吧"
    await chat.leave_channel(channel_id="lobby", binding=old["binding"])

    # 新成员入驻空席 A，不应收到「你下线吧」。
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
    """验证 host_change 静默确认、prompt 附带在线席位摘要以及工具 DONE 后切回思考状态。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    received = tmp_path / "received.jsonl"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
        import json, sys
        for line in sys.stdin:
            msg = json.loads(line)
            with open({str(received)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"content": msg["message"]["content"]}}, ensure_ascii=False) + "\\n")
            print(json.dumps({{"event": "init", "conversation_id": "conv-opt", "init": {{"model": "m", "cwd": "."}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-opt", "status": "SUCCESS", "response": "已收到"}}}}), flush=True)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await chat.join_channel(channel_id="lobby", seat="B", display_name="Trae CN")

    # 变更主持人广播应被静默确认，不触发 CLI 调用。
    await chat.set_channel_host(channel_id="lobby", seat="A")
    await _wait_until(
        lambda: any(
            "静默确认主持人变更通知" in e["detail"]
            for e in launcher.read_logs(member_id=spawned["member_id"])["entries"]
        )
    )
    assert not received.exists()

    # 发送普通消息，prompt 应包含当前在线席位与主持人摘要。
    await chat.user_send(channel_id="lobby", text="你好", mode="chat", target_seats=["A"])
    await _wait_until(lambda: received.exists())
    prompts = [json.loads(line)["content"] for line in received.read_text(encoding="utf-8").splitlines()]
    assert len(prompts) == 1
    assert "当前在线席位：" in prompts[0]
    assert "A:" in prompts[0] and "[主持]" in prompts[0]
    assert "B: Trae CN" in prompts[0]

    # 工具 ACTIVE -> DONE 后应立即切回“思考与回复中…”。
    worker = launcher._workers[spawned["member_id"]]
    await worker._on_adapter_event({"kind": "tool", "state": "ACTIVE", "tool": "run_command", "detail": "am status"})
    assert "am status" in worker.phase
    await worker._on_adapter_event({"kind": "tool", "state": "DONE", "tool": "run_command", "detail": "am status"})
    assert worker.phase == "思考与回复中…"

    await launcher.shutdown()


async def test_workspace_switch_reloads_active_worker_and_global_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证全局默认工作区继承、频道覆写以及切换工作区后在线托管成员自动重建。"""
    global_ws = tmp_path / "global_ws"
    channel_ws = tmp_path / "channel_ws"
    global_ws.mkdir()
    channel_ws.mkdir()
    seen = tmp_path / "ws_seen.jsonl"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
        import json, os, sys
        pid = os.getpid()
        cwd = os.getcwd()
        for line in sys.stdin:
            msg = json.loads(line)
            with open({str(seen)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"pid": pid, "cwd": cwd}}) + "\\n")
            print(json.dumps({{"event": "init", "conversation_id": f"conv-{{pid}}", "init": {{"model": "m", "cwd": cwd}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": f"conv-{{pid}}", "status": "SUCCESS", "response": cwd}}}}), flush=True)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_global_workspace(workspace_path=str(global_ws))
    st = chat.get_public_status("lobby", desktop=True)
    assert st["global_workspace"] == str(global_ws.resolve())

    # 未设置频道工作区时，入席应自动继承全局默认工作区。
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="A")
    await chat.user_send(channel_id="lobby", text="你在哪", mode="qa", target_seats=["A"])
    await _wait_until(lambda: seen.exists())

    # 切换频道工作区后，已在线托管成员应自动重建到新目录（新 PID + 新 cwd）。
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
    """验证 shutdown 释放托管席位，以及 bridge 的 start-service / stop-service 行为。"""
    import importlib.util

    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        """
        import sys
        for _ in sys.stdin:
            pass
        """,
    )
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

    import tempfile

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

            stopped = bridge.dispatch(iso_root, "stop-service", {})
            assert stopped["ok"] is True and stopped["stopped"] is True
            assert not (iso_root / "am.sock").exists()

            with pytest.raises(ValueError, match="本地服务已停止"):
                bridge.dispatch(iso_root, "snapshot", {"channel_id": "lobby", "start": False})
        finally:
            bridge.dispatch(iso_root, "stop-service", {})


async def test_midway_reminder_auto_completes_pending_task_without_lease_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证中途调整提醒拦截交卷后，托管 Worker 立即读提醒并在下一轮直接补交原任务。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    flag = tmp_path / "b_entered.flag"
    proceed = tmp_path / "b_proceed.flag"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
        import json, pathlib, sys, time
        turn = 0
        for line in sys.stdin:
            turn += 1
            if turn == 1:
                pathlib.Path({str(flag)!r}).write_text("1", encoding="utf-8")
                while not pathlib.Path({str(proceed)!r}).exists():
                    time.sleep(0.05)
                print(json.dumps({{"event": "init", "conversation_id": "conv-b", "init": {{"model": "m", "cwd": "."}}}}), flush=True)
                print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-b", "status": "SUCCESS", "response": "旧分工结果"}}}}), flush=True)
            else:
                print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-b", "status": "SUCCESS", "response": "按新分工调整后的正式结论"}}}}), flush=True)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    host = await chat.join_channel(channel_id="lobby", seat="A", display_name="HostA")
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id="agy-hydrogen-high", seat="B")

    delegated = await chat.contact_seat(
        channel_id="lobby", binding=host["binding"], to_seat="B", content="原任务：查 5h", delegate=True
    )
    await _wait_until(lambda: flag.exists())
    # 在 B 执行期间发送中途调整提醒。
    await chat.contact_seat(
        channel_id="lobby", binding=host["binding"], to_seat="B", content="改查 T-5h~T-3.5h"
    )
    proceed.write_text("1", encoding="utf-8")

    # 无需等待 5 分钟租约超时，B 应立刻完成原委派线程正式交卷（RESULT），且不额外发普通 CHAT。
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

    with chat.db.read() as conn:
        row = conn.execute("SELECT status FROM chat_threads WHERE thread_id = ?", (delegated["thread_id"],)).fetchone()
        assert row is not None and row["status"] == "DONE"
    logs = launcher.read_logs(member_id=spawned["member_id"])["entries"]
    assert any("已结合中途提醒自动代为交卷" in e["detail"] for e in logs)
    await launcher.shutdown()


async def test_host_contact_still_auto_sends_summary_and_strips_pre_tool_narration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证调 am contact 后主持总结不会被吞掉，且工具调用前过渡旁白会被剥离。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg, chat, launcher = _make_env(tmp_path)
    db_path = cfg.db_path
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
        import json, sqlite3, sys
        for line in sys.stdin:
            print(json.dumps({{"event": "init", "conversation_id": "conv-a", "init": {{"model": "m", "cwd": "."}}}}), flush=True)
            print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-a", "step_type": "agent_response", "text_delta": "正在查询并安排分工…"}}}}), flush=True)
            cmd = "am contact B '帮忙查一下' --delegate"
            print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-a", "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {{"parameters": {{"CommandLine": cmd}}}}}}}}), flush=True)
            conn = sqlite3.connect({str(db_path)!r})
            seq = conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM chat_messages WHERE channel_id='lobby'").fetchone()[0]
            conn.execute(
                "INSERT INTO chat_messages(channel_id, seq, sender_type, sender_seat, sender_name, msg_type, visibility, target_seats_json, content, meta_json, created_at) "
                "VALUES ('lobby', ?, 'AI', 'A', 'Host', 'DELEGATE', 'PUBLIC', '[\\"B\\"]', '帮忙查一下', '{{}}', '2026-12-25T08:00:00+00:00')",
                (seq,),
            )
            conn.commit()
            conn.close()
            print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-a", "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {{"parameters": {{"CommandLine": cmd}}}}}}}}), flush=True)
            print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-a", "step_type": "agent_response", "text_delta": "已分工给 B，请稍候。"}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-a", "status": "SUCCESS", "response": "正在查询并安排分工…已分工给 B，请稍候。"}}}}), flush=True)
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
    """验证 A 忙碌期间同时到达的多条待处理消息会在下次唤醒时合并为单轮交付。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    turn1_entered = tmp_path / "t1.flag"
    turn1_go = tmp_path / "t1_go.flag"
    seen = tmp_path / "batch_seen.jsonl"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy",
        f"""
        import json, pathlib, sys, time
        turn = 0
        for line in sys.stdin:
            turn += 1
            msg = json.loads(line)
            with open({str(seen)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"turn": turn, "content": msg["message"]["content"]}}, ensure_ascii=False) + "\\n")
            if turn == 1:
                pathlib.Path({str(turn1_entered)!r}).write_text("1", encoding="utf-8")
                while not pathlib.Path({str(turn1_go)!r}).exists():
                    time.sleep(0.05)
                print(json.dumps({{"event": "init", "conversation_id": "conv-batch", "init": {{"model": "m", "cwd": "."}}}}), flush=True)
                print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-batch", "status": "SUCCESS", "response": "第1轮完成"}}}}), flush=True)
            else:
                print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-batch", "status": "SUCCESS", "response": "已一次性汇总两条消息"}}}}), flush=True)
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

    # A 忙碌期间 B 和 C 同时发来两条消息。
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


async def test_codex_exec_resume_and_delegate_and_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Codex exec --json 首轮/续轮参数顺序、旁白剥离、委派识别、取消与模型缓存读取。"""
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

    calls_log = tmp_path / "codex_calls.jsonl"
    mock_codex = _write_mock_agy(
        tmp_path / "mock_codex",
        f"""
        import json, sys, time
        args = sys.argv[1:]
        prompt = sys.stdin.read()
        with open({str(calls_log)!r}, "a", encoding="utf-8") as f:
            f.write(json.dumps({{"args": args, "prompt": prompt}}, ensure_ascii=False) + "\\n")
        if "SLEEP_TEST" in prompt:
            print(json.dumps({{"type": "thread.started", "thread_id": "thr-codex-1"}}), flush=True)
            time.sleep(30)
            sys.exit(0)
        if "DELEGATE_TEST" in prompt:
            print(json.dumps({{"type": "thread.started", "thread_id": "thr-codex-1"}}), flush=True)
            print(json.dumps({{"type": "item.completed", "item": {{"id": "i1", "type": "agent_message", "text": "过渡旁白"}}}}), flush=True)
            print(json.dumps({{"type": "item.started", "item": {{"id": "i2", "type": "command_execution", "command": "am contact B '查一下' --delegate"}}}}), flush=True)
            print(json.dumps({{"type": "item.completed", "item": {{"id": "i2", "type": "command_execution", "command": "am contact B '查一下' --delegate", "aggregated_output": "ok", "exit_code": 0}}}}), flush=True)
            print(json.dumps({{"type": "item.completed", "item": {{"id": "i3", "type": "agent_message", "text": "已委派给 B"}}}}), flush=True)
            print(json.dumps({{"type": "turn.completed", "usage": {{"output_tokens": 5}}}}), flush=True)
            sys.exit(0)
        is_resume = "resume" in args
        reply = "Codex续轮结论" if is_resume else "Codex最终结论"
        print(json.dumps({{"type": "thread.started", "thread_id": "thr-codex-1"}}), flush=True)
        print(json.dumps({{"type": "item.completed", "item": {{"id": "m0", "type": "agent_message", "text": "正在查询…"}}}}), flush=True)
        print(json.dumps({{"type": "item.completed", "item": {{"id": "c1", "type": "command_execution", "command": "ls -la", "aggregated_output": "README.md", "exit_code": 0}}}}), flush=True)
        print(json.dumps({{"type": "item.completed", "item": {{"id": "m1", "type": "agent_message", "text": reply}}}}), flush=True)
        print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 8}}}}), flush=True)
        """,
    )
    monkeypatch.setenv("AI_MEETING_CODEX_BIN", str(mock_codex))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))

    models = await launcher.list_models(tool="codex")
    model_ids = [m["id"] for m in models["models"]]
    assert "default" in model_ids and "gpt-5.4" in model_ids and "gpt-5.3-codex" in model_ids
    assert "internal-hidden" not in model_ids
    codex_54 = next(m for m in models["models"] if m["id"] == "gpt-5.4")
    assert codex_54["label"] == "gpt-5.4"
    assert "当前配置" not in codex_54["label"]
    codex_53 = next(m for m in models["models"] if m["id"] == "gpt-5.3-codex")
    assert codex_53["efforts"] == ["low", "medium", "high"]
    assert codex_53["default_effort"] == "medium"

    preset = chat.save_cli_preset(name="Codex 5.4", tool="codex", model="gpt-5.4", effort="high")["preset"]
    spawned = await launcher.spawn_seat(channel_id="lobby", preset_id=preset["preset_id"], seat="A")
    assert spawned["display_name"] == "Codex (Codex 5.4)"

    await chat.user_send(channel_id="lobby", text="你好", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("Codex最终结论" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )
    await chat.user_send(channel_id="lobby", text="继续", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("Codex续轮结论" in m["content"] for m in chat.get_public_history(channel_id="lobby")["messages"])
    )

    records = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert records[0]["args"][:4] == ["exec", "--json", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"]
    assert records[0]["args"][-1] == "-"
    # 续轮 exec 参数必须位于 resume 之前
    r_args = records[1]["args"]
    resume_idx = r_args.index("resume")
    assert r_args.index("--json") < resume_idx
    assert r_args.index("--dangerously-bypass-approvals-and-sandbox") < resume_idx
    assert r_args.index("--skip-git-repo-check") < resume_idx
    assert r_args.index("--effort") < resume_idx
    assert r_args[r_args.index("--effort") + 1] == "high"
    assert r_args[resume_idx + 1 : resume_idx + 3] == ["thr-codex-1", "-"]

    # 工具前过渡旁白已被剥离
    hist = chat.get_public_history(channel_id="lobby")["messages"]
    assert not any("正在查询…" in m["content"] for m in hist)

    # 委派检测
    await chat.user_send(channel_id="lobby", text="DELEGATE_TEST", mode="qa", target_seats=["A"])
    await _wait_until(
        lambda: any("暂缓父任务" in e["detail"] for e in launcher.read_logs(member_id=spawned["member_id"])["entries"])
    )

    # stop_turn 取消
    await chat.user_send(channel_id="lobby", text="SLEEP_TEST", mode="chat", target_seats=["A"])
    await _wait_until(lambda: launcher._workers[spawned["member_id"]].running)
    assert launcher.stop_turn(member_id=spawned["member_id"])["stopped"] is True
    await _wait_until(lambda: not launcher._workers[spawned["member_id"]].running)

    logs = launcher.read_logs(member_id=spawned["member_id"])
    assert logs["resume_command"] == "codex resume thr-codex-1"
    await launcher.shutdown()


async def test_kiro_acp_session_permission_and_soft_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Kiro ACP 不传 v2 废弃参数、自动批准权限、软停止保留进程 PID 与模型列表。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    acp_log = tmp_path / "kiro_acp.jsonl"
    mock_kiro = _write_mock_agy(
        tmp_path / "mock_kiro",
        f"""
        import json, os, sys, threading
        args = sys.argv[1:]
        assert args == ["acp"], f"unexpected args: {{args}}"
        pid = os.getpid()
        cancel_event = threading.Event()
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
                cancel_event.set()
                with lock:
                    if active_prompt_id is not None:
                        write({{"jsonrpc": "2.0", "id": active_prompt_id, "result": {{"stopReason": "cancelled"}}}})
                        active_prompt_id = None
            elif method == "session/prompt":
                text = params["prompt"][0]["text"]
                if "SLEEP_TEST" in text:
                    cancel_event.clear()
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

    # 软停止：发送 session/cancel 后进程不退出，下一轮复用同一 PID。
    await chat.user_send(channel_id="lobby", text="SLEEP_TEST", mode="chat", target_seats=["A"])
    await _wait_until(lambda: launcher._workers[spawned["member_id"]].running)
    assert launcher.stop_turn(member_id=spawned["member_id"])["stopped"] is True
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
    """验证 TRAE acp serve 参数顺序、RUST_LOG=error、session/set_model 回退与多轮同 PID。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    trae_log = tmp_path / "trae_acp.jsonl"
    mock_trae = _write_mock_agy(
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
    """验证未显式配置代理时，会动态继承可达的 macOS 系统代理环境变量。"""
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
        assert len(no_proxy_set) >= 8

    # 验证 TRAE configOptions.model + models.availableModels 去重并推导 efforts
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


async def test_agy_strips_legacy_effort_suffix_when_explicit_effort_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证旧 agy 预设模型带 -medium 后缀但显式指定 effort 时会自动剥离旧后缀。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    args_log = tmp_path / "agy_args.json"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_agy_effort",
        f"""
        import json, pathlib, sys
        pathlib.Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
        for line in sys.stdin:
            print(json.dumps({{"event": "init", "conversation_id": "conv-eff", "init": {{"model": "gemini-4-neon", "cwd": "."}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-eff", "status": "SUCCESS", "response": "ok"}}}}), flush=True)
        """,
    )
    monkeypatch.setenv("AI_MEETING_AGY_BIN", str(mock_agy))

    _, chat, launcher = _make_env(tmp_path)
    chat.set_channel_workspace(channel_id="lobby", workspace_path=str(ws))
    preset = chat.save_cli_preset(name="Neon Custom", tool="agy", model="gemini-4-neon-medium", effort="low")["preset"]
    await launcher.spawn_seat(channel_id="lobby", preset_id=preset["preset_id"], seat="A")
    await chat.user_send(channel_id="lobby", text="hi", mode="qa", target_seats=["A"])
    await _wait_until(lambda: args_log.exists())
    argv = json.loads(args_log.read_text(encoding="utf-8"))
    assert argv[argv.index("--model") + 1] == "gemini-4-neon"
    assert argv[argv.index("--effort") + 1] == "low"
    await launcher.shutdown()


async def test_models_cache_background_prefetch_and_manual_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证启动后台静默全量预热、SQLite 持久化缓存命中以及手动全量刷新。"""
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

    # 后续常规读取直接命中缓存，不重复调用底层 list_models。
    cached = await launcher.list_models(tool="agy")
    assert cached["models"] == [{"id": "agy-m1", "label": "agy M1"}]
    assert counts == {"agy": 1, "codex": 1}

    st = launcher.enrich_status(chat.get_public_status("lobby", desktop=True))
    assert st["cli_models_updated_at"] > 0
    assert st["cli_models_cache"]["codex"] == [{"id": "codex-m1", "label": "codex M1"}]

    # 模拟服务重启，新 LauncherManager 能从 SQLite 恢复缓存。
    restarted = LauncherManager(chat=chat, config=cfg)
    assert restarted._models_cache["agy"] == [{"id": "agy-m1", "label": "agy M1"}]
    assert restarted._models_updated_at > 0

    # 手动全量刷新会重新拉取并覆盖缓存。
    ver[0] = 2
    refreshed = await launcher.list_models(tool="", refresh=True)
    assert counts == {"agy": 2, "codex": 2}
    assert refreshed["models_by_tool"]["agy"] == [{"id": "agy-m2", "label": "agy M2"}]
    assert refreshed["models_by_tool"]["codex"] == [{"id": "codex-m2", "label": "codex M2"}]

    await launcher.shutdown()


def test_proxy_config_persistence_and_per_tool_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证代理配置持久化、按工具粒度注入、通配符 NO_PROXY 归一化、关闭模式与校验。"""
    from ai_meeting.launcher.adapters import build_runtime_env

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy", "AI_MEETING_DISABLE_SYSTEM_PROXY"):
        monkeypatch.delenv(key, raising=False)

    cfg, chat, launcher = _make_env(tmp_path)
    # 自定义模式下 URL 不能为空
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

    # 选中的工具注入代理并合并 NO_PROXY
    env_kiro = build_runtime_env(proxy_config=saved, tool="kiro")
    assert env_kiro["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env_kiro["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert ".internal.example" in env_kiro["NO_PROXY"]
    assert "git.corp.test" in env_kiro["NO_PROXY"]
    assert ".local.test" in env_kiro["NO_PROXY"]

    # 未选中的工具（trae）不注入代理
    env_trae = build_runtime_env(proxy_config=saved, tool="trae")
    assert "HTTP_PROXY" not in env_trae and "HTTPS_PROXY" not in env_trae

    # 模拟服务重启，配置从 SQLite 恢复并同步到适配器
    restarted = LauncherManager(chat=chat, config=cfg)
    assert restarted.get_proxy_config() == saved
    assert restarted.adapters["kiro"].proxy_config == saved

    # enrich_status 附带配置与系统代理探测字段
    st = restarted.enrich_status(chat.get_public_status("lobby", desktop=True))
    assert st["cli_proxy_config"] == saved
    assert "detected_system_proxy" in st

    # 关闭模式不注入代理
    off_cfg = restarted.set_proxy_config(mode="off")["proxy_config"]
    env_off = build_runtime_env(proxy_config=off_cfg, tool="agy")
    assert "HTTP_PROXY" not in env_off and "HTTPS_PROXY" not in env_off


async def test_free_discussion_auto_sends_user_and_peer_ai_messages_and_supports_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证自由讨论模式下托管席位能自动发送对用户及同伴发言的回复，并支持 [SKIP] 静默跳过。"""
    monkeypatch.setenv("AI_MEETING_FD_DEBOUNCE_SECONDS", "0.05")
    ws = tmp_path / "ws"
    ws.mkdir()
    mock_agy = _write_mock_agy(
        tmp_path / "mock_fd",
        """
        import json, sys
        turn = 0
        for line in sys.stdin:
            turn += 1
            msg = json.loads(line)
            prompt = msg["message"]["content"]
            if "发起讨论" in prompt and "我是 A" not in prompt:
                reply = "我是 A，已开场"
            elif "我是 A，已开场" in prompt:
                reply = "我是 B，接话补充"
            else:
                reply = "[SKIP]"
            print(json.dumps({"event": "init", "conversation_id": "conv-fd", "init": {"model": "m", "cwd": "."}}), flush=True)
            print(json.dumps({"event": "result", "result": {"conversation_id": "conv-fd", "status": "SUCCESS", "response": reply}}), flush=True)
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
    """验证自由讨论中空闲席位收到并发同伴广播时，防抖窗口会合并为单轮投递。"""
    monkeypatch.setenv("AI_MEETING_FD_DEBOUNCE_SECONDS", "0.35")
    ws = tmp_path / "ws"
    ws.mkdir()
    seen = tmp_path / "fd_debounce_seen.jsonl"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_fd_debounce",
        f"""
        import json, sys
        turn = 0
        for line in sys.stdin:
            turn += 1
            msg = json.loads(line)
            with open({str(seen)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps({{"turn": turn, "content": msg["message"]["content"]}}, ensure_ascii=False) + "\\n")
            print(json.dumps({{"event": "init", "conversation_id": "conv-deb", "init": {{"model": "m", "cwd": "."}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-deb", "status": "SUCCESS", "response": "[SKIP]"}}}}), flush=True)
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
    """验证自由讨论静默收敛后自动触发主持输出不二次广播的最终结论，且不重复触发。"""
    monkeypatch.setenv("AI_MEETING_FD_DEBOUNCE_SECONDS", "0.05")
    monkeypatch.setenv("AI_MEETING_FD_WRAPUP_IDLE_SECONDS", "0.15")
    monkeypatch.setenv("AI_MEETING_FD_MONITOR_INTERVAL", "0.1")
    ws = tmp_path / "ws"
    ws.mkdir()
    b_turns = tmp_path / "b_turns.jsonl"
    mock_agy = _write_mock_agy(
        tmp_path / "mock_fd_wrapup",
        f"""
        import json, os, sys
        seat_hint = ""
        for line in sys.stdin:
            msg = json.loads(line)
            prompt = msg["message"]["content"]
            if "你是 A 席" in prompt or "席位 A（" in prompt or "主持 A 席" in prompt:
                seat_hint = "A"
            elif "你是 B 席" in prompt or "席位 B（" in prompt:
                seat_hint = "B"
            if seat_hint == "B":
                with open({str(b_turns)!r}, "a", encoding="utf-8") as f:
                    f.write(json.dumps({{"prompt": prompt[:80]}}, ensure_ascii=False) + "\\n")
            if "自由讨论已全员静默收敛" in prompt:
                reply = "【最终总结】综合 B 的最新勘误，最终结论如下。"
            elif seat_hint == "A" and "发起测试" in prompt:
                reply = "A 先开场"
            elif seat_hint == "B" and "A 先开场" in prompt:
                reply = "B 补充一条勘误"
            else:
                reply = "[SKIP]"
            print(json.dumps({{"event": "init", "conversation_id": f"conv-{{seat_hint}}", "init": {{"model": "m", "cwd": "."}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": f"conv-{{seat_hint}}", "status": "SUCCESS", "response": reply}}}}), flush=True)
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
    # 终结总结不得二次广播给 B，且不会重复触发第二次终结总结。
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

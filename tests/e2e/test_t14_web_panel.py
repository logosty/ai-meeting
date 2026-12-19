"""T14 中文管理面板端到端测试（Playwright + 本机 Chrome）。"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from ai_meeting.api.app import create_app
from ai_meeting.application.security import load_or_create_admin_token
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig

CHROME_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_t14_web_panel_e2e_reconnect_refresh_and_confirmations(tmp_path: Path) -> None:
    if not Path(CHROME_PATH).exists():
        pytest.skip("本机未安装 Google Chrome.app")

    port = _free_port()
    data_dir = tmp_path / "data"
    cfg = AppConfig(host="127.0.0.1", port=port, data_dir=data_dir)
    admin_token = load_or_create_admin_token(cfg.admin_token_path)
    app = create_app(config=cfg, clock=FakeClock())
    svc = app.state.service

    # 预先创建两场并行会议，并在其中一场写入未揭晓私有草案（面板绝不可泄露）
    async def seed_rooms() -> tuple[str, str, str]:
        c1 = await svc.create_room(request_id="c1", client_join_id="ja1", code="1401", topic="并行会议一：状态机")
        r1, ba1 = c1["data"]["room_id"], c1["data"]["binding"]
        bb1 = (await svc.join_room(request_id="j1", client_join_id="jb1", code="1401", seat="B"))["data"]["binding"]
        await svc.ready(room_id=r1, binding=ba1, request_id="ra1")
        await svc.ready(room_id=r1, binding=bb1, request_id="rb1")
        na = (await svc.next_step(room_id=r1, binding=ba1, wait_seconds=1))["data"]
        await svc.submit(
            room_id=r1,
            binding=ba1,
            request_id="da1",
            task_id=na["task_id"],
            lease_id=na["lease_id"],
            stage_rev=na["stage_rev"],
            kind="DRAFT",
            payload={"option": "SECRET_DRAFT_NOT_PUBLIC", "basis": "测试隔离"},
        )

        c2 = await svc.create_room(request_id="c2", client_join_id="ja2", code="1402", topic="并行会议二：等待 B 加入")
        return r1, c2["data"]["room_id"], ba1

    r1, _r2, ba1 = asyncio.run(seed_rooms())

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                if httpx.get(f"{base_url}/health", timeout=0.3).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.1)
        else:
            pytest.fail("测试服务未就绪")

        # 1. 未认证访问管理 API 必须返回 401
        unauth = httpx.get(f"{base_url}/api/v1/rooms", timeout=2.0)
        assert unauth.status_code == 401

        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=CHROME_PATH, headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()

            page.goto(base_url)
            page.get_by_test_id("token-input").fill(admin_token)
            page.get_by_test_id("login-btn").click()

            # 默认进入常驻聊天室视图，然后切换到会议面板执行兼容断言
            page.get_by_test_id("chatroom-panel").wait_for(timeout=5000)
            page.get_by_test_id("tab-meetings").click()

            # 检查两场并行会议与阻塞文案
            page.get_by_text("#1401 · 并行会议一：状态机").wait_for(timeout=5000)
            page.get_by_text("#1402 · 并行会议二：等待 B 加入").wait_for(timeout=5000)
            page.get_by_text("等待 B 加入").last.wait_for(timeout=5000)

            # 打开策略管理面板并关闭
            page.get_by_test_id("toggle-policy-btn").click()
            page.get_by_test_id("policy-panel").wait_for(timeout=3000)
            page.get_by_test_id("toggle-policy-btn").click()

            # 打开会议 #1401，确认不泄露未揭晓私有草案与 binding，且展示统计条
            page.get_by_text("#1401 · 并行会议一：状态机").click()
            page.get_by_test_id("room-detail").wait_for(timeout=5000)
            page.get_by_test_id("room-stats").wait_for(timeout=3000)
            html_content = page.content()
            assert "SECRET_DRAFT_NOT_PUBLIC" not in html_content
            assert ba1 not in html_content

            # 普通插话不改变 topic_rev
            page.get_by_test_id("note-input").fill("这是一条普通插话说明")
            page.get_by_test_id("note-btn").click()
            page.get_by_text("这是一条普通插话说明").wait_for(timeout=5000)
            assert "topic_rev=1" in page.get_by_test_id("room-detail").inner_text()

            # 修订目标使 topic_rev 递增为 2
            page.get_by_test_id("revise-input").fill("修订后的并行会议一目标")
            page.get_by_test_id("revise-btn").click()
            page.get_by_text("topic_rev=2").wait_for(timeout=5000)

            # 刷新页面恢复状态（默认进入聊天室，切到会议面板核对持久化状态）
            page.reload()
            page.get_by_test_id("chatroom-panel").wait_for(timeout=5000)
            page.get_by_test_id("tab-meetings").click()
            page.get_by_text("#1401 · 修订后的并行会议一目标").wait_for(timeout=5000)
            page.get_by_text("#1401 · 修订后的并行会议一目标").click()
            page.get_by_text("这是一条普通插话说明").wait_for(timeout=5000)

            # 模拟断网，期间后端写入一条事件，恢复网络后按游标补拉去重
            context.set_offline(True)
            r_note = httpx.post(
                f"{base_url}/api/v1/rooms/{r1}/actions",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={"request_id": "offline-note-1", "action": "note", "payload": {"text": "断网期间新增事件"}},
                timeout=3.0,
            )
            assert r_note.status_code == 200
            context.set_offline(False)
            # 触发前端重连或刷新同步
            page.get_by_text("刷新列表").click()
            page.get_by_text("#1401 · 修订后的并行会议一目标").first.click()
            page.get_by_text("断网期间新增事件").wait_for(timeout=6000)

            # 窄屏可读性检查（390x844 无明显横向溢出）
            page.set_viewport_size({"width": 390, "height": 844})
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            assert overflow <= 2

            # 终止会议弹出确认框并执行
            page.get_by_role("button", name="终止会议").click()
            page.get_by_test_id("confirm-modal").wait_for(timeout=3000)
            page.get_by_test_id("confirm-ok-btn").click()
            page.get_by_text("STOPPED").first.wait_for(timeout=5000)

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)

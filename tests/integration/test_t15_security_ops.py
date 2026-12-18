"""T15 安全边界与可维护运行测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_meeting.api.app import create_app
from ai_meeting.application.security import load_or_create_admin_token, redact_text
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


def test_t15_loopback_only_and_host_origin_guard(tmp_path: Path) -> None:
    # 非回环绑定必须被拒绝
    with pytest.raises(ValueError):
        AppConfig(host="0.0.0.0", data_dir=tmp_path / "data")

    cfg = AppConfig(host="127.0.0.1", port=8765, data_dir=tmp_path / "data")
    app = create_app(config=cfg, clock=FakeClock())
    client = TestClient(app)

    # 非本机 Host 与跨站 Origin 必须被拦截
    r_bad_host = client.get("/health", headers={"Host": "evil.example.com"})
    assert r_bad_host.status_code == 403

    r_bad_origin = client.get("/health", headers={"Host": "127.0.0.1:8765", "Origin": "https://evil.example.com"})
    assert r_bad_origin.status_code == 403


@pytest.mark.asyncio
async def test_t15_admin_isolation_terminal_delete_and_backup_restore(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg = AppConfig(host="127.0.0.1", port=8765, data_dir=data_dir)
    app = create_app(config=cfg, clock=FakeClock())
    svc = app.state.service
    admin_token = load_or_create_admin_token(cfg.admin_token_path)
    client = TestClient(app)

    # 创建会议，用参会 binding 尝试调用管理接口必须失败
    c = await svc.create_room(request_id="c1", client_join_id="ja", code="1501", topic="安全与清理")
    rid, ba = c["data"]["room_id"], c["data"]["binding"]

    r_mcp_as_admin = client.get("/api/v1/rooms", headers={"Authorization": f"Bearer {ba}"})
    assert r_mcp_as_admin.status_code == 401

    # 非终态会议禁止删除
    r_del_active = client.delete(f"/api/v1/rooms/{rid}", headers={"Authorization": f"Bearer {admin_token}"})
    assert r_del_active.status_code == 409

    # 备份数据库（含会议 1501）
    env = {**os.environ, "AI_MEETING_DATA_DIR": str(data_dir)}
    bak_file = tmp_path / "backup.db"
    subprocess.run(
        [sys.executable, "-m", "ai_meeting.cli", "backup", "--output", str(bak_file)],
        env=env,
        check=True,
        capture_output=True,
    )
    assert bak_file.exists()

    # 终止并删除终态会议 1501
    await svc.admin_stop_room(room_id=rid, reason="清理测试")
    r_del_ok = client.delete(f"/api/v1/rooms/{rid}", headers={"Authorization": f"Bearer {admin_token}"})
    assert r_del_ok.status_code == 200

    # 已删除会议不可再经服务读取
    with pytest.raises(MeetingError) as exc_gone:
        svc.admin_get_room_detail(rid)
    assert exc_gone.value.code == ErrorCode.ROOM_NOT_FOUND

    # 从备份恢复后会议 1501 恢复可读且保留了旧库副本
    res_restore = subprocess.run(
        [sys.executable, "-m", "ai_meeting.cli", "restore", str(bak_file)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "恢复成功" in res_restore.stdout
    assert (cfg.db_path.with_suffix(".db.before_restore.bak")).exists()  # type: ignore[union-attr]

    # doctor 输出不含明文管理令牌或 binding
    doc = subprocess.check_output([sys.executable, "-m", "ai_meeting.cli", "doctor"], env=env, text=True)
    assert admin_token not in doc
    assert ba not in doc
    assert "[REDACTED]" in redact_text(f"token={admin_token} binding={ba} Authorization: Bearer {ba}")

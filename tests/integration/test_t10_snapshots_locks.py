"""T10 项目授权、写锁与只读 Git 快照测试。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ai_meeting.adapters.git_snapshot import capture_stable_snapshot
from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "keep.py").write_text("print('keep')\n", encoding="utf-8")
    (repo / "del.py").write_text("print('del')\n", encoding="utf-8")
    (repo / "ren_old.py").write_text("print('ren')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_t10_git_snapshot_all_states_and_readonly_guarantee(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    baseline = _init_repo(repo)

    # 制造：已暂存、未暂存、未跟踪新文件、删除、重命名、二进制文件
    (repo / "staged.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "staged.py")
    (repo / "keep.py").write_text("print('modified_unstaged')\n", encoding="utf-8")
    (repo / "untracked.py").write_text("u = 2\n", encoding="utf-8")
    (repo / "del.py").unlink()
    _git(repo, "mv", "ren_old.py", "ren_new.py")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02\x03\xff")

    status_before = _git(repo, "status", "--porcelain=v1")
    ro_dir = tmp_path / "ro_copies"
    snap = capture_stable_snapshot(repo, baseline_commit=baseline, readonly_copy_dir=ro_dir)

    assert snap.scope_complete is True
    assert snap.baseline_commit == baseline
    paths = {m["path"]: m for m in snap.manifest}
    assert "staged.py" in paths
    assert "keep.py" in paths
    assert "untracked.py" in paths
    assert "del.py" in paths and paths["del.py"]["sha256"] is None
    assert "ren_new.py" in paths and "ren_old.py" in paths
    assert paths["blob.bin"]["binary"] is True

    # 确认 git status 与 HEAD 未被任何自动操作改动
    assert _git(repo, "status", "--porcelain=v1") == status_before
    assert _git(repo, "rev-parse", "HEAD") == baseline

    # 只读副本存在且不可写
    ro_file = ro_dir / snap.snapshot_id / "keep.py"
    assert ro_file.exists()
    assert (ro_file.stat().st_mode & 0o222) == 0

    # 向外符号链接必须标记 scope_complete=False
    outside = tmp_path / "secret.txt"
    outside.write_text("outside", encoding="utf-8")
    (repo / "evil_link").symlink_to(outside)
    snap_bad = capture_stable_snapshot(repo, baseline_commit=baseline)
    assert snap_bad.scope_complete is False
    assert any(b["reason"] == "EXTERNAL_SYMLINK" for b in snap_bad.unreadable_or_blocked)


@pytest.mark.asyncio
async def test_t10_symlink_alias_write_lock_and_role_separation(tmp_path: Path) -> None:
    repo = tmp_path / "real_repo"
    _init_repo(repo)
    alias_repo = tmp_path / "alias_repo"
    os.symlink(repo, alias_repo)

    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())

    # 角色分离校验：developer 不能在 reviewer_seats 中
    with pytest.raises(MeetingError) as exc_role:
        svc.upsert_policy(
            "bad-pol",
            {"project_root": str(repo), "developer_seat": "A", "reviewer_seats": ["A", "B"]},
        )
    assert exc_role.value.code == ErrorCode.INVALID_PAYLOAD

    svc.upsert_policy(
        "pol-real",
        {"project_root": str(repo), "developer_seat": "A", "reviewer_seats": ["B"], "required_checks": ["t"]},
    )
    svc.upsert_policy(
        "pol-alias",
        {"project_root": str(alias_repo), "developer_seat": "A", "reviewer_seats": ["B"], "required_checks": ["t"]},
    )

    c1 = await svc.create_room(request_id="c1", client_join_id="j1", code="1001", topic="审查1", mode="review")
    c2 = await svc.create_room(request_id="c2", client_join_id="j2", code="1002", topic="审查2", mode="review")
    r1, r2 = c1["data"]["room_id"], c2["data"]["room_id"]

    await svc.admin_authorize(room_id=r1, work_policy_ref="pol-real")
    # 另一场会议通过符号链接别名请求同一物理工作目录写锁，必须被拦截
    with pytest.raises(MeetingError) as exc_lock:
        await svc.admin_authorize(room_id=r2, work_policy_ref="pol-alias")
    assert exc_lock.value.code == ErrorCode.WORKSPACE_BUSY

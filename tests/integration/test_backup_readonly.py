"""备份只读性回归测试：不迁移/不创建源库、004 旧库原样备份且可恢复、WAL 兼容。"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from ai_meeting.config import AppConfig
from ai_meeting.storage.database import Database
from ai_meeting.storage.migrations import default_migrations_dir


def _run_cli(args: list[str], data_dir: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "AI_MEETING_DATA_DIR": str(data_dir)}
    return subprocess.run(
        [sys.executable, "-m", "ai_meeting.cli", *args],
        env=env,
        capture_output=True,
        text=True,
    )


def _create_legacy_004(db_path: Path) -> None:
    mdir = default_migrations_dir()
    conn = sqlite3.connect(str(db_path))
    try:
        for f in sorted(mdir.glob("*.sql")):
            ver = int(f.name.split("_", 1)[0])
            if ver > 4:
                continue
            conn.executescript(f.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (ver, f.name, "2026-01-01T00:00:00Z"),
            )
        conn.execute(
            "INSERT INTO chat_channels(channel_id, name, description, created_at) "
            "VALUES ('legacy', '旧库频道', '', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()


def _versions(db_path: Path) -> list[int]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
    finally:
        conn.close()


def _has_table(db_path: Path, table: str) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _integrity_ok(db_path: Path) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_backup_legacy_004_is_readonly_and_restorable(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "ai_meeting.db"
    _create_legacy_004(db_path)
    before_bytes = db_path.read_bytes()
    before_mtime = db_path.stat().st_mtime_ns
    assert _versions(db_path) == [1, 2, 3, 4]
    assert not _has_table(db_path, "chat_seat_tags")

    out = tmp_path / "legacy-backup.db"
    res = _run_cli(["backup", "--output", str(out)], data_dir)
    assert res.returncode == 0, res.stderr + res.stdout
    assert out.exists()

    # 源库未被迁移、未被修改，也未生成 WAL/SHM 边车文件
    assert db_path.read_bytes() == before_bytes
    assert db_path.stat().st_mtime_ns == before_mtime
    assert _versions(db_path) == [1, 2, 3, 4]
    assert not _has_table(db_path, "chat_seat_tags")
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()

    # 备份仍是 004 版本，数据完整可读
    assert _versions(out) == [1, 2, 3, 4]
    assert not _has_table(out, "chat_seat_tags")
    assert _integrity_ok(out)
    conn = sqlite3.connect(str(out))
    try:
        row = conn.execute("SELECT name FROM chat_channels WHERE channel_id = 'legacy'").fetchone()
        assert row is not None and row[0] == "旧库频道"
    finally:
        conn.close()

    # 备份可正常恢复（恢复流程不触发迁移）
    res_restore = _run_cli(["restore", str(out)], data_dir)
    assert res_restore.returncode == 0, res_restore.stderr + res_restore.stdout
    assert Path(str(db_path) + ".before_restore.bak").exists()
    assert _versions(db_path) == [1, 2, 3, 4]
    assert not _has_table(db_path, "chat_seat_tags")


def test_backup_missing_db_does_not_create_source(tmp_path: Path) -> None:
    data_dir = tmp_path / "empty-data"
    out = tmp_path / "should-not-exist.db"
    res = _run_cli(["backup", "--output", str(out)], data_dir)
    assert res.returncode != 0
    assert "不存在" in (res.stdout + res.stderr)
    assert not (data_dir / "ai_meeting.db").exists()
    assert not out.exists()


def test_backup_wal_keeps_committed_data_and_source_unchanged(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg = AppConfig(data_dir=data_dir)
    Database(cfg.db_path)  # type: ignore[arg-type]
    writer = sqlite3.connect(str(cfg.db_path))
    try:
        writer.execute("PRAGMA journal_mode = WAL;")
        writer.execute(
            "INSERT INTO chat_channels(channel_id, name, description, created_at) "
            "VALUES ('walch', 'WAL 频道', '', '2026-01-01T00:00:00Z')"
        )
        writer.commit()
        assert Path(str(cfg.db_path) + "-wal").exists()

        out = tmp_path / "wal-backup.db"
        res = _run_cli(["backup", "--output", str(out)], data_dir)
        assert res.returncode == 0, res.stderr + res.stdout
        assert _integrity_ok(out)
        assert _versions(out) == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]

        # 备份包含尚未 checkpoint 的 WAL 已提交数据
        conn = sqlite3.connect(str(out))
        try:
            row = conn.execute("SELECT name FROM chat_channels WHERE channel_id = 'walch'").fetchone()
            assert row is not None and row[0] == "WAL 频道"
        finally:
            conn.close()
        # 源库保持 WAL 模式且数据未受影响
        assert writer.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert writer.execute("SELECT name FROM chat_channels WHERE channel_id = 'walch'").fetchone()[0] == "WAL 频道"
    finally:
        writer.close()

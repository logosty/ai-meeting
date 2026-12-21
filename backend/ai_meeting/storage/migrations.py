"""SQLite 迁移管理：支持新库初始化与旧库幂等升级。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def default_migrations_dir() -> Path:
    packaged = Path(__file__).resolve().parents[1] / "migrations"
    return packaged if packaged.is_dir() else Path(__file__).resolve().parents[3] / "migrations"


def run_migrations(conn: sqlite3.Connection, migrations_dir: Path | None = None) -> list[int]:
    """执行未应用的 SQL 迁移脚本，返回本次新应用的版本号列表。"""
    mdir = migrations_dir or default_migrations_dir()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied = {
        int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    newly_applied: list[int] = []
    files = sorted(mdir.glob("*.sql"))
    for f in files:
        prefix = f.name.split("_", 1)[0]
        if not prefix.isdigit():
            continue
        ver = int(prefix)
        if ver in applied:
            continue
        sql = f.read_text(encoding="utf-8")
        with conn:
            conn.executescript(sql)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (ver, f.name, datetime.now(timezone.utc).isoformat()),
            )
        newly_applied.append(ver)
    return newly_applied

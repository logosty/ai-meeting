"""SQLite 数据库连接、写锁事务与在线一致性备份/恢复。"""

from __future__ import annotations

import shutil
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ai_meeting.storage.migrations import run_migrations


class Database:
    """单机单进程 SQLite 管理（开启 foreign_keys=ON、WAL 与有界 busy_timeout）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            run_migrations(conn)
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """只读连接上下文。"""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """短写事务上下文（BEGIN IMMEDIATE），保证同一进程内串行写并防止 SQLite 锁竞争。"""
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def backup_to(self, target_path: Path) -> Path:
        """使用 SQLite Online Backup API 导出一致性副本。"""
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            src = self._connect()
            dst = sqlite3.connect(str(target))
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
                src.close()
        return target

    @staticmethod
    def restore_from(backup_path: Path, db_path: Path) -> Path:
        """在停服状态下从备份文件恢复数据库，并保留原库副本。"""
        src = Path(backup_path)
        dst = Path(db_path)
        if not src.exists():
            raise FileNotFoundError(f"备份文件不存在: {src}")
        preserved = dst.with_suffix(".db.before_restore.bak")
        if dst.exists():
            shutil.copy2(dst, preserved)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(dst) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        shutil.copy2(src, dst)
        return preserved

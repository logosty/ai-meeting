"""SQLite 基础仓储辅助函数。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any


def next_event_seq(conn: sqlite3.Connection, room_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE room_id = ?",
        (room_id,),
    ).fetchone()
    return int(row["max_seq"]) + 1


def append_event(
    conn: sqlite3.Connection,
    *,
    room_id: str,
    event_type: str,
    actor: str,
    content: dict[str, Any],
    created_at: str,
    visibility: str = "PUBLIC",
    target_seat: str | None = None,
    reply_to: int | None = None,
    ref: str | None = None,
) -> int:
    seq = next_event_seq(conn, room_id)
    conn.execute(
        """
        INSERT INTO events(room_id, seq, type, actor, visibility, target_seat, reply_to, content_json, ref, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            room_id,
            seq,
            event_type,
            actor,
            visibility,
            target_seat,
            reply_to,
            json.dumps(content, ensure_ascii=False),
            ref,
            created_at,
        ),
    )
    return seq


def get_room_row(conn: sqlite3.Connection, room_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM rooms WHERE room_id = ?", (room_id,)).fetchone()


def get_seats(conn: sqlite3.Connection, room_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM seats WHERE room_id = ? ORDER BY seat ASC", (room_id,)
    ).fetchall()


def get_active_participants(conn: sqlite3.Connection, room_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM participants WHERE room_id = ? AND left_at IS NULL ORDER BY seat ASC",
        (room_id,),
    ).fetchall()

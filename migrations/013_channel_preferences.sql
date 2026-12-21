-- SQLite 本地频道容量。升级时保留已经在用的高位席和已指定的主持人。
ALTER TABLE chat_channels ADD COLUMN seat_limit INTEGER NOT NULL DEFAULT 5
    CHECK (seat_limit BETWEEN 1 AND 26);

UPDATE chat_channels
SET seat_limit = MAX(
    5,
    instr('ABCDEFGHIJKLMNOPQRSTUVWXYZ', host_seat),
    COALESCE((SELECT MAX(instr('ABCDEFGHIJKLMNOPQRSTUVWXYZ', m.seat))
              FROM chat_members m WHERE m.channel_id = chat_channels.channel_id AND m.left_at IS NULL), 0),
    COALESCE((SELECT MAX(instr('ABCDEFGHIJKLMNOPQRSTUVWXYZ', t.assignee_seat))
              FROM chat_thread_tasks t JOIN chat_threads h ON h.thread_id = t.thread_id
              WHERE t.channel_id = chat_channels.channel_id AND h.status = 'ACTIVE'
                AND t.state IN ('PENDING', 'DELIVERED')), 0)
);

-- 仅保留已删除频道的编号，避免旧邀请让新成员误入另一个频道。
CREATE TABLE IF NOT EXISTS chat_retired_channels (
    channel_id VARCHAR(128) NOT NULL DEFAULT '' PRIMARY KEY
);

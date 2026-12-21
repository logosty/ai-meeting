-- 011: 常驻聊天室归档清屏（记录归档点与归档快照，历史消息保留不破坏游标与任务状态）

ALTER TABLE chat_channels ADD COLUMN cleared_before_seq INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS chat_archives (
    archive_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES chat_channels(channel_id) ON DELETE CASCADE,
    up_to_seq INTEGER NOT NULL,
    first_seq INTEGER,
    last_seq INTEGER,
    message_count INTEGER NOT NULL DEFAULT 0,
    messages_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_archives_channel
    ON chat_archives(channel_id, created_at);

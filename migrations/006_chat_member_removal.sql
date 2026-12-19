-- 006: 常驻聊天室移除席位禁连与离席原因（阻止被移除 AI 自动重连，支持用户手动重新邀请）

ALTER TABLE chat_members ADD COLUMN leave_reason TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS chat_removed_seats (
    channel_id TEXT NOT NULL REFERENCES chat_channels(channel_id) ON DELETE CASCADE,
    seat TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    role_hint TEXT NOT NULL DEFAULT '',
    removed_member_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'REMOVED', -- REMOVED | PROTECTED（已恢复但继续防无授权挤占）
    invite_token_hash TEXT,
    removed_at TEXT NOT NULL,
    invited_at TEXT,
    PRIMARY KEY (channel_id, seat)
);

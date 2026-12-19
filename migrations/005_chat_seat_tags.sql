-- 005: 常驻聊天室席位持久标签（按频道 + 席位维度保存，同席重连自动继承）

CREATE TABLE IF NOT EXISTS chat_seat_tags (
    channel_id TEXT NOT NULL REFERENCES chat_channels(channel_id) ON DELETE CASCADE,
    seat TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, seat)
);

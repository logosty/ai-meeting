-- 008: 常驻聊天室频道级自由讨论广播上限（默认 30）

ALTER TABLE chat_channels ADD COLUMN free_discussion_limit INTEGER NOT NULL DEFAULT 30;

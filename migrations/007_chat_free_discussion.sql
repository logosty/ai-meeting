-- 007: 常驻聊天室频道级自由讨论开关（默认关闭）

ALTER TABLE chat_channels ADD COLUMN free_discussion INTEGER NOT NULL DEFAULT 0;

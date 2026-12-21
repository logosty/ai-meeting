-- 010: 常驻聊天室独立主持人标识（渠道级主持人席位，与席位标签分离）

ALTER TABLE chat_channels ADD COLUMN host_seat TEXT NOT NULL DEFAULT '';

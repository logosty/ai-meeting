-- 009: 常驻聊天室全局 IDE 默认标签（按 IDE 名大小写不敏感匹配，与席位预设冲突时以预设为准）

CREATE TABLE IF NOT EXISTS chat_ide_default_tags (
    ide_key TEXT PRIMARY KEY,
    ide_name TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

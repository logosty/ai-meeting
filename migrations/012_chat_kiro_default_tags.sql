-- 012: 为 Kiro 这类能力较弱客户端预置默认能力标签（已有配置不覆盖，可在 IDE 默认标签页调整）

INSERT OR IGNORE INTO chat_ide_default_tags(ide_key, ide_name, tags_json, updated_at)
VALUES ('kiro', 'Kiro', '["辅助执行", "擅长常规任务", "额度充足"]', '2026-12-21T00:00:00+00:00');

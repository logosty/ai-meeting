-- 017: 频道允许主持自动拉起开关与成员拉起来源追踪
ALTER TABLE chat_channels ADD COLUMN allow_host_spawn INTEGER NOT NULL DEFAULT 1;
ALTER TABLE chat_members ADD COLUMN spawned_by TEXT NOT NULL DEFAULT '';

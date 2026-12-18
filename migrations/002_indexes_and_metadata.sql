-- 增量迁移：补充房间策略引用与索引，用于验证旧库迁移兼容性

ALTER TABLE rooms ADD COLUMN work_policy_ref TEXT DEFAULT NULL;
ALTER TABLE rooms ADD COLUMN discussion_metadata_json TEXT NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS idx_events_room_vis_seq
    ON events(room_id, visibility, seq);

CREATE INDEX IF NOT EXISTS idx_idempotency_expires
    ON idempotency(expires_at);

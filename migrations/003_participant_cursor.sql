-- 增量迁移：记录每个参会席位最近已送达的公开事件游标，避免未传 cursor 时重复回放全量历史

ALTER TABLE participants ADD COLUMN last_delivered_seq INTEGER NOT NULL DEFAULT 0;

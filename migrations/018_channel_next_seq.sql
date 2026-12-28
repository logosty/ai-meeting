-- 记录频道下一次可用序号，永久删除历史时保留分配进度。
ALTER TABLE chat_channels ADD COLUMN next_seq INTEGER NOT NULL DEFAULT 1;

UPDATE chat_channels
SET next_seq = 1 + COALESCE((
    SELECT MAX(seq) FROM chat_messages
    WHERE chat_messages.channel_id = chat_channels.channel_id
), 0);

-- 写入与推进序号在同一事务，兼容直接插入的消息。
CREATE TRIGGER chat_messages_advance_seq
AFTER INSERT ON chat_messages
BEGIN
    UPDATE chat_channels SET next_seq = NEW.seq + 1
    WHERE channel_id = NEW.channel_id AND next_seq <= NEW.seq;
END;

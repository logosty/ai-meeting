-- 投递状态继续管理领取与重投，执行状态控制暂停和恢复。
ALTER TABLE chat_thread_tasks ADD COLUMN execution_state VARCHAR(24) NOT NULL DEFAULT 'QUEUED';
ALTER TABLE chat_thread_tasks ADD COLUMN priority_seq INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chat_thread_tasks ADD COLUMN after_interrupt VARCHAR(16) NOT NULL DEFAULT 'PAUSED';
ALTER TABLE chat_threads ADD COLUMN parent_task_id VARCHAR(128) NOT NULL DEFAULT '';
CREATE INDEX idx_chat_threads_parent ON chat_threads(parent_task_id, status);

UPDATE chat_thread_tasks SET execution_state = CASE state
    WHEN 'DELIVERED' THEN 'RUNNING' ELSE state END WHERE state <> 'PENDING';

CREATE TRIGGER task_terminal_state AFTER UPDATE OF state ON chat_thread_tasks
WHEN NEW.state IN ('DONE', 'CANCELLED')
BEGIN
    UPDATE chat_thread_tasks SET execution_state = NEW.state WHERE task_id = NEW.task_id;
END;

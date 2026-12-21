-- 004: 常驻多 AI 协作聊天室（支持持续心跳待命、人类总控派活与子任务线程）

CREATE TABLE IF NOT EXISTS chat_channels (
    channel_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_members (
    member_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES chat_channels(channel_id) ON DELETE CASCADE,
    seat TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role_hint TEXT NOT NULL DEFAULT '',
    adapter_type TEXT NOT NULL DEFAULT 'cli',
    binding_hash TEXT NOT NULL,
    last_delivered_seq INTEGER NOT NULL DEFAULT 0,
    empty_waits INTEGER NOT NULL DEFAULT 0,
    last_seen TEXT NOT NULL,
    joined_at TEXT NOT NULL,
    left_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_chat_members_channel_active
    ON chat_members(channel_id, left_at, seat);

CREATE UNIQUE INDEX IF NOT EXISTS udx_chat_members_binding_hash
    ON chat_members(binding_hash);

CREATE TABLE IF NOT EXISTS chat_threads (
    thread_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES chat_channels(channel_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                -- QA | DISCUSS | REVIEW
    topic TEXT NOT NULL,
    target_path TEXT NOT NULL DEFAULT '',
    host_seat TEXT,
    participants_json TEXT NOT NULL DEFAULT '[]',
    phase TEXT NOT NULL,               -- WAITING | INDEPENDENT | DISCUSSION | SYNTHESIZING | DONE
    status TEXT NOT NULL,              -- ACTIVE | DONE | CANCELLED
    round_num INTEGER NOT NULL DEFAULT 1,
    summary_md TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'USER',
    created_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_chat_threads_channel_status
    ON chat_threads(channel_id, status, created_at);

CREATE TABLE IF NOT EXISTS chat_messages (
    channel_id TEXT NOT NULL REFERENCES chat_channels(channel_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    thread_id TEXT REFERENCES chat_threads(thread_id) ON DELETE SET NULL,
    sender_type TEXT NOT NULL,         -- USER | AI | SYSTEM
    sender_seat TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    msg_type TEXT NOT NULL,            -- CHAT | TASK_DISPATCH | OPINION | REVIEW_FINDING | SYNTHESIS | CONCLUSION | SYSTEM
    visibility TEXT NOT NULL DEFAULT 'PUBLIC', -- PUBLIC | PRIVATE
    target_seats_json TEXT NOT NULL DEFAULT '[]',
    content TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_thread
    ON chat_messages(thread_id, seq);

CREATE TABLE IF NOT EXISTS chat_thread_tasks (
    task_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES chat_threads(thread_id) ON DELETE CASCADE,
    channel_id TEXT NOT NULL REFERENCES chat_channels(channel_id) ON DELETE CASCADE,
    assignee_seat TEXT NOT NULL,
    phase TEXT NOT NULL,               -- QA | INDEPENDENT | DISCUSSION | SYNTHESIZING
    round_num INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'PENDING', -- PENDING | DELIVERED | DONE | CANCELLED
    prompt TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_chat_thread_tasks_assignee
    ON chat_thread_tasks(channel_id, assignee_seat, state, created_at);

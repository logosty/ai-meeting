-- AI Meeting 初始数据库结构 (D08)

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rooms (
    room_id TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    topic TEXT NOT NULL,
    mode TEXT NOT NULL,
    template TEXT NOT NULL DEFAULT 'general',
    start_policy TEXT NOT NULL DEFAULT 'all_ready',
    host_seat TEXT NOT NULL DEFAULT 'A',
    status TEXT NOT NULL,
    phase TEXT NOT NULL,
    topic_rev INTEGER NOT NULL DEFAULT 1,
    roster_rev INTEGER NOT NULL DEFAULT 1,
    stage_rev INTEGER NOT NULL DEFAULT 1,
    proposal_rev INTEGER NOT NULL DEFAULT 0,
    review_rev INTEGER NOT NULL DEFAULT 0,
    round_num INTEGER NOT NULL DEFAULT 0,
    vote_round INTEGER NOT NULL DEFAULT 0,
    review_round INTEGER NOT NULL DEFAULT 0,
    stagnation_count INTEGER NOT NULL DEFAULT 0,
    last_progress_fingerprint TEXT NOT NULL DEFAULT '',
    limits_json TEXT NOT NULL DEFAULT '{}',
    active_elapsed_sec REAL NOT NULL DEFAULT 0.0,
    last_resumed_at TEXT,
    absolute_deadline_at TEXT NOT NULL,
    finalizing_deadline_at TEXT,
    outcome TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS udx_rooms_active_code
    ON rooms(code) WHERE status != 'CLOSED';

CREATE TABLE IF NOT EXISTS seats (
    room_id TEXT NOT NULL,
    seat TEXT NOT NULL,
    role TEXT NOT NULL,
    required INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (room_id, seat),
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS participants (
    participant_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    seat TEXT NOT NULL,
    binding_hash TEXT NOT NULL UNIQUE,
    generation INTEGER NOT NULL DEFAULT 1,
    client_join_id TEXT NOT NULL,
    client_label TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    empty_waits INTEGER NOT NULL DEFAULT 0,
    ready_at TEXT,
    last_seen TEXT,
    left_at TEXT,
    FOREIGN KEY (room_id, seat) REFERENCES seats(room_id, seat) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS udx_participants_active_seat
    ON participants(room_id, seat) WHERE left_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS udx_participants_join_id
    ON participants(room_id, client_join_id);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    assignee TEXT NOT NULL,
    stage_rev INTEGER NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    lease_id TEXT,
    expires_at TEXT,
    prompt TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    unknown_reason TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (room_id, assignee) REFERENCES seats(room_id, seat) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tasks_room_assignee_stage
    ON tasks(room_id, assignee, stage_rev, state);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (room_id, task_id),
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS events (
    room_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    actor TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'PUBLIC',
    target_seat TEXT,
    reply_to INTEGER,
    content_json TEXT NOT NULL DEFAULT '{}',
    ref TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (room_id, seq),
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS drafts (
    room_id TEXT NOT NULL,
    topic_rev INTEGER NOT NULL,
    roster_rev INTEGER NOT NULL,
    seat TEXT NOT NULL,
    body_json TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'PRIVATE',
    created_at TEXT NOT NULL,
    PRIMARY KEY (room_id, topic_rev, roster_rev, seat),
    FOREIGN KEY (room_id, seat) REFERENCES seats(room_id, seat) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS proposals (
    room_id TEXT NOT NULL,
    topic_rev INTEGER NOT NULL,
    proposal_rev INTEGER NOT NULL,
    digest TEXT NOT NULL,
    body_json TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'PUBLIC',
    author_seat TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (room_id, topic_rev, proposal_rev),
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ballots (
    room_id TEXT NOT NULL,
    topic_rev INTEGER NOT NULL,
    proposal_rev INTEGER NOT NULL,
    vote_round INTEGER NOT NULL,
    seat TEXT NOT NULL,
    choice TEXT NOT NULL,
    reason TEXT NOT NULL,
    conditions_json TEXT NOT NULL DEFAULT '[]',
    visibility TEXT NOT NULL DEFAULT 'PRIVATE',
    created_at TEXT NOT NULL,
    PRIMARY KEY (room_id, topic_rev, proposal_rev, vote_round, seat),
    FOREIGN KEY (room_id, seat) REFERENCES seats(room_id, seat) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS issues (
    room_id TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'P2',
    state TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    symbol_or_line TEXT NOT NULL DEFAULT '',
    trigger_cond TEXT NOT NULL DEFAULT '',
    impact TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    suggestion TEXT NOT NULL DEFAULT '',
    source_rev INTEGER NOT NULL DEFAULT 1,
    dispute_count INTEGER NOT NULL DEFAULT 0,
    consecutive_rebuts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (room_id, issue_id),
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS issue_events (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    content_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (room_id, issue_id) REFERENCES issues(room_id, issue_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS snapshots (
    room_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    baseline_commit TEXT NOT NULL,
    head_commit TEXT NOT NULL,
    scope_complete INTEGER NOT NULL DEFAULT 1,
    manifest_json TEXT NOT NULL,
    unreadable_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    PRIMARY KEY (room_id, snapshot_id),
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS checks (
    check_run_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    check_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'VERIFIED',
    status TEXT NOT NULL,
    exit_code INTEGER,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary_text TEXT NOT NULL DEFAULT '',
    config_digest TEXT NOT NULL,
    FOREIGN KEY (room_id, snapshot_id) REFERENCES snapshots(room_id, snapshot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS approvals (
    room_id TEXT NOT NULL,
    review_rev INTEGER NOT NULL,
    snapshot_id TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    decision TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (room_id, review_rev, snapshot_id, reviewer),
    FOREIGN KEY (room_id, snapshot_id) REFERENCES snapshots(room_id, snapshot_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS policies (
    policy_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS authorizations (
    auth_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    topic_rev INTEGER NOT NULL,
    proposal_rev INTEGER NOT NULL,
    work_policy_ref TEXT NOT NULL,
    canonical_root TEXT NOT NULL,
    allowed_paths_json TEXT NOT NULL DEFAULT '[]',
    required_checks_json TEXT NOT NULL DEFAULT '[]',
    granted_by TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS workspace_locks (
    canonical_root TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    holder_seat TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reports (
    report_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    rendered_md TEXT NOT NULL,
    facts_json TEXT NOT NULL DEFAULT '{}',
    host_notes_json TEXT NOT NULL DEFAULT '{}',
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    FOREIGN KEY (room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS deliveries (
    report_id TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    room_id TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    claimed_at TEXT,
    ack_at TEXT,
    display_status TEXT NOT NULL DEFAULT 'GENERATED',
    PRIMARY KEY (report_id, participant_id),
    FOREIGN KEY (report_id) REFERENCES reports(report_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS idempotency (
    principal_scope TEXT NOT NULL,
    request_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    room_id TEXT,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (principal_scope, request_id)
);

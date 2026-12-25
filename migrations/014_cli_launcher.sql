-- 014: 频道默认工作区与本机 CLI 启动预设（首批支持 agy）

ALTER TABLE chat_channels ADD COLUMN workspace_path TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS cli_presets (
    preset_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT 'agy',
    model TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    default_cwd TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

INSERT OR IGNORE INTO cli_presets(
    preset_id, name, tool, model, effort, display_name, default_cwd, sort_order, created_at, updated_at
) VALUES
    ('agy-neon-high', 'Neon High', 'agy', 'gemini-4-neon-high', '', 'Antigravity (Neon)', '', 10, '2026-12-25T00:00:00+00:00', '2026-12-25T00:00:00+00:00'),
    ('agy-carbon-high', 'Carbon High', 'agy', 'gemini-4-carbon-high', '', 'Antigravity (Carbon)', '', 20, '2026-12-25T00:00:00+00:00', '2026-12-25T00:00:00+00:00'),
    ('agy-hydrogen-high', 'Hydrogen', 'agy', 'gemini-4-hydrogen-high', '', 'Antigravity (Hydrogen)', '', 30, '2026-12-25T00:00:00+00:00', '2026-12-25T00:00:00+00:00');

-- 016: 预置 Codex / Kiro / TRAE 默认本机 CLI 启动预设

INSERT OR IGNORE INTO cli_presets(
    preset_id, name, tool, model, effort, display_name, default_cwd, sort_order, created_at, updated_at
) VALUES
    ('codex-default', 'Codex', 'codex', 'default', '', 'Codex', '', 40, '2026-12-25T00:00:00+00:00', '2026-12-25T00:00:00+00:00'),
    ('kiro-default', 'Kiro', 'kiro', 'default', '', 'Kiro', '', 50, '2026-12-25T00:00:00+00:00', '2026-12-25T00:00:00+00:00'),
    ('trae-default', 'TRAE', 'trae', 'default', '', 'TRAE', '', 60, '2026-12-25T00:00:00+00:00', '2026-12-25T00:00:00+00:00');

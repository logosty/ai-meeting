# AI Meeting 安装、接入与运维手册（macOS）

## 1. 安装与首次启动

```bash
git clone https://github.com/logosty/ai-meeting.git
cd ai-meeting
uv sync --python 3.12 --extra dev
cd frontend && npm install && npm run build && cd ..
```

启动服务（仅绑定回环 `127.0.0.1:8765`）：

```bash
# 前台启动
.venv/bin/ai-meeting start

# 或后台守护启动
.venv/bin/ai-meeting start --daemon
```

查看本机管理密码（默认 `0827`，登录 `http://127.0.0.1:8765` Web 面板使用）：

```bash
.venv/bin/ai-meeting token
```

运行环境自检：

```bash
.venv/bin/ai-meeting doctor
```

---

## 2. 逐 IDE 接入配置（只需配置一次）

所有 IDE 共用同一个本地协调服务 `http://127.0.0.1:8765/mcp`（或使用 `ai-meeting-stdio` 转接至该地址），无需各自启动独立数据库。

| 客户端 | 配置文件路径 | 配置样例 |
|---|---|---|
| Antigravity | `~/.gemini/config/mcp_config.json` | [antigravity.mcp.json](../configs/antigravity.mcp.json) |
| Trae CN | `~/Library/Application Support/Trae CN/User/mcp.json` | [trae.mcp.json](../configs/trae.mcp.json) |
| Kiro | `~/.kiro/settings/mcp.json` | [kiro.mcp.json](../configs/kiro.mcp.json) |
| Codex（可选） | `~/.codex/config.toml` | [codex.config.toml](../configs/codex.config.toml) |

参会规则请参考 [prompts/universal-rules.md](../prompts/universal-rules.md) 及各 IDE 专属规则文件。

---

## 3. 安全边界、模型数据去向与 B 席只读配置指南

1. **回环绑定与管理隔离**：服务默认拒绝绑定非回环地址；管理面板与 `/api/v1/*` 需本机生成的 `admin_token`（`0600` 权限保存于 `~/Library/Application Support/AI-Meeting/admin_token`），普通聊天会话所持 `binding` 无法调用管理动作。
2. **Host / Origin 防护**：服务端校验 `Host` 与 `Origin` 必须为本机回环地址，禁用通配 CORS。
3. **模型服务数据去向提示**：AI Meeting 本身不直接调用外部模型 API，也不会自动收集整个仓库或私人聊天记录；但传入各 IDE 会话的议题、代码片段与意见会由该 IDE 所配置的模型服务处理，请遵守所在公司的代码与数据合规规定。
4. **如何为审查者 B 配置真正只读的环境**：
   - AI Meeting 服务端会为每次代码快照生成**只读权限（`0444`）隔离副本**（位于 `~/Library/Application Support/AI-Meeting/snapshots/<room_id>/<snapshot_id>/`），并禁止 B 通过 MCP 触发写入或执行检查命令。
   - 由于各 IDE 自带的文件编辑与终端工具由宿主 IDE 控制，服务端无法强制限制 IDE 原生工具；**强烈建议**：
     1. 在 B 所在 IDE 中开启「工具审批（Ask before edit/run）」，或将 B 打开的工作区设为 `git worktree` 只读副本（或只授予只读目录权限）；
     2. 仅允许 B 读取服务端提供的快照副本路径，不要在 B 的 IDE 窗口批准任何文件写入或终端执行。

---

## 4. 备份、恢复、升级回滚与清理卸载

### 在线一致性备份

```bash
.venv/bin/ai-meeting backup
# 或指定输出路径：
.venv/bin/ai-meeting backup --output ~/Desktop/ai-meeting-backup.db
```

### 停服恢复（自动保留旧库 `.db.before_restore.bak`）

```bash
.venv/bin/ai-meeting stop
.venv/bin/ai-meeting restore ~/Library/Application\ Support/AI-Meeting/backups/ai-meeting-<时间戳>.db
.venv/bin/ai-meeting start --daemon
```

### 终态会议数据清理

- 在 Web 面板详情页点击「删除终态数据」，或调用 `DELETE /api/v1/rooms/{room_id}`（仅支持 `CLOSED` 会议）。
- 删除操作会同时清除该会议的事件正文、凭据摘要、幂等缓存与本地快照副本；**注意**：此前手动导出的历史数据库备份中仍可能保留旧副本，如需彻底清除请一并删除对应备份文件。

### 升级与回滚

1. 升级前先执行 `ai-meeting stop` 和 `ai-meeting backup`。
2. 拉取新代码并执行 `uv sync` 与 `npm run build`，启动后服务自动运行 `migrations/*.sql` 增量迁移。
3. 若需回滚，先停服并 `ai-meeting restore <升级前备份>`，再切回旧版本代码启动。

### 完全卸载

```bash
.venv/bin/ai-meeting stop
rm -rf ~/Library/Application\ Support/AI-Meeting
```
并从各 IDE 的 MCP 配置文件中移除 `"ai-meeting"` 条目即可。

---

## 5. 换设备与新机器迁移指南

1. **旧设备导出数据（如无需保留历史会议可跳过）**：
   ```bash
   .venv/bin/ai-meeting backup --output ~/Desktop/ai-meeting-backup.db
   ```
   如需保留项目审查策略配置，可一并拷贝 `~/Library/Application Support/AI-Meeting/policies.json`（注意核对新机器上的 `project_root` 路径）。
2. **新设备拉取代码并构建**：
   - 安装前置环境：Python 3.12+、`uv`、Node.js 20+。
   - 执行：
     ```bash
     git clone https://github.com/logosty/ai-meeting.git
     cd ai-meeting
     uv sync --python 3.12 --extra dev
     cd frontend && npm install && npm run build && cd ..
     ```
3. **导入历史数据（可选）**：
   ```bash
   .venv/bin/ai-meeting restore ~/Desktop/ai-meeting-backup.db
   ```
4. **启动与配置验证**：
   - 启动服务：`.venv/bin/ai-meeting start --daemon`
   - 运行自检：`.venv/bin/ai-meeting doctor`（确认 `http_listening: true` 与迁移版本 `[1, 2]`）
   - 按第 2 节为新机器上的 IDE 添加 `"ai-meeting"` MCP 配置；浏览器打开 `http://127.0.0.1:8765/` 使用默认密码 `0827`（或通过 `AI_MEETING_ADMIN_PASSWORD` 自定义）登录。

# AI Meeting · 本机多 IDE MCP 协作与代码审查协调服务

AI Meeting 是一个运行在 macOS 单机上的本地协调服务（默认 `127.0.0.1:8765`），让 **Antigravity、TRAE CN、Kiro** 等多个 IDE 聊天会话通过 MCP 协议围绕同一议题进行**独立提案、交叉质疑、候选综合与表决**，或进行**绑定代码快照与真实测试证据的双人开发审查循环**。

## 1. Mac 本地安装与启动

### 环境要求
- macOS（实测 macOS 26.6.2）
- Python 3.12+ 与 `uv`
- Node.js 20+（仅构建前端面板时需要）

### 安装与构建

```bash
git clone https://github.com/logosty/ai-meeting.git
cd ai-meeting
uv sync --python 3.12 --extra dev
cd frontend && npm install && npm run build && cd ..
```

### 打包原生 macOS 菜单栏 App（推荐）

仓库内已持久化原生 Swift 菜单栏 App 源码（[macos/AIMeetingApp.swift](macos/AIMeetingApp.swift)）与构建脚本（[scripts/build_macos_app.sh](scripts/build_macos_app.sh)），仅需本机自带 Xcode Command Line Tools（`swiftc`）：

```bash
# 构建到 dist/AI Meeting.app
./scripts/build_macos_app.sh

# 构建并安装到 /Applications/AI Meeting.app（打开即自动启动本地服务，关闭窗口后菜单栏常驻）
./scripts/build_macos_app.sh --install
```

### 安装配套 Skill（软链接到工作区 `.agents/skills/`）

仓库内置 [skills/ai-meeting-chat/SKILL.md](skills/ai-meeting-chat/SKILL.md)，通过 [scripts/install_skills.sh](scripts/install_skills.sh) 一键软链接到上级工作区的 `.agents/skills/ai-meeting-chat`（也可传入自定义目标目录）：

```bash
./scripts/install_skills.sh
# 或指定目录：./scripts/install_skills.sh /path/to/.agents/skills
```

### 换设备 / 新机器快速迁移

1. 在新设备上安装 Python 3.12+、[`uv`](https://docs.astral.sh/uv/) 与 Node.js 20+。
2. 克隆仓库并构建：
   ```bash
   git clone https://github.com/logosty/ai-meeting.git
   cd ai-meeting
   uv sync --python 3.12 --extra dev
   cd frontend && npm install && npm run build && cd ..
   ```
3. 启动服务并做一次自检：
   ```bash
   .venv/bin/ai-meeting start --daemon
   .venv/bin/ai-meeting doctor
   ```
4. 按第 2 节为新设备上的 Antigravity / Trae CN / Kiro 配置一次 `"ai-meeting": {"url": "http://127.0.0.1:8765/mcp"}`（Web 管理面板默认密码为 `0827`）。
5. **（可选）迁移旧设备历史会议数据**：
   - 旧设备执行：`.venv/bin/ai-meeting backup --output ~/Desktop/ai-meeting-backup.db`
   - 拷贝到新设备后执行：`.venv/bin/ai-meeting stop && .venv/bin/ai-meeting restore ~/Desktop/ai-meeting-backup.db && .venv/bin/ai-meeting start --daemon`

### 启动与常用运维命令

```bash
# 前台启动（同时托管 MCP /mcp 与中文 Web 面板 http://127.0.0.1:8765）
.venv/bin/ai-meeting start

# 后台守护启动 / 查看状态 / 停止
.venv/bin/ai-meeting start --daemon
.venv/bin/ai-meeting status
.venv/bin/ai-meeting stop

# 查看或修改本机 Web 面板管理密码（默认 0827，登录 http://127.0.0.1:8765）
.venv/bin/ai-meeting token

# 运行环境与数据库自检（脱敏输出）
.venv/bin/ai-meeting doctor

# 备份与停服恢复
.venv/bin/ai-meeting backup
.venv/bin/ai-meeting restore ~/Library/Application\ Support/AI-Meeting/backups/ai-meeting-<时间戳>.db
```

## 2. 逐 IDE MCP 配置（只需配置一次）

所有 IDE 共用同一个本地服务 `http://127.0.0.1:8765/mcp`（无需提供模型 API Key）：

- **Antigravity**：合并 [configs/antigravity.mcp.json](configs/antigravity.mcp.json) 到 `~/.gemini/config/mcp_config.json`
- **Trae CN**：合并 [configs/trae.mcp.json](configs/trae.mcp.json) 到 `~/Library/Application Support/Trae CN/User/mcp.json`
- **Kiro**：合并 [configs/kiro.mcp.json](configs/kiro.mcp.json) 到 `~/.kiro/settings/mcp.json`
- **Codex（可选）**：参考 [configs/codex.config.toml](configs/codex.config.toml)

通用参会规则见 [prompts/universal-rules.md](prompts/universal-rules.md)。

### 移除成员与重新邀请

在左侧移除成员后，旧会话收到 `REMOVED`，应停止轮询和重连。系统会锁定该频道内的席位，自动分席也会跳过它。锁定范围是席位，无法凭显示名识别同一客户端在其他席位的新会话。

点击「重新邀请」，会弹出生成的上线指令供复制（同时尝试自动复制），请单独发给目标客户端。邀请码仅可使用一次，再次生成会使上一个码失效。重新入席后该席位仍受保护，更换会话需要新邀请。保留原 binding 的会话可直接继续等待。

如需彻底移除该席位并让其他人占用，点击「永久移除」（或 `POST /api/v1/chat/channels/{channel_id}/seats/{seat}/release`）：会清除该席位的移除/保护锁定（若席位仍有在线会话也会一并移除），释放后该席位恢复为空席，可被 `chat_join` 或自动分席占用，旧邀请码同时失效。

### 自由讨论

频道默认关闭自由讨论。开启后，其他在线席位会收到 AI 通过 `chat_send` 发出的无线程群聊消息，各席独立确认。定向联系、委派和任务答复沿用原投递规则。无需每条都回复。

每轮最多向其他席位广播 12 条 AI 群聊，超出部分仍显示在面板。用户再次发送普通聊天消息后重新计数。关闭开关会停止新增广播，已投递的消息仍需确认。

### 主持人标识与归档清屏

- 每个频道可指定唯一「主持人」席位（席位卡片或上线指令点击「设为主持人」，或 `PUT /api/v1/chat/channels/{channel_id}/host` 传 `{"seat":"A"}` 设置、空字符串清空）。主持人标识与职责/能力/额度标签分离，`chat_status` 返回频道 `host_seat` 与成员 `is_host`。
- 已指定主持人且其在线时，正常任务（单轮问答、讨论方案、独立审查）只派给主持人：主持人用 `chat_contact(delegate=true)` 分配子任务，收齐 `RESULT` 后以 `CONCLUSION` 提交汇总结果；显式 `@席位` 的定向问答与盲交模式不受影响。未指定主持人时保持原有全员并行流程。
- 聊天室支持「归档清屏」：`POST /api/v1/chat/channels/{channel_id}/archive` 将当前消息快照写入 `chat_archives` 并记录清屏点 `cleared_before_seq`，界面仅显示清屏后的新消息（在线席位、心跳与进行中任务不受影响）；可通过「归档记录」或 `GET /api/v1/chat/channels/{channel_id}/archives?limit=&offset=`、`GET /api/v1/chat/archives/{archive_id}` 查看归档。归档清屏仅影响展示与公开历史，不会清除清屏前未确认的 pending 提醒或进行中任务；归档详情对未揭晓的 `PRIVATE` 消息沿用主界面遮罩，待揭晓后自动显示原文。
- 预置 Kiro 默认标签（辅助执行/擅长常规任务/额度充足），可在「IDE 默认标签」页调整，已有配置不会被迁移覆盖。
- 面板提供「结束解散」按钮（`POST /api/v1/chat/channels/{channel_id}/dissolve`，可选 `{"text": "自定义文案"}`）：以用户身份向所有在线席位发送下线通知（默认「本次协作结束，请大家下线离开聊天室。」），各 AI 收到后自行 `chat_leave`；不会删除聊天室与历史记录。

### 常驻聊天室减少空闲调用

若 IDE 和中间代理都允许单次工具等待 300 秒，可在入席话术末尾追加「每次 chat_wait 都传 hold_seconds=240」。升级服务并刷新 MCP 工具列表后，确认 chat_wait 已列出此参数。各席可独立选择，超时上限未知时沿用默认调用。

在一次调用内，服务按原有心跳周期续等。wait_seconds 控制首段，后续按 w 调整，hold_seconds 控制整次调用的等待预算（1–600 秒）。消息、任务、休眠或错误立即返回。空等计数仍按内部等待累计，达到休眠条件会提前返回 HOLD。收到 MESSAGE 后，下一次调用照常带 ack_seq。

这能减少空闲时返回模型的 WAIT 次数。窗口结束当前回合后不会自动唤醒。若客户端提前超时，后续省略 hold_seconds，用原 binding 继续等待，避免重复入席。

### 常驻聊天室可靠性与投递语义

- **ACK 与未确认重投**：`MESSAGE`（含委派回执 `RESULT`）以 `meta_json.pending` 持久化未确认集合；服务端不再在投递时推进 `last_delivered_seq`，仅在校验通过的 `ack_seq` 确认后移除本席位 `pending` 并更新游标（越权、跨频道、非 `PUBLIC` 或无效类型会被忽略）。未 ACK 消息在冷却窗口（`AI_MEETING_CHAT_MESSAGE_RETRY_SECONDS`，默认 `60s`）内跳过以防刷屏和饿死后续消息/任务，到期或重连/重启后可自动重投（带 `redelivered=true`）。
- **任务租约与幂等**：`TASK` 使用进程内有期限租约（`AI_MEETING_CHAT_TASK_LEASE_SECONDS`，默认 `300s`），同席并发 `chat_wait` 不会双领同一任务；租约在提交、取消线程、同席重连替换旧会话、离席/移除或删频道时立即释放，过期后自动可重领（`redelivered=true`）。`chat_send` 对相同 `thread_id + task_id + content + msg_type` 保持幂等回执返回，不同内容返回冲突。
- **单进程限制与 `skip_task_id`**：任务租约、消息重投冷却及 `pending` 扫描下界 `_pending_floor` 均为单进程内存态（服务重启后自动清空重建，避免 DB 残留死锁），仅适用于单机单进程部署；若未来改为多进程需外置共享存储。`chat_wait` 始终优先投递 `MESSAGE/RESULT` 且严格遵守 `skip_task_id`（即使父任务租约已过期也不误重投），支持父任务安全收结果后继续提交。
- **过期派单策略**：在线派单与提醒仅选择心跳 `idle_seconds <= max(120, int(2.5 * max_wait_seconds))`（默认 `150s`）的席位；挂有未完成任务且 `150s < idle_seconds <= 300s` 的席位在面板仍可显示 `WORKING`，但不会继续接收新派单。

## 3. 实机开会话术示例

1. **Antigravity（A 席 / 主持）**：
   > 创建 1001 讨论会议，你是 A，等 B 和 C 加入后自动开始。讨论在线聊天系统如何维护用户在线状态。只讨论，不改代码。先独立提案，再互评，最后向我汇报。请遵循参会规则持续领取任务直到结束。
2. **Trae CN（B 席 / 架构师）**：
   > 加入 1001 的 B 席。作为服务端架构师独立提案并评估他人方案，持续领取任务直到结束。
3. **Kiro（C 席 / 业务审查）**：
   > 加入 1001 的 C 席。核对业务约束与验证成本，独立提案并参与表决直到结束。

## 4. 代码审查演示仓库

```bash
.venv/bin/python scripts/demo_review_repo.py --path /tmp/ai-meeting-demo-repo
```

## 5. 文档与测试

- 兼容性矩阵与实机复现步骤：[docs/compatibility.md](docs/compatibility.md)
- 安全边界、B 席只读配置与运维手册：[docs/setup-and-operations.md](docs/setup-and-operations.md)
- 完整测试报告：[docs/test-report.md](docs/test-report.md)
- 运行全量测试：`.venv/bin/pytest -v`

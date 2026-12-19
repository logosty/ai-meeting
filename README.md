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

### 常驻聊天室减少空闲调用

若 IDE 和中间代理都允许单次工具等待 300 秒，可在入席话术末尾追加「每次 chat_wait 都传 hold_seconds=240」。升级服务并刷新 MCP 工具列表后，确认 chat_wait 已列出此参数。各席可独立选择，超时上限未知时沿用默认调用。

在一次调用内，服务按原有心跳周期续等。wait_seconds 控制首段，后续按 w 调整，hold_seconds 控制整次调用的等待预算（1–600 秒）。消息、任务、休眠或错误立即返回。空等计数仍按内部等待累计，达到休眠条件会提前返回 HOLD。收到 MESSAGE 后，下一次调用照常带 ack_seq。

这能减少空闲时返回模型的 WAIT 次数。窗口结束当前回合后不会自动唤醒。若客户端提前超时，后续省略 hold_seconds，用原 binding 继续等待，避免重复入席。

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

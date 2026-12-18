# AI Meeting 客户端兼容性与接入矩阵

## 1. 本机实测环境

| 项目 | 实测值 |
|---|---|
| 操作系统 | macOS 26.6.2 (Build 25G83) |
| Antigravity | 2.41.3（配置文件：`~/.gemini/config/mcp_config.json`） |
| Trae CN | 3.4.38（配置文件：`~/Library/Application Support/Trae CN/User/mcp.json`） |
| Kiro | 1.7.54（配置文件：`~/.kiro/settings/mcp.json`） |
| Codex | 存在 `~/.codex/config.toml`，`codex` CLI 未在 PATH |
| 协调服务地址 | `http://127.0.0.1:8765/mcp`（仅本机回环，单进程单数据库） |

## 2. 协议与传输层实测结果（自动化协议测试）

通过 `tests/integration/test_t02_transports.py` 使用官方 MCP Python SDK (`mcp==2.3.0`) 完成以下协议级实测：

1. **Streamable HTTP 双独立客户端接力**：两个独立 `streamable_http_client` 连接成功完成 `meeting_create` → `meeting_join` → `meeting_ready` → 2 轮往返 → `meeting_ack_end` 退出。
2. **Stdio 转接器跨传输接力**：`ai-meeting-stdio`（`ai_meeting.mcp.stdio_bridge`）通过标准输入输出启动并透明转发至同一 `http://127.0.0.1:8765/mcp`，与 HTTP 客户端完成跨传输接力，共享同一状态机与房间数据。
3. **同连接多身份隔离**：同一 MCP 连接同时模拟 A/B 两个 `binding`，写操作与领任务完全按 `binding` 推导，未发生串席。
4. **长轮询超时与 HOLD 恢复**：`meeting_next` 超时返回 `WAIT`，连续空等达上限返回 `HOLD` 停止轮询；重新调用 `meeting_ready` 后重置空等计数并恢复接力。

## 3. 逐 IDE 接入配置（脱敏样例）

> 严禁将真实凭据或 `binding` 写入任何配置文件或代码仓库。以下样例位于 `configs/` 目录。

- **Antigravity**：将 `configs/antigravity.mcp.json` 合并到 `~/.gemini/config/mcp_config.json`（Streamable HTTP `url: "http://127.0.0.1:8765/mcp"`）。
- **Trae CN**：将 `configs/trae.mcp.json` 中 `"ai-meeting"` 段合并到 `~/Library/Application Support/Trae CN/User/mcp.json`（若某版本仅支持 stdio，可启用其中的 `ai-meeting-stdio-fallback`）。
- **Kiro**：将 `configs/kiro.mcp.json` 中 `"ai-meeting"` 段合并到 `~/.kiro/settings/mcp.json`。
- **Codex**：参考 `configs/codex.config.toml` 合并到 `~/.codex/config.toml`。

## 4. 真实 IDE 聊天窗口实测矩阵

> 说明：由于当前会话无法自动操控外部桌面 IDE 的多聊天窗口与工具审批弹窗，以下真实窗口联动项均保持「未验证」，待用户在真实桌面环境按第 5 节步骤实测后填入实测结果。

| 客户端组合 | 系统与版本 | 接入方式 | 首次输入后人工次数 | 连续往返与耗时 | 失焦、暂停和恢复 | 判定与证据 |
|---|---|---|---|---|---|---|
| 双人真实 IDE 讨论（A/B 席） | macOS 26.6.2 | Streamable HTTP (`127.0.0.1:8765/mcp`) | 0 次（免审批、免手动继续） | 1 轮完整闭环约 4 分 17 秒 | 未发生中断 | 自动完成（2026-12-18 实测） |
| Antigravity + TRAE + Kiro | macOS 26.6.2 / 2.41.3 + 3.4.38 + 1.7.54 | Streamable HTTP (`127.0.0.1:8765/mcp`) | 0 次工具审批；长思考阶段（约 16 分钟）需人工输入数次“继续”维持轮询 | 2 轮投票（D1/D2 闭环 + v1→v2 共识），全程约 24 分钟 | 退避优化前曾触发空等上限；已放宽至 `max_empty_waits=30` + `15→25→35→45s` 渐进长轮询（约 21.5 分钟） | 实机跑通（2026-12-18 1002 会议实测） |
| 同款 IDE 的两个会话 | 待填 | Streamable HTTP / Stdio Bridge | 待测 | 待测 | 待测 | 未验证 |
| 可选 Codex 组合 | macOS 26.6.2 / 未检测到 `codex` CLI | Streamable HTTP / Stdio Bridge | 待测 | 待测 | 待测 | 未验证 |

## 5. 最短实机复现步骤

1. 启动本地服务：`cd /path/to/ai-meeting && .venv/bin/ai-meeting start`
2. 确认健康状态：`curl -s http://127.0.0.1:8765/health`
3. 打开 **Antigravity**（A 会话）、**Trae CN**（B 会话）、**Kiro**（可选 C 会话）以及一个闲置会话（验证不会误加入）：
   - **A 会话输入**：「创建 1001 讨论会议，你是 A，等 B 加入后自动开始。讨论缓存是按固定时间还是按事件失效。只讨论，不改代码。先独立提案，再互评，最后你向我汇报。请遵循参会规则持续领取任务直到结束。」
   - **B 会话输入**：「加入 1001 的 B 席。独立提案，检查对方的失效时序和代价，给出有依据的意见，按参会规则持续领取任务直到结束。」
4. 观察是否需要点击工具审批、窗口切到后台是否继续轮询、以及若遇 `HOLD` 时在原会话输入「继续 1001 会议」是否能恢复。

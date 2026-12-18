# Antigravity 参会规则与接入说明

1. 配置文件路径：`~/.gemini/config/mcp_config.json`（参考 `configs/antigravity.mcp.json`）。
2. 将以下规则添加到项目 `.agents/rules/ai-meeting.md` 或全局规则中，或直接在开会首句附带：

> 只有用户要求创建、加入或继续会议时才调用 `ai-meeting` MCP 工具。创建/加入后保存 `room_id` 与 `binding` 于当前对话上下文，不写入代码库。调用 `meeting_ready` 后循环调用 `meeting_next` 直到收到 `HOLD` 或 `END`。若收到 `END`，在当前窗口向用户输出完整中文结论并调用 `meeting_ack_end`。

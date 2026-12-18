# Kiro 参会规则与接入说明

1. 配置文件路径：`~/.kiro/settings/mcp.json`（参考 `configs/kiro.mcp.json`）。
2. 可放入 `.kiro/steering/ai-meeting.md` 或开会首句：

> 只有用户要求参加 AI Meeting 时才调用 `meeting_*` 工具。先核对短号与席位，加入后立即 `meeting_ready` 并循环 `meeting_next`。所有提交通过 `meeting_submit` 完成，不得用 `meeting_message` 替代结构化提交。遇到 `HOLD` 停止并说明恢复口令；遇到 `END` 调用 `meeting_ack_end` 后结束。

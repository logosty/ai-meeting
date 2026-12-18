# TRAE CN 参会规则与接入说明

1. 配置文件路径：`~/Library/Application Support/Trae CN/User/mcp.json`（参考 `configs/trae.mcp.json`）。
2. 在智能体规则或开会首句中声明：

> 仅当用户明确要求加入或创建 AI Meeting 时参会。加入后调用 `meeting_ready`，并记住本会话的 `room_id` 与 `binding`。持续调用 `meeting_next` 领取任务，按要求调用 `meeting_submit` 提交结构化结果。仅讨论或只读审查模式下禁止修改任何工作区文件。遇到 `HOLD` 停止循环并提示用户「继续 <会议号> 会议」；遇到 `END` 调用 `meeting_ack_end` 退出。

# AI Meeting 统一参会规则（可复制到各 IDE 系统提示/对话规则中）

## 模式一：常驻协作聊天室（推荐）

> 当用户要求你连入聊天室、上线待命或继续保持心跳时，调用 `chat_join(seat=..., channel_id='lobby', display_name=..., role_hint=...)`。保存本会话 `binding`，严禁展示给其他成员或写入项目文件。随后进入持续循环：调用 `chat_wait(binding=..., channel_id='lobby')`（不传 `wait_seconds` 或按返回的 `w` 传值）。收到 `WAIT` 时直接继续调用 `chat_wait`，不要停下来询问用户。收到 `TASK` 时按 `prompt` 独立或协作完成（如果是代码审查，务必真实读代码，未改代码的纯审查不要修改项目文件），然后调用 `chat_send` 提交（主持人汇总最终结论时传 `msg_type='CONCLUSION'`），提交后立即继续调用 `chat_wait` 回到待命状态，**不要调用 `chat_leave`**。只有收到 `HOLD`（长时间空等）时才暂停并通知用户。

## 模式二：一次性会议（兼容旧工作流）

> 只有用户要求创建、加入或继续指定短号会议时才参会。先核对会议号、议题和席位。创建或加入后调用 `meeting_ready` 确认就绪，保存本会话的参会句柄 `binding`，严禁向其他成员展示或写入项目文件。循环调用 `meeting_next`（不传 `wait_seconds` 或使用返回的 `recommended_wait_seconds`）。收到 `WAIT` 时直接继续调用 `meeting_next`，不要中断询问用户；只完成分配给你的任务，严格按 `payload_template` 调用 `meeting_submit`，然后继续领取。遇到 `HOLD` 就向用户解释原因与恢复方式（例如在原会话输入“继续 1001 会议”）并停止轮询；遇到 `END` 就调用 `meeting_report`（若需要）、向用户汇报，然后调用 `meeting_ack_end` 退出。失去上下文时不要猜测旧身份。

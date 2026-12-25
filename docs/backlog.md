# AI Meeting 后续优化清单

记录已评估但暂不立即动工的优化项与关键验证结论。

## P1：托管 CLI 升级 `agy acp` 支持轮内软停止与中途改派即时接续

- **背景**：当前托管会话使用 `agy --input-format stream-json --output-format stream-json`，仅按 NDJSON 行顺序执行，不支持轮内软停止。任务中途收到分工调整时，需要等旧任务跑完才会读取新指令；手动点击成员卡片「停止」也会回收并重启子进程。
- **实测结论（`agy` v1.6.4）**：
  - `agy acp --dangerously-skip-permissions` 支持标准 JSON-RPC 方法：`initialize`、`session/new`、`session/set_model`、`session/prompt`、`session/cancel`。
  - 在真实执行 `run_command` 期间发送 `session/cancel` 通知，约 30ms 即返回 `stopReason: "cancelled"`，进程不退出、会话不重启。
  - 紧接着在同一会话发送下一轮 `session/prompt`，上下文与 Prompt Cache（实测 `cachedReadTokens: 14650`）完整保留，可直接无缝继续执行。
- **建议分级中断策略**：
  - **L1 必打断**：收到 `dissolve` 结束通知、被移出席位、当前 `TASK` 所属线程被取消。
  - **L2 任务中途定向改派打断**：执行 `TASK` 期间收到来自主持人或用户的定向中途提醒时，并发监听哨兵自动发送 `session/cancel` 软停当前轮次，保留 `pending_task_retry` 并立刻喂入新要求，完成后直接补交原任务。
  - **L3 不打断**：普通非定向聊天、自由讨论旁听、主持人执行期间陆续到达的子席交卷（继续走 `drain_ready_messages` 在本轮结束后批量合并）。
- **顺带收益**：
  - 成员卡片上的「停止」按钮升级为无损软停止（仅停止当前轮次，保留常驻进程与缓存）。
  - 支持同进程内 `session/set_model` 热切换模型。
  - 支持通过 `_meta.antigravity.systemPrompt.append` 注入席位规则。
- **注意事项**：
  - `session/cancel` 只会优雅中止模型当前轮次，不会强杀已经拉起的外部 shell 子进程（如长耗时命令会自然跑完退出）；涉及文件写操作时仍需谨慎控制自动触发边界。

## P2：其他已讨论的后续优化备忘

- **托管 CLI 空闲自动休眠**：席位连续 15～30 分钟无消息时，自动关闭底层 `agy` 子进程释放约 135 MB 内存，席位本身继续留在聊天室 0 消耗待命；下次收到事件时自动通过 `--resume` 恢复原上下文。
- **扩展更多本机 CLI 适配器**：已接入 `codex`（`exec --json` / `exec resume`）、`kiro-cli`（ACP v1，兼容 v2/v3）、`traecli`（`--permission-mode bypass_permissions --yolo acp serve`，安装脚本 `https://trae.cn/trae-cli/install_v2.sh`，企业版全员可用、个人版需 Lite/Pro/Pro+/Ultra 会员）；后续仍可按统一会话接口继续接入 `claude`、`opencode` 等工具。

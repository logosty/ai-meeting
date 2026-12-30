# AI Meeting 后续优化清单

记录已评估但暂不立即动工的优化项与关键验证结论。

已排期的优化项与历次验收记录统一维护在[版本清单](version-checklist.md)。当前规划覆盖 3.15.4 至 3.18.0。

## P1（已完成 v3.13）：托管 CLI 升级 `agy acp` 与 `codex app-server` 支持轮内软停止与分级中断

- **落地情况**：
  - `AgyAdapter` 已迁移至 `agy acp --dangerously-skip-permissions`（复用 `AcpPersistentSession` 的 `session/cancel` 软中断与常驻进程/Prompt Cache 保留，兼容旧预设带强度后缀的模型名）。
  - `CodexAdapter` 已迁移至 `codex app-server`（新增 `CodexAppServerSession`，基于 `initialize` / `thread/start` / `thread/resume` / `turn/start` / `turn/interrupt` 实现常驻低延迟与轮内软中断）。
  - `SeatWorker` 新增并发事件哨兵 `_interrupt_sentinel_loop` 实现分级中断：
    - **L1 必打断**：`dissolve` 结束通知、`REMOVED` 移出、`cancel_thread` 联动中止当前 `TASK`。
    - **L2 定向改派软打断**：执行 `TASK` 期间收到用户或主持人的定向提醒时，自动发送软中断并保留 `pending_task_retry`，立刻接续新指令完成后补交原任务。
    - **L3 不打断**：自由讨论同伴广播与非定向旁听消息继续等本轮结束后批量合并。
  - 新增明确停止入口：桌面端成员卡片「停止」按钮升级为无损软停止；CLI 新增 `am interrupt <seat>`（支持用户与主持人调用）；同时支持主持人按需 `am presets` / `am spawn` / `am dismiss`（受频道「允许主持自动拉起」默认开启开关控制）。
- **注意事项**：
  - `session/cancel` / `turn/interrupt` 只会优雅中止模型当前轮次，不会强杀已经拉起的外部 shell 子进程（如长耗时命令会自然跑完退出）；涉及文件写操作时需结合明确的 `am interrupt` 与 `cancel_thread` 使用。

## P2：其他已讨论的后续优化备忘

- **托管 CLI 空闲自动休眠**：席位连续 15～30 分钟无消息时，自动关闭底层 `agy` 子进程释放约 135 MB 内存，席位本身继续留在聊天室 0 消耗待命；下次收到事件时自动通过 `--resume` 恢复原上下文。
- **扩展更多本机 CLI 适配器**：已接入 `codex`（`exec --json` / `exec resume`）、`kiro-cli`（ACP v1，兼容 v2/v3）、`traecli`（`--permission-mode bypass_permissions --yolo acp serve`，安装脚本 `https://trae.cn/trae-cli/install_v2.sh`，企业版全员可用、个人版需 Lite/Pro/Pro+/Ultra 会员）；后续仍可按统一会话接口继续接入 `claude`、`opencode` 等工具。

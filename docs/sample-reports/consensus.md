# 1001 · 在线聊天系统如何维护用户在线状态

## 结论及状态
- 会议模式：discuss
- 最终状态：CLOSED / 结论判定：**CONSENSUS**
- 版本追踪：topic_rev=1，roster_rev=1，proposal_rev=1，vote_round=1
- 实测票数统计：AGREE: 3

**主持人补充说明**：三方达成一致，建议按此落地。

## 选项和取舍
### 候选版本 v1 (topic_rev=1, sha256=c798cf7b57d7)
采用 WS 心跳 (15s) + Redis Hash 在线状态表 + 断线事件异步清理
- 备选方案：纯长轮询
- 主持人补充取舍：每 15s 一次心跳

## 各席位意见和分歧
- **A 席**（AGREE）：同意
- **B 席**（AGREE）：同意
- **C 席**（AGREE）：同意

## 下一步
- 进入开发
- 残余风险：断网重连抖动

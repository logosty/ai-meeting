"""基于官方 MCP SDK (MCPServer) 的 13 个工具契约注册与统一错误处理。"""

from __future__ import annotations

import uuid
from typing import Any

from mcp.server.mcpserver import MCPServer

from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


def _ensure_id(val: str | None, prefix: str) -> str:
    """未传入幂等/会话标识时自动生成唯一 ID，显式传入时原样保留以兼容幂等重放。"""
    cleaned = (val or "").strip()
    return cleaned if cleaned else f"{prefix}-{uuid.uuid4().hex[:12]}"


def _error_envelope(err: MeetingError, server_time: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": err.code.value,
            "message": err.message,
            "retryable": err.retryable,
            "recovery_action": err.recovery_action,
        },
        "server_time": server_time,
    }


def build_mcp_server(service: Any, chat_service: Any | None = None) -> MCPServer:
    """构建绑定到指定 MeetingService（及可选常驻 ChatRoomService）的 MCPServer 实例。"""
    mcp = MCPServer(
        name="ai-meeting",
        instructions=(
            "本服务支持两种协作模式："
            "1) 常驻聊天室（推荐）：用户要求连入/加入聊天室时调用 chat_join，保存 binding 并循环调用 chat_wait 保持心跳待命；"
            "收到 WAIT 直接继续调用 chat_wait 不要停下问用户；收到 TASK 按要求完成并调用 chat_send 提交，随后立即回到 chat_wait，不要退出。"
            "2) 一次性会议（兼容）：用户明确要求创建或加入某短号会议时调用 meeting_create/meeting_join -> meeting_ready -> meeting_next -> meeting_submit -> meeting_ack_end。"
        ),
    )

    async def _guard(coro: Any) -> dict[str, Any]:
        try:
            return await coro
        except MeetingError as exc:
            return _error_envelope(exc, service.clock.now().isoformat())
        except Exception as exc:  # pragma: no cover - 兜底未知异常避免泄露堆栈
            err = MeetingError(
                ErrorCode.TEMPORARY_UNAVAILABLE,
                f"服务内部错误: {type(exc).__name__}",
                retryable=True,
                recovery_action="请稍后重试或运行 ai-meeting doctor 检查服务状态。",
            )
            return _error_envelope(err, service.clock.now().isoformat())

    @mcp.tool(
        description=(
            "创建新的 AI Meeting 会议并占用主持席位。列出工具不会自动注册。"
            "注意：若需 3 人或 4 人参会，必须在 seats 参数中显式传入全部席位列表（如 A/B/C）；"
            "不传 seats 时默认仅创建 A、B 两席。"
        )
    )
    async def meeting_create(
        code: str,
        topic: str,
        request_id: str | None = None,
        client_join_id: str | None = None,
        mode: str = "discuss",
        template: str = "general",
        seats: list[dict[str, Any]] | None = None,
        self_seat: str = "A",
        start_policy: str = "all_ready",
        limits: dict[str, Any] | None = None,
        work_policy_ref: str | None = None,
        client_label: str = "",
    ) -> dict[str, Any]:
        return await _guard(
            service.create_room(
                request_id=_ensure_id(request_id, "req"),
                client_join_id=_ensure_id(client_join_id, "join"),
                code=code,
                topic=topic,
                mode=mode,
                template=template,
                seats=seats,
                self_seat=self_seat,
                start_policy=start_policy,
                limits=limits,
                work_policy_ref=work_policy_ref,
                client_label=client_label,
            )
        )

    @mcp.tool(description="主动加入指定短号的会议并占领指定席位，返回仅属于本会话的 binding。")
    async def meeting_join(
        code: str,
        seat: str,
        request_id: str | None = None,
        client_join_id: str | None = None,
        client_label: str = "",
    ) -> dict[str, Any]:
        return await _guard(
            service.join_room(
                request_id=_ensure_id(request_id, "req"),
                client_join_id=_ensure_id(client_join_id, "join"),
                code=code,
                seat=seat,
                client_label=client_label,
            )
        )

    @mcp.tool(description="确认本席位已就绪，评估启动条件，或在空等超限后重置空等计数。")
    async def meeting_ready(
        room_id: str,
        binding: str,
        request_id: str | None = None,
        topic_rev: int | None = None,
        roster_rev: int | None = None,
    ) -> dict[str, Any]:
        return await _guard(
            service.ready(
                room_id=room_id,
                binding=binding,
                request_id=_ensure_id(request_id, "req"),
                topic_rev=topic_rev,
                roster_rev=roster_rev,
            )
        )

    @mcp.tool(description="主持席位控制：start、pause、resume、invite（候场邀席）。高权限变更请走管理面板。")
    async def meeting_control(
        room_id: str,
        binding: str,
        action: str,
        request_id: str | None = None,
        reason: str = "",
        seat: str | None = None,
        role: str = "member",
    ) -> dict[str, Any]:
        return await _guard(
            service.control(
                room_id=room_id,
                binding=binding,
                request_id=_ensure_id(request_id, "req"),
                action=action,
                reason=reason,
                seat=seat,
                role=role,
            )
        )

    @mcp.tool(description="查看本场会议状态、缺席成员、版本、预算及恢复说明。")
    async def meeting_status(
        room_id: str,
        binding: str,
    ) -> dict[str, Any]:
        return await _guard(service.status(room_id=room_id, binding=binding))

    @mcp.tool(
        description=(
            "长轮询领取下一步任务或等待/暂停/结束指令。返回 TASK、WAIT、HOLD 或 END。"
            "若不传 wait_seconds，服务端会自动使用渐进退避长轮询（15s→25s→35s→45s）；"
            "收到 WAIT 时请按 recommended_wait_seconds 直接继续调用 meeting_next，不要停下来询问用户，直到收到 TASK、HOLD 或 END。"
        )
    )
    async def meeting_next(
        room_id: str,
        binding: str,
        wait_seconds: int | None = None,
        cursor: int | None = None,
    ) -> dict[str, Any]:
        return await _guard(
            service.next_step(
                room_id=room_id,
                binding=binding,
                wait_seconds=wait_seconds,
                cursor=cursor,
            )
        )

    @mcp.tool(description="延长当前本人持有任务的有效租约。")
    async def meeting_renew(
        room_id: str,
        binding: str,
        task_id: str,
        lease_id: str,
        request_id: str | None = None,
        extend_seconds: int = 180,
    ) -> dict[str, Any]:
        return await _guard(
            service.renew(
                room_id=room_id,
                binding=binding,
                request_id=_ensure_id(request_id, "req"),
                task_id=task_id,
                lease_id=lease_id,
                extend_seconds=extend_seconds,
            )
        )

    @mcp.tool(description="提交当前租约任务的结构化结果。")
    async def meeting_submit(
        room_id: str,
        binding: str,
        task_id: str,
        lease_id: str,
        stage_rev: int,
        kind: str,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        return await _guard(
            service.submit(
                room_id=room_id,
                binding=binding,
                request_id=_ensure_id(request_id, "req"),
                task_id=task_id,
                lease_id=lease_id,
                stage_rev=stage_rev,
                kind=kind,
                payload=payload,
            )
        )

    @mcp.tool(description="发送公开会议消息（可选定向席位与引用序号）。独立提案阶段受限。")
    async def meeting_message(
        room_id: str,
        binding: str,
        text: str,
        request_id: str | None = None,
        target_seat: str | None = None,
        reply_to: int | None = None,
    ) -> dict[str, Any]:
        return await _guard(
            service.post_message(
                room_id=room_id,
                binding=binding,
                request_id=_ensure_id(request_id, "req"),
                text=text,
                target_seat=target_seat,
                reply_to=reply_to,
            )
        )

    @mcp.tool(description="按游标读取本人有权查看的会议历史事件（默认 50 条，上限 100）。")
    async def meeting_history(
        room_id: str,
        binding: str,
        after_seq: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        return await _guard(
            service.history(
                room_id=room_id,
                binding=binding,
                after_seq=after_seq,
                limit=limit,
            )
        )

    @mcp.tool(description="获取已生成的会议报告（默认只返回 rendered_md，传 include_facts=True 可附带结构化 facts）。")
    async def meeting_report(
        room_id: str,
        binding: str,
        report_id: str | None = None,
        include_facts: bool = False,
    ) -> dict[str, Any]:
        return await _guard(
            service.get_report(
                room_id=room_id,
                binding=binding,
                report_id=report_id,
                include_facts=include_facts,
            )
        )

    @mcp.tool(description="主动退出会议并撤销当前参会凭据，非终态关键席离开将触发暂停。")
    async def meeting_leave(
        room_id: str,
        binding: str,
        request_id: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        return await _guard(
            service.leave(room_id=room_id, binding=binding, request_id=_ensure_id(request_id, "req"), reason=reason)
        )

    @mcp.tool(description="确认已领取结束通知或已向用户展示报告，随后停止轮询。")
    async def meeting_ack_end(
        room_id: str,
        binding: str,
        request_id: str | None = None,
        report_id: str | None = None,
        display_status: str = "displayed",
    ) -> dict[str, Any]:
        return await _guard(
            service.ack_end(
                room_id=room_id,
                binding=binding,
                request_id=_ensure_id(request_id, "req"),
                report_id=report_id,
                display_status=display_status,
            )
        )

    # ---------------- 常驻多 AI 协作聊天室工具 ----------------

    if chat_service is not None:

        @mcp.tool(
            description=(
                "连入常驻多 AI 协作聊天室（默认 channel_id='lobby'），占领指定席位并获取本会话 binding。"
                "同一席位重连会自动替换旧会话。拿到 binding 后请立即循环调用 chat_wait 保持心跳待命。"
            )
        )
        async def chat_join(
            seat: str,
            channel_id: str = "lobby",
            display_name: str = "",
            role_hint: str = "",
        ) -> dict[str, Any]:
            return await _guard(
                chat_service.join_channel(
                    seat=seat,
                    channel_id=channel_id,
                    display_name=display_name,
                    role_hint=role_hint,
                )
            )

        @mcp.tool(
            description=(
                "常驻聊天室心跳长轮询。无任务时返回超精简 WAIT（包含建议等待秒数 w）；"
                "收到 WAIT 时请直接继续调用 chat_wait(wait_seconds=w) 不要停下来询问用户，收到 MESSAGE 可直接聊天，下一次 chat_wait 传 ack_seq=消息序号，收到 RESULT 无需再次交卷。"
            )
        )
        async def chat_wait(
            binding: str,
            channel_id: str = "lobby",
            wait_seconds: int | None = None,
            ack_seq: int | None = None,
            skip_task_id: str | None = None,
        ) -> dict[str, Any]:
            return await _guard(
                chat_service.wait_next(
                    channel_id=channel_id,
                    binding=binding,
                    wait_seconds=wait_seconds,
                    ack_seq=ack_seq,
                    skip_task_id=skip_task_id,
                )
            )

        @mcp.tool(
            description=(
                "回复任务时请原样传回 chat_wait 的 thread_id 与 task_id，重试沿用相同参数。支持群聊回复、独立审查意见、交叉评议或主持人最终结论（msg_type='CONCLUSION'）。"
                "提交完成后请立即继续调用 chat_wait 保持在线待命，不要退出聊天室。"
            )
        )
        async def chat_send(
            binding: str,
            content: str,
            channel_id: str = "lobby",
            thread_id: str | None = None,
            task_id: str | None = None,
            msg_type: str = "OPINION",
            conclusion: bool = False,
        ) -> dict[str, Any]:
            return await _guard(
                chat_service.submit_reply(
                    channel_id=channel_id,
                    binding=binding,
                    content=content,
                    thread_id=thread_id,
                    task_id=task_id,
                    msg_type=msg_type,
                    conclusion=conclusion,
                )
            )

        @mcp.tool(description=(
            "向同房间另一席公开发消息，仅提醒对方。delegate=True 委派单轮任务，"
            "对方提交后 chat_wait 自动收到 RESULT 消息。委派不会代替你提交当前任务。"
        ))
        async def chat_contact(
            binding: str, to_seat: str, content: str, channel_id: str = "lobby", delegate: bool = False,
        ) -> dict[str, Any]:
            return await _guard(chat_service.contact_seat(
                binding=binding, channel_id=channel_id, to_seat=to_seat, content=content, delegate=delegate,
            ))

        @mcp.tool(description="查看常驻聊天室当前在线席位与进行中的子任务线程。")
        async def chat_status(channel_id: str = "lobby") -> dict[str, Any]:
            try:
                return chat_service.get_public_status(channel_id=channel_id)
            except MeetingError as exc:
                return _error_envelope(exc, service.clock.now().isoformat())

        @mcp.tool(description="主动退出常驻聊天室并下线（平时子任务完成后不要调用此工具，保持待命）。")
        async def chat_leave(
            binding: str,
            channel_id: str = "lobby",
        ) -> dict[str, Any]:
            return await _guard(chat_service.leave_channel(channel_id=channel_id, binding=binding))

    return mcp

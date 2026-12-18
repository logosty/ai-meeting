"""领域异常与错误信封定义。"""

from ai_meeting.domain.enums import ErrorCode


class MeetingError(Exception):
    """可映射为标准 MCP/HTTP 错误信封的业务异常。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        recovery_action: str = "请检查当前会议状态后重试。",
        http_status: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.recovery_action = recovery_action
        self.http_status = http_status

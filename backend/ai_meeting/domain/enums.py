"""领域枚举定义。"""

from enum import StrEnum


class MeetingMode(StrEnum):
    """会议模式。"""

    DISCUSS = "discuss"
    REVIEW = "review"
    PIPELINE = "pipeline"


class DiscussionTemplate(StrEnum):
    """讨论模板预设。"""

    GENERAL = "general"
    TECH_SELECTION = "tech_selection"
    TROUBLESHOOTING = "troubleshooting"
    CROSS_VALIDATION = "cross_validation"


class StartPolicy(StrEnum):
    """开会启动策略。"""

    ALL_READY = "all_ready"
    MANUAL = "manual"


class RoomStatus(StrEnum):
    """会议宏观运行状态。"""

    LOBBY = "LOBBY"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    NEEDS_USER = "NEEDS_USER"
    FINALIZING = "FINALIZING"
    CLOSED = "CLOSED"


class MeetingPhase(StrEnum):
    """会议细粒度阶段。"""

    LOBBY = "LOBBY"
    # 讨论阶段
    DRAFT = "DRAFT"
    CRITIQUE = "CRITIQUE"
    RESPOND = "RESPOND"
    RESOLVE = "RESOLVE"
    SYNTHESIZE = "SYNTHESIZE"
    VOTE = "VOTE"
    # 审查/实施阶段
    PREPARE = "PREPARE"
    IMPLEMENT = "IMPLEMENT"
    SNAPSHOT = "SNAPSHOT"
    REVIEW = "REVIEW"
    ADDRESS = "ADDRESS"
    VERIFY = "VERIFY"
    ARBITRATE = "ARBITRATE"
    # 收尾阶段
    FINALIZING = "FINALIZING"
    CLOSED = "CLOSED"


class MeetingOutcome(StrEnum):
    """会议或子阶段最终结论。"""

    CONSENSUS = "CONSENSUS"
    NO_CONSENSUS = "NO_CONSENSUS"
    REVIEW_PASS = "REVIEW_PASS"
    UNRESOLVED = "UNRESOLVED"
    USER_DECISION = "USER_DECISION"
    STOPPED = "STOPPED"
    TIME_LIMIT = "TIME_LIMIT"


class ParticipantState(StrEnum):
    """参会席位运行状态。"""

    REGISTERED = "REGISTERED"
    READY = "READY"
    WAITING_MESSAGE = "WAITING_MESSAGE"
    WORKING = "WORKING"
    SUSPECT_OFFLINE = "SUSPECT_OFFLINE"
    LEFT = "LEFT"


class TaskKind(StrEnum):
    """MCP 任务类型。"""

    DRAFT = "DRAFT"
    CRITIQUE = "CRITIQUE"
    RESPOND = "RESPOND"
    RESOLVE = "RESOLVE"
    SYNTHESIZE = "SYNTHESIZE"
    VOTE = "VOTE"
    IMPLEMENT = "IMPLEMENT"
    REVIEW = "REVIEW"
    ADDRESS = "ADDRESS"
    ARBITRATE = "ARBITRATE"
    REPORT = "REPORT"


class TaskState(StrEnum):
    """任务状态。"""

    PENDING = "PENDING"
    LEASED = "LEASED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


class NextActionType(StrEnum):
    """meeting_next 返回动作类型。"""

    TASK = "TASK"
    WAIT = "WAIT"
    HOLD = "HOLD"
    END = "END"


class VoteChoice(StrEnum):
    """表决选项。"""

    AGREE = "AGREE"
    AGREE_WITH_CONDITIONS = "AGREE_WITH_CONDITIONS"
    DISAGREE = "DISAGREE"
    NEED_EVIDENCE = "NEED_EVIDENCE"
    ABSTAIN = "ABSTAIN"


class IssuePriority(StrEnum):
    """问题优先级。"""

    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


class IssueState(StrEnum):
    """审查/讨论问题状态。"""

    OPEN = "OPEN"
    PENDING_RECHECK = "PENDING_RECHECK"
    CONFIRMED_FIXED = "CONFIRMED_FIXED"
    WITHDRAWN = "WITHDRAWN"
    ACCEPTED_DEFER = "ACCEPTED_DEFER"
    REOPENED = "REOPENED"


class DeveloperReplyAction(StrEnum):
    """开发者对问题的回应动作。"""

    FIXED = "FIXED"
    REBUT = "REBUT"
    CLARIFY = "CLARIFY"
    DEFER = "DEFER"


class ReviewerDecisionAction(StrEnum):
    """审查者对问题的处置动作。"""

    CONFIRMED_FIXED = "CONFIRMED_FIXED"
    WITHDRAWN = "WITHDRAWN"
    ACCEPTED_DEFER = "ACCEPTED_DEFER"
    REOPEN = "REOPEN"


class ReviewDecision(StrEnum):
    """审查轮次总体决定。"""

    APPROVE = "APPROVE"
    REQUEST_CHANGES = "REQUEST_CHANGES"


class EventVisibility(StrEnum):
    """事件可见性。"""

    PUBLIC = "PUBLIC"
    PRIVATE = "PRIVATE"


class CheckResultStatus(StrEnum):
    """验证检查执行结果。"""

    PASS = "PASS"
    FAIL = "FAIL"
    SKIPPED = "SKIPPED"
    TIMEOUT = "TIMEOUT"
    STALE = "STALE"
    UNKNOWN = "UNKNOWN"


class ErrorCode(StrEnum):
    """统一业务错误码。"""

    SEAT_TAKEN = "SEAT_TAKEN"
    ROOM_FULL = "ROOM_FULL"
    NOT_READY = "NOT_READY"
    ROOM_NOT_FOUND = "ROOM_NOT_FOUND"
    ROOM_CODE_TAKEN = "ROOM_CODE_TAKEN"
    BINDING_INVALID = "BINDING_INVALID"
    FORBIDDEN = "FORBIDDEN"
    STALE_STAGE = "STALE_STAGE"
    STALE_PROPOSAL = "STALE_PROPOSAL"
    STALE_SNAPSHOT = "STALE_SNAPSHOT"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    REQUEST_CONFLICT = "REQUEST_CONFLICT"
    INVALID_PAYLOAD = "INVALID_PAYLOAD"
    WORKSPACE_BUSY = "WORKSPACE_BUSY"
    EVIDENCE_REQUIRED = "EVIDENCE_REQUIRED"
    ROOM_CLOSED = "ROOM_CLOSED"
    BUSY = "BUSY"
    TEMPORARY_UNAVAILABLE = "TEMPORARY_UNAVAILABLE"
    VERSION_CONFLICT = "VERSION_CONFLICT"

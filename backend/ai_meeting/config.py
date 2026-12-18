"""全局运行配置与本机数据目录管理。"""

import os
from dataclasses import dataclass, field
from pathlib import Path


def default_data_dir() -> Path:
    """返回默认本机数据目录（macOS 标准路径）。"""
    env_dir = os.environ.get("AI_MEETING_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / "Library" / "Application Support" / "AI-Meeting").resolve()


def is_loopback_host(host: str) -> bool:
    """校验绑定地址是否为本机回环地址。"""
    normalized = host.strip().lower()
    return normalized in {"127.0.0.1", "localhost", "::1"}


@dataclass(slots=True)
class AppConfig:
    """AI Meeting 服务配置。"""

    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = field(default_factory=default_data_dir)
    db_path: Path | None = None
    policies_path: Path | None = None
    default_wait_seconds: int = 15
    max_wait_seconds: int = 45
    max_empty_waits: int = 30
    default_lease_seconds: int = 600
    default_active_budget_minutes: int = 45
    default_absolute_ttl_hours: int = 24
    finalizing_timeout_seconds: int = 60
    max_vote_rounds: int = 6
    max_review_rounds: int = 8
    max_payload_bytes: int = 32 * 1024
    allow_non_loopback: bool = False

    def __post_init__(self) -> None:
        if self.max_wait_seconds == 45 and os.environ.get("AI_MEETING_MAX_WAIT_SECONDS"):
            self.max_wait_seconds = int(os.environ["AI_MEETING_MAX_WAIT_SECONDS"])
        if self.max_empty_waits == 30 and os.environ.get("AI_MEETING_MAX_EMPTY_WAITS"):
            self.max_empty_waits = int(os.environ["AI_MEETING_MAX_EMPTY_WAITS"])
        if self.default_lease_seconds == 600 and os.environ.get("AI_MEETING_DEFAULT_LEASE_SECONDS"):
            self.default_lease_seconds = int(os.environ["AI_MEETING_DEFAULT_LEASE_SECONDS"])
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        if self.db_path is None:
            self.db_path = self.data_dir / "ai_meeting.db"
        else:
            self.db_path = Path(self.db_path).expanduser().resolve()
        if self.policies_path is None:
            self.policies_path = self.data_dir / "policies.json"
        else:
            self.policies_path = Path(self.policies_path).expanduser().resolve()
        if not self.allow_non_loopback and not is_loopback_host(self.host):
            raise ValueError(f"安全限制：仅允许绑定本机回环地址，当前 host={self.host!r}")

    @property
    def admin_token_path(self) -> Path:
        return self.data_dir / "admin_token"

    @property
    def pid_path(self) -> Path:
        return self.data_dir / "server.pid"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "logs" / "ai-meeting.log"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    def ensure_dirs(self) -> None:
        """创建本机数据目录并设置仅当前用户可访问的权限。"""
        for d in (self.data_dir, self.log_path.parent, self.snapshots_dir, self.backups_dir):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass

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


@dataclass(slots=True)
class AppConfig:
    """本机 CLI 共享数据目录。"""

    data_dir: Path = field(default_factory=default_data_dir)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ai_meeting.db"

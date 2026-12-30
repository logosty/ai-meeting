"""AI Meeting 原生内嵌飞书 Bot 桥接模块。"""

from ai_meeting.feishu.config import (
    FEISHU_CONFIG_SETTING_KEY,
    default_feishu_config,
    normalize_feishu_config,
)
from ai_meeting.feishu.builder import BuildCommand, BuildCommandError, parse_build_command
from ai_meeting.feishu.manager import FeishuBotManager
from ai_meeting.feishu.router import RouteDecision, resolve_route

__all__ = [
    "FEISHU_CONFIG_SETTING_KEY",
    "BuildCommand",
    "BuildCommandError",
    "FeishuBotManager",
    "parse_build_command",
    "RouteDecision",
    "default_feishu_config",
    "normalize_feishu_config",
    "resolve_route",
]

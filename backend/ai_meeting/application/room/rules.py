"""聊天室常量、席位标签规则与 IDE 默认值匹配。"""

from __future__ import annotations

from typing import Any

from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError

DEFAULT_CHANNEL_ID = "lobby"
DEFAULT_CHANNEL_NAME = "主聊天室"
BOT_CHANNEL_ID = "bot"
BOT_CHANNEL_NAME = "机器人聊天室"
FIXED_CHANNEL_IDS: tuple[str, ...] = (DEFAULT_CHANNEL_ID, BOT_CHANNEL_ID)
SEAT_TAG_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("职责", ("主要负责人", "执行主力", "辅助执行")),
    ("能力", ("能力顶尖", "能力强", "擅长常规任务")),
    ("额度", ("额度紧张", "额度充足", "额度近乎无限")),
)
PRESET_SEAT_TAGS: tuple[str, ...] = tuple(
    tag for _, group_tags in SEAT_TAG_GROUPS for tag in group_tags
)
MAX_SEAT_TAGS = 6
MAX_SEAT_TAG_LENGTH = 12
MAX_IDE_NAME_LENGTH = 40
FREE_DISCUSSION_MAX_BROADCASTS = 30
FREE_DISCUSSION_LIMIT_MAX = 200
_IDE_NAME_SEPARATORS: tuple[str, ...] = ("-", "_", " ", "（", "(", "/", ":")
_TAG_TO_GROUP: dict[str, str] = {
    tag: group_name for group_name, group_tags in SEAT_TAG_GROUPS for tag in group_tags
}


def normalize_seat_tags(raw_tags: Any) -> list[str]:
    """校验并保序去重席位标签（最多 6 个，每个最多 12 字符，空数组表示清除）。"""
    if not isinstance(raw_tags, list):
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, "tags 必须为字符串数组。", http_status=400)
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        if not isinstance(item, str):
            raise MeetingError(ErrorCode.INVALID_PAYLOAD, "标签必须为字符串。", http_status=400)
        tag = item.strip()
        if not tag:
            continue
        if len(tag) > MAX_SEAT_TAG_LENGTH:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"单个标签长度不能超过 {MAX_SEAT_TAG_LENGTH} 个字符。",
                http_status=400,
            )
        if tag in seen:
            continue
        seen.add(tag)
        tags.append(tag)
    if len(tags) > MAX_SEAT_TAGS:
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"每个席位最多设置 {MAX_SEAT_TAGS} 个标签。",
            http_status=400,
        )
    for group_name, group_tags in SEAT_TAG_GROUPS:
        matched = [tag for tag in tags if tag in group_tags]
        if len(matched) > 1:
            raise MeetingError(
                ErrorCode.INVALID_PAYLOAD,
                f"{group_name}标签不能同时设置：{'、'.join(matched)}。",
                http_status=400,
            )
    return tags


def normalize_ide_name(raw_name: Any) -> tuple[str, str]:
    """校验 IDE 名称并返回 (大小写不敏感 key, 规范展示名)。"""
    if not isinstance(raw_name, str):
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, "IDE 名称必须为字符串。", http_status=400)
    clean = raw_name.strip()
    if not clean:
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, "IDE 名称不能为空。", http_status=400)
    if len(clean) > MAX_IDE_NAME_LENGTH:
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"IDE 名称长度不能超过 {MAX_IDE_NAME_LENGTH} 个字符。",
            http_status=400,
        )
    return clean.lower(), clean


_IDE_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("antigravity", "agy"),
    ("codex",),
    ("kiro", "kiro-cli", "kiro cli"),
    ("trae", "traecode", "trae code", "trae-code", "traecn", "trae cn", "trae-cn", "traecli"),
)


def _resolve_ide_alias_group(name_lower: str) -> tuple[str, ...] | None:
    """将展示名解析到对应的同源 IDE 别名组（按长别名优先匹配）。"""
    best_group: tuple[str, ...] | None = None
    best_len = 0
    for group in _IDE_ALIAS_GROUPS:
        for alias in group:
            if len(alias) <= best_len:
                continue
            if name_lower == alias or (
                name_lower.startswith(alias)
                and len(name_lower) > len(alias)
                and name_lower[len(alias)] in _IDE_NAME_SEPARATORS
            ):
                best_group = group
                best_len = len(alias)
    return best_group


def match_ide_default_tags(display_name: str, ide_tags_by_key: dict[str, list[str]]) -> list[str]:
    """按精确匹配优先、分隔符前缀最长匹配次之、同源别名兜底，查找展示名对应的 IDE 默认标签。"""
    name_lower = (display_name or "").strip().lower()
    if not name_lower or not ide_tags_by_key:
        return []
    if name_lower in ide_tags_by_key:
        return list(ide_tags_by_key[name_lower])
    best_key = ""
    for ide_key in ide_tags_by_key:
        if (
            len(ide_key) > len(best_key)
            and name_lower.startswith(ide_key)
            and len(name_lower) > len(ide_key)
            and name_lower[len(ide_key)] in _IDE_NAME_SEPARATORS
        ):
            best_key = ide_key
    if best_key:
        return list(ide_tags_by_key[best_key])
    alias_group = _resolve_ide_alias_group(name_lower)
    if alias_group:
        for alias in alias_group:
            if alias in ide_tags_by_key:
                return list(ide_tags_by_key[alias])
    return []


def merge_effective_tags(
    preset_tags: list[str], ide_default_tags: list[str]
) -> tuple[list[str], list[str]]:
    """合并席位预设标签与 IDE 默认标签（冲突或超上限一律以预设为准），返回 (生效标签, 继承标签)。"""
    effective: list[str] = []
    inherited: list[str] = []
    seen: set[str] = set()
    used_groups: set[str] = set()

    for tag in preset_tags:
        if tag in seen:
            continue
        seen.add(tag)
        effective.append(tag)
        if tag in _TAG_TO_GROUP:
            used_groups.add(_TAG_TO_GROUP[tag])

    for tag in ide_default_tags:
        if len(effective) >= MAX_SEAT_TAGS:
            break
        if tag in seen:
            continue
        grp = _TAG_TO_GROUP.get(tag)
        if grp is not None and grp in used_groups:
            continue
        seen.add(tag)
        effective.append(tag)
        inherited.append(tag)
        if grp is not None:
            used_groups.add(grp)

    return effective, inherited

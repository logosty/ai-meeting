"""飞书 Bot 配置、消息解析与快捷路由引擎单元测试。"""

from __future__ import annotations

import json

from ai_meeting.feishu.config import default_feishu_config, normalize_feishu_config
from ai_meeting.feishu.lark import parse_event_message, split_markdown_chunks
from ai_meeting.feishu.router import resolve_route

PRESETS = [
    {"preset_id": "agy-neon", "name": "氖龙-中", "tool": "agy", "model": "gemini-4-neon", "effort": "medium"},
    {"preset_id": "trae-fish", "name": "大肥鱼-高", "tool": "trae", "model": "DeepSeek-V4.1", "effort": "high"},
    {"preset_id": "codex-astra", "name": "gpt-6.3-astra-中", "tool": "codex", "model": "gpt-6.3-astra", "effort": "medium"},
]


def test_default_route_and_prefix_routing() -> None:
    cfg = default_feishu_config()
    cfg["default_preset_id"] = "agy-neon"
    channels = {"lobby", "bot", "104"}

    # 默认态：无前缀走默认频道与默认预设
    d1 = resolve_route(
        text="帮我看下这段日志什么意思",
        config=cfg,
        presets=PRESETS,
        available_channel_ids=channels,
        is_readonly_user=False,
    )
    assert d1.channel_id == "bot"
    assert d1.preset_id == "agy-neon"
    assert d1.route_name == "默认态"
    assert d1.readonly_guard is False

    # 启用构建路由并指定到 104 频道
    for r in cfg["routes"]:
        if r["id"] == "route-build-task":
            r["enabled"] = True
            r["channel_id"] = "104"

    # 快捷路由：#打包 自动路由到 104 频道且超时 1200s
    d2 = resolve_route(
        text="#打包 feat/login-opt dev",
        config=cfg,
        presets=PRESETS,
        available_channel_ids=channels,
        is_readonly_user=False,
    )
    assert d2.channel_id == "104"
    assert d2.timeout_sec == 1200
    assert d2.user_text == "feat/login-opt dev"
    assert "构建" in d2.prompt_prefix

    # 快捷路由：#排查 自动启用只读护栏
    d3 = resolve_route(
        text="#排查 线上支付回调超时",
        config=cfg,
        presets=PRESETS,
        available_channel_ids=channels,
        is_readonly_user=False,
    )
    assert d3.readonly_guard is True
    assert d3.user_text == "线上支付回调超时"


def test_inline_tool_and_preset_override_and_thread_resume() -> None:
    cfg = default_feishu_config()
    cfg["default_preset_id"] = "agy-neon"
    channels = {"lobby", "104"}

    # /codex 临时切换工具
    d1 = resolve_route(
        text="/codex 分析一下内存泄漏",
        config=cfg,
        presets=PRESETS,
        available_channel_ids=channels,
        is_readonly_user=False,
    )
    assert d1.preset_id == "codex-astra"
    assert d1.user_text == "分析一下内存泄漏"

    # /use 预设名 + #打包 组合使用
    for r in cfg["routes"]:
        if r["id"] == "route-build-task":
            r["enabled"] = True
            r["channel_id"] = "104"
    d2 = resolve_route(
        text="/use 大肥鱼-高 #打包 release/1.3",
        config=cfg,
        presets=PRESETS,
        available_channel_ids=channels,
        is_readonly_user=False,
    )
    assert d2.preset_id == "trae-fish"
    assert d2.channel_id == "104"
    assert d2.user_text == "release/1.3"

    # 引用回复多轮续接
    d3 = resolve_route(
        text="再帮我看看最近 10 分钟的报错",
        config=cfg,
        presets=PRESETS,
        available_channel_ids=channels,
        is_readonly_user=True,
        thread_context={"channel_id": "104", "seat": "B", "preset_id": "codex-astra"},
    )
    assert d3.channel_id == "104"
    assert d3.seat_hint == "B"
    assert d3.preset_id == "codex-astra"
    assert d3.readonly_guard is True


def test_parse_event_and_normalize_and_chunk() -> None:
    # lark-cli event consume 实际输出的扁平格式
    flat_payload = {
        "type": "im.message.receive_v1",
        "message_id": "om_flat_1",
        "chat_id": "oc_1",
        "chat_type": "p2p",
        "message_type": "text",
        "sender_id": "ou_test_flat",
        "sender_type": "user",
        "content": "你是谁",
        "reply_to": "om_parent_0",
        "create_time": "1798535000000",
    }
    flat_msg = parse_event_message(flat_payload)
    assert flat_msg is not None
    assert flat_msg.message_id == "om_flat_1"
    assert flat_msg.sender_open_id == "ou_test_flat"
    assert flat_msg.text == "你是谁"
    assert flat_msg.parent_id == "om_parent_0"

    # 兼容飞书原始嵌套格式
    payload = {
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_test123"}},
            "message": {
                "message_id": "om_1",
                "chat_id": "oc_1",
                "chat_type": "group",
                "message_type": "text",
                "content": json.dumps({"text": "@_user_1 #打包 feat/a"}),
                "create_time": "1798535000000",
            },
        }
    }
    msg = parse_event_message(payload)
    assert msg is not None
    assert msg.text == "#打包 feat/a"
    assert msg.sender_open_id == "ou_test123"

    norm = normalize_feishu_config({"default_timeout_sec": 5, "seat_idle_timeout_min": -3, "admin_open_ids": ["ou_1", "ou_1", ""]})
    assert norm["default_timeout_sec"] == 30
    assert norm["seat_idle_timeout_min"] == 0
    assert norm["admin_open_ids"] == ["ou_1"]

    chunks = split_markdown_chunks("A" * 600 + "\n\n" + "B" * 600, max_chars=700)
    assert len(chunks) == 2


def test_builtin_commands_and_help_markdown() -> None:
    from ai_meeting.feishu.router import format_help_markdown, match_builtin_command

    assert match_builtin_command("/help") == "help"
    assert match_builtin_command("指令速查") == "help"
    assert match_builtin_command("/status") == "status"
    assert match_builtin_command("运行状态") == "status"
    assert match_builtin_command("#打包 main") == ""

    cfg = normalize_feishu_config(
        {
            "default_channel_id": "bot",
            "default_preset_id": "codex-default",
            "routes": [
                {
                    "id": "route-build",
                    "name": "安卓打包",
                    "enabled": True,
                    "prefixes": ["#打包"],
                }
            ],
        }
    )
    presets = [
        {"preset_id": "codex-default", "name": "大肥鱼-高", "tool": "trae", "model": "gpt-5"},
    ]
    md = format_help_markdown(config=cfg, presets=presets, channel_names={"bot": "机器人聊天室"})
    assert "飞书 Bot 指令速查" in md
    assert "#打包" in md
    assert "大肥鱼-高" in md

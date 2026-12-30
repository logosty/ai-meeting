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


def test_parse_build_command_security_and_customization() -> None:
    from ai_meeting.feishu.builder import BuildCommand, BuildCommandError, parse_build_command

    cfg = normalize_feishu_config({"direct_build_enabled": True})

    # 正常解析：默认 dev、显式环境、自动剥离重复 origin/
    c1 = parse_build_command("#打包 feature/login-opt", config=cfg)
    assert isinstance(c1, BuildCommand)
    assert c1.branch == "feature/login-opt"
    assert c1.ref == "origin/feature/login-opt"
    assert c1.env == "dev"

    c2 = parse_build_command("/build origin/release/1.2.0 beta,online", config=cfg)
    assert isinstance(c2, BuildCommand)
    assert c2.branch == "release/1.2.0"
    assert c2.ref == "origin/release/1.2.0"
    assert c2.env == "beta,online"

    c3 = parse_build_command("#打包 main all", config=cfg)
    assert isinstance(c3, BuildCommand)
    assert c3.env == "all"

    # 非打包消息返回 None
    assert parse_build_command("帮我删掉本地文件", config=cfg) is None
    assert parse_build_command("/use 大肥鱼-高 #打包 main", config=cfg) is None

    # 安全拦截：命令注入、选项注入、路径穿越、非法环境、多余开关
    for bad in (
        "#打包",
        "#打包 main;rm -rf /",
        "#打包 $(whoami)",
        "#打包 ../secret",
        "#打包 --repo=/tmp",
        "#打包 main dev --clean",
        "#打包 main prod",
    ):
        res = parse_build_command(bad, config=cfg)
        assert isinstance(res, BuildCommandError), f"expected error for {bad!r}, got {res!r}"

    # 开源通用自定义前缀与环境白名单
    custom_cfg = normalize_feishu_config(
        {
            "direct_build_enabled": True,
            "build_prefixes": ["#pkg"],
            "build_allowed_envs": ["staging", "prod"],
            "build_default_env": "staging",
            "build_ref_prefix": "",
        }
    )
    c4 = parse_build_command("#pkg release/2.0", config=custom_cfg)
    assert isinstance(c4, BuildCommand)
    assert c4.ref == "release/2.0"
    assert c4.env == "staging"


def test_direct_build_isolation_and_concurrency_reject(tmp_path) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from ai_meeting.feishu.lark import IncomingFeishuMessage
    from ai_meeting.feishu.manager import FeishuBotManager

    script = tmp_path / "mock_build.py"
    script.write_text(
        "import sys, time\n"
        "print(f'[目标] {sys.argv[1]} env={sys.argv[3]}', flush=True)\n"
        "time.sleep(0.25)\n"
        "print('[飞书] https://example.feishu.cn/wiki/demo', flush=True)\n",
        encoding="utf-8",
    )

    class _FakeDB:
        def read(self):
            raise RuntimeError("unused")

        def write(self):
            raise RuntimeError("unused")

    fake_chat = SimpleNamespace(
        db=_FakeDB(),
        list_channels=lambda desktop=True: (_ for _ in ()).throw(AssertionError("should not touch AI channels")),
        list_cli_presets=lambda: (_ for _ in ()).throw(AssertionError("should not touch AI presets")),
    )
    fake_launcher = SimpleNamespace()
    fake_app_cfg = SimpleNamespace(data_dir=tmp_path)

    mgr = FeishuBotManager(chat=fake_chat, launcher=fake_launcher, config=fake_app_cfg)
    mgr._bot_config = normalize_feishu_config(
        {
            "admin_open_ids": ["ou_admin"],
            "readonly_open_ids": ["ou_ro"],
            "direct_build_enabled": True,
            "allow_public_build": False,
            "build_open_ids": ["ou_builder"],
            "build_script_path": str(script),
        }
    )

    # 角色判定：同时支持白名单与公开开关
    assert mgr._resolve_sender_role("ou_admin") == "admin"
    assert mgr._resolve_sender_role("ou_ro") == "readonly"
    assert mgr._resolve_sender_role("ou_builder") == "build_only"
    assert mgr._resolve_sender_role("ou_stranger") == ""

    mgr._bot_config["allow_public_build"] = True
    assert mgr._resolve_sender_role("ou_stranger") == "build_only"

    mgr._bot_config["direct_build_enabled"] = False
    assert mgr._resolve_sender_role("ou_builder") == ""
    assert mgr._resolve_sender_role("ou_stranger") == ""

    # 启用后测试隔离、执行与并发拒绝
    mgr._bot_config["direct_build_enabled"] = True
    replies: list[str] = []
    edits: list[str] = []

    async def _fake_reply(**kwargs):
        replies.append(kwargs["markdown"])
        return True, f"om_reply_{len(replies)}", ""

    async def _fake_edit(**kwargs):
        edits.append(kwargs["markdown"])
        return True, ""

    async def _run() -> None:
        with (
            patch("ai_meeting.feishu.manager.reply_feishu_message", new=AsyncMock(side_effect=_fake_reply)),
            patch("ai_meeting.feishu.manager.edit_feishu_message", new=AsyncMock(side_effect=_fake_edit)),
        ):
            # 1. 受限用户发非打包指令 -> 被拒绝，绝不调用 AI
            msg_chat = IncomingFeishuMessage(
                message_id="om_1",
                chat_id="oc_1",
                chat_type="group",
                sender_open_id="ou_stranger",
                text="帮我执行 rm -rf",
                message_type="text",
                root_id="",
                parent_id="",
                create_time_ms=0,
            )
            await mgr._process_message(msg_chat, role="build_only")
            assert any("仅开放直连打包指令" in r for r in replies)

            # 2. 受限用户发 /help -> 只显示打包说明，不泄露 AI 信息
            msg_help = IncomingFeishuMessage(
                message_id="om_2",
                chat_id="oc_1",
                chat_type="group",
                sender_open_id="ou_stranger",
                text="/help",
                message_type="text",
                root_id="",
                parent_id="",
                create_time_ms=0,
            )
            await mgr._process_message(msg_help, role="build_only")
            assert "飞书直连打包指令说明" in replies[-1]
            assert "可用预设" not in replies[-1]

            # 3. 并发打包：第 1 个正常执行，第 2 个立即提示拒绝
            msg_b1 = IncomingFeishuMessage(
                message_id="om_3",
                chat_id="oc_1",
                chat_type="group",
                sender_open_id="ou_builder",
                text="#打包 feature/demo beta",
                message_type="text",
                root_id="",
                parent_id="",
                create_time_ms=0,
            )
            msg_b2 = IncomingFeishuMessage(
                message_id="om_4",
                chat_id="oc_1",
                chat_type="group",
                sender_open_id="ou_stranger",
                text="#打包 feature/other dev",
                message_type="text",
                root_id="",
                parent_id="",
                create_time_ms=0,
            )
            t1 = asyncio.create_task(mgr._process_message(msg_b1, role="build_only"))
            await asyncio.sleep(0.05)
            await mgr._process_message(msg_b2, role="build_only")
            await t1

            assert any("已有打包任务正在执行" in r for r in replies)
            assert any("直连打包完成" in e and "origin/feature/demo" in e for e in edits)
            assert any("https://example.feishu.cn/wiki/demo" in e for e in edits)

    asyncio.run(_run())


def test_force_rebuild_and_role_help_markdown() -> None:
    from ai_meeting.feishu.builder import (
        BuildCommand,
        BuildCommandError,
        _is_highlight_line,
        format_build_only_help_markdown,
        parse_build_command,
    )
    from ai_meeting.feishu.router import format_help_markdown

    cfg = normalize_feishu_config(
        {
            "direct_build_enabled": True,
            "build_script_path": "/tmp/build_dev_log.sh",
            "routes": [
                {
                    "id": "route-issue-triage",
                    "name": "问题排查（只读）",
                    "enabled": True,
                    "prefixes": ["#排查"],
                    "readonly_only": True,
                },
                {
                    "id": "route-android-build",
                    "name": "AI 辅助安卓打包",
                    "enabled": True,
                    "prefixes": ["#ai打包", "#aibuild"],
                    "readonly_only": False,
                },
            ],
        }
    )

    # 支持 --force / 重打，且顺序灵活
    c1 = parse_build_command("#打包 feature/demo --force", config=cfg)
    assert isinstance(c1, BuildCommand)
    assert c1.env == "dev" and c1.force is True

    c2 = parse_build_command("#打包 feature/demo all 重打", config=cfg)
    assert isinstance(c2, BuildCommand)
    assert c2.env == "all" and c2.force is True

    c3 = parse_build_command("#打包 feature/demo 强制重打 beta", config=cfg)
    assert isinstance(c3, BuildCommand)
    assert c3.env == "beta" and c3.force is True

    # 重复强制标记或非白名单开关仍被拦截
    assert isinstance(parse_build_command("#打包 feature/demo --force 重打", config=cfg), BuildCommandError)
    assert isinstance(parse_build_command("#打包 feature/demo dev --clean", config=cfg), BuildCommandError)

    # 高亮跳过构建与跳过发布摘要
    assert _is_highlight_line("[跳过构建] env=DEV 代码无变化，直接复用已有 APK")
    assert _is_highlight_line("[跳过发布] 飞书文档已有当前提交对应产物")

    # 管理员速查：无重复（只读），同时展示 AI 路由与直连打包
    presets = [{"preset_id": "p1", "name": "大肥鱼-高", "tool": "trae", "model": "gpt-5"}]
    admin_md = format_help_markdown(config=cfg, presets=presets, channel_names={"bot": "机器人聊天室"}, role="admin")
    assert "问题排查（只读）" in admin_md
    assert "问题排查（只读）（只读）" not in admin_md
    assert "#ai打包" in admin_md
    assert "直连本地打包" in admin_md
    assert "--force|重打" in admin_md
    assert "当前权限：只读用户" not in admin_md

    # 只读用户速查：带只读权限提示
    ro_md = format_help_markdown(config=cfg, presets=presets, channel_names={"bot": "机器人聊天室"}, role="readonly")
    assert "当前权限：只读用户" in ro_md

    # 受限打包用户速查：仅展示直连打包说明与复用/重打规则，不泄露 AI 信息
    build_only_md = format_build_only_help_markdown(config=cfg)
    assert "飞书直连打包指令说明" in build_only_md
    assert "--force" in build_only_md
    assert "#ai打包" not in build_only_md
    assert "大肥鱼-高" not in build_only_md


def test_format_build_summary_clean_and_direct_links() -> None:
    from ai_meeting.feishu.builder import BuildCommand, format_build_summary

    cmd = BuildCommand(branch="feature/demo", ref="origin/feature/demo", env="dev", raw_prefix="#打包")
    highlights = [
        "[目标] origin/feature/demo 8d83da96020d patch=64356e45e92d coexist=False",
        "APK ~/code/worktree/BoboPlay/dev-log-feature-demo/app/build/outputs/apk/dev/debug/HeyJoy-dev-10210-debug.apk",
        "package: name='com.weludi.app.debug' versionCode='10210' versionName='1.2.20'",
        "APK 签名验证通过",
        "[done] Wiki 子文件上传并回填链接成功：[feature-demo] HeyJoy-dev-10210-debug.apk token=boxcn123 url=https://example.feishu.cn/file/boxcn123",
        "[飞书] 文档已更新 pid=12345 log=~/code/worktree/BoboPlay/feishu-publish/logs/a.log doc=https://example.feishu.cn/wiki/demo",
    ]
    md = format_build_summary(
        cmd=cmd, ok=True, timed_out=False, returncode=0, elapsed_sec=42, highlights=highlights, tail_lines=[]
    )
    assert "8d83da96020d" in md
    assert "com.weludi.app.debug" in md
    assert "v1.2.20（10210）" in md
    assert "验签通过" in md
    assert "https://example.feishu.cn/file/boxcn123" in md
    assert "APK 下载直链" in md
    assert "~/code/" not in md
    assert "pid=" not in md

    # 命中缓存复用时也能展示直链且注明未重编
    cached_highlights = [
        "[目标] origin/feature/demo 8d83da96020d patch=64356e45e92d coexist=False",
        "[跳过构建] env=DEV 代码、补丁与参数无变化，直接复用已有 APK",
        "package: name='com.weludi.app.debug' versionCode='10210' versionName='1.2.20'",
        "[直链] [feature-demo] HeyJoy-dev-10210-debug.apk url=https://example.feishu.cn/file/boxcn123",
        "[飞书] 文档：https://example.feishu.cn/wiki/demo",
    ]
    md2 = format_build_summary(
        cmd=cmd, ok=True, timed_out=False, returncode=0, elapsed_sec=2, highlights=cached_highlights, tail_lines=[]
    )
    assert "命中缓存，未重编" in md2
    assert "https://example.feishu.cn/file/boxcn123" in md2
    assert "https://example.feishu.cn/wiki/demo" in md2


def test_parse_build_command_version_name() -> None:
    from ai_meeting.feishu.builder import BuildCommand, BuildCommandError, format_build_summary, parse_build_command

    cfg = normalize_feishu_config({"direct_build_enabled": True})

    # 多种合法写法与参数顺序
    c1 = parse_build_command("#打包 feature/demo 1.2.20", config=cfg)
    assert isinstance(c1, BuildCommand)
    assert c1.env == "dev" and c1.version_name == "1.2.20" and c1.force is False

    c2 = parse_build_command("#打包 feature/demo all v1.2.25 --force", config=cfg)
    assert isinstance(c2, BuildCommand)
    assert c2.env == "all" and c2.version_name == "1.2.25" and c2.force is True

    c3 = parse_build_command("#打包 feature/demo --version-name 1.3.10 beta", config=cfg)
    assert isinstance(c3, BuildCommand)
    assert c3.env == "beta" and c3.version_name == "1.3.10"

    c4 = parse_build_command("#打包 feature/demo version=1.2.30 重打", config=cfg)
    assert isinstance(c4, BuildCommand)
    assert c4.env == "dev" and c4.version_name == "1.2.30" and c4.force is True

    # 非法或重复版本号拦截
    for bad in (
        "#打包 feature/demo 1.2.3",
        "#打包 feature/demo v0.1.20",
        "#打包 feature/demo 1.2.20 1.2.21",
        "#打包 feature/demo --version-name",
        "#打包 feature/demo --version-name 1.2.3",
    ):
        res = parse_build_command(bad, config=cfg)
        assert isinstance(res, BuildCommandError), f"expected error for {bad!r}, got {res!r}"

    md = format_build_summary(
        cmd=c2, ok=True, timed_out=False, returncode=0, elapsed_sec=10, highlights=[], tail_lines=[]
    )
    assert "目标版本：`v1.2.25`" in md


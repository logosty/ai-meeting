"""飞书受限直连构建执行器：强白名单参数校验，绝不走 shell、绝不唤起 AI。

该模块与 AI 席位路由完全解耦；未启用 `direct_build_enabled` 时不介入任何消息处理。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_meeting.launcher.runtime import build_runtime_env

BRANCH_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
ENV_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
VERSION_NAME_RE = re.compile(r"^[1-9][0-9]{0,2}\.[1-9][0-9]?\.[1-9][0-9]$")
VERSION_LIKE_RE = re.compile(r"^[vV]?\d+(?:\.\d+){2,}$")
HOME_DIR_RE = re.compile(r"/(?:Users|home)/[^/\s]+")
URL_RE = re.compile(r"https?://[^\s)>\]\"']+")

DEFAULT_BUILD_PREFIXES = ["#打包", "/打包", "#build", "/build"]
DEFAULT_BUILD_ENVS = ["dev", "beta", "online", "all"]
FORCE_REBUILD_TOKENS = {"--force", "--rebuild", "force", "重打", "强制重打"}
VERSION_FLAG_TOKENS = {"--version-name", "--version", "-v"}


@dataclass(frozen=True)
class BuildCommand:
    """经过强白名单校验的直连构建指令。"""

    branch: str
    ref: str
    env: str
    raw_prefix: str
    force: bool = False
    version_name: str = ""


@dataclass(frozen=True)
class BuildCommandError:
    """命中构建前缀但参数不合法时的错误说明。"""

    message: str


@dataclass(frozen=True)
class BuildExecutionResult:
    """本地构建子进程执行结果。"""

    ok: bool
    returncode: int
    timed_out: bool
    elapsed_sec: float
    summary_markdown: str
    error: str


def build_usage_example(config: dict[str, Any]) -> str:
    """根据当前配置动态生成直连构建指令用法示例。"""
    prefixes = [str(p).strip() for p in (config.get("build_prefixes") or DEFAULT_BUILD_PREFIXES) if str(p).strip()]
    primary = prefixes[0] if prefixes else "#打包"
    envs = [str(e).strip() for e in (config.get("build_allowed_envs") or DEFAULT_BUILD_ENVS) if str(e).strip()]
    env_hint = "|".join(envs) if envs else "dev"
    sample_env = next((e for e in envs if e != str(config.get("build_default_env") or "dev")), envs[0] if envs else "dev")
    return (
        f"`{primary} <分支名> [{env_hint}] [版本号] [--force|重打]`"
        f"（例如：`{primary} feature/xxx` 或 `{primary} feature/xxx {sample_env} 1.2.20`）"
    )


def _validate_branch(raw_branch: str, *, ref_prefix: str) -> tuple[str, str]:
    """校验并规范化分支名，阻断路径穿越与命令行选项注入。"""
    token = raw_branch.strip()
    if ref_prefix and token.startswith(ref_prefix):
        token = token[len(ref_prefix) :]
    if not token:
        return "", "分支名不能为空。"
    if not BRANCH_SAFE_RE.match(token):
        return "", "分支名格式不合法（仅允许字母、数字、`.`、`_`、`-`、`/`，且不能以 `-` 或 `/` 开头）。"
    if ".." in token or "//" in token or "@{" in token or "\\" in token:
        return "", "分支名包含非法字符序列。"
    if token.endswith("/") or token.endswith(".") or token.endswith(".lock"):
        return "", "分支名不能以 `/`、`.` 或 `.lock` 结尾。"
    return token, ""


def _validate_env(raw_env: str, *, allowed_envs: list[str], default_env: str) -> tuple[str, str]:
    """校验并规范化环境参数（仅允许配置的环境白名单或逗号组合）。"""
    allowed = [e.strip().lower() for e in allowed_envs if e and ENV_SAFE_RE.match(e.strip())]
    if not allowed:
        allowed = list(DEFAULT_BUILD_ENVS)
    allowed_set = set(allowed)
    fallback = (default_env or allowed[0]).strip().lower()
    if fallback not in allowed_set:
        fallback = allowed[0]

    cleaned = raw_env.replace("，", ",").strip().lower()
    if not cleaned:
        return fallback, ""
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        return fallback, ""
    invalid = [p for p in parts if p not in allowed_set]
    if invalid:
        allowed_desc = "、".join(f"`{e}`" for e in allowed)
        return "", f"不支持的环境参数：`{', '.join(invalid)}`。仅允许 {allowed_desc} 或逗号组合。"
    if "all" in parts and "all" in allowed_set:
        return "all", ""
    return ",".join(dict.fromkeys(parts)), ""


def parse_build_command(text: str, *, config: dict[str, Any]) -> BuildCommand | BuildCommandError | None:
    """解析直连构建命令；未命中前缀返回 None，参数不合法返回 BuildCommandError。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    prefixes = [str(p).strip() for p in (config.get("build_prefixes") or DEFAULT_BUILD_PREFIXES) if str(p).strip()]
    if not prefixes:
        return None

    matched_prefix = ""
    rest = ""
    lower_text = cleaned.lower()
    for p in sorted(prefixes, key=len, reverse=True):
        if lower_text.startswith(p.lower()):
            after = cleaned[len(p) :]
            if not after or after[0].isspace() or after[0] in (":", "："):
                matched_prefix = p
                rest = after.lstrip(" \t:：")
                break
    if not matched_prefix:
        return None

    usage = build_usage_example(config)
    if not rest:
        return BuildCommandError(f"请提供分支名，用法：{usage}")

    tokens = rest.split()
    if len(tokens) > 5:
        return BuildCommandError(f"参数过多（仅支持分支、环境、可选版本号与强制重打标记），用法：{usage}")

    ref_prefix = str(config.get("build_ref_prefix") if "build_ref_prefix" in config else "origin/").strip()
    branch, branch_err = _validate_branch(tokens[0], ref_prefix=ref_prefix)
    if branch_err:
        return BuildCommandError(f"{branch_err} 用法：{usage}")

    force = False
    version_name = ""
    env_tokens: list[str] = []

    def _parse_version(raw: str) -> tuple[str, str]:
        cleaned = raw.strip()
        if cleaned.startswith(("v", "V")):
            cleaned = cleaned[1:]
        if not VERSION_NAME_RE.match(cleaned):
            return "", f"版本号格式不合法：`{raw}`（请使用类似 `1.2.20` 的三段版本号，末段两位）。"
        return cleaned, ""

    idx = 1
    while idx < len(tokens):
        tok = tokens[idx].strip()
        low = tok.lower()
        if low in FORCE_REBUILD_TOKENS:
            if force:
                return BuildCommandError(f"重复的强制重打参数：`{tok}`。用法：{usage}")
            force = True
            idx += 1
            continue
        if low in VERSION_FLAG_TOKENS:
            if version_name:
                return BuildCommandError(f"重复的版本号参数：`{tok}`。用法：{usage}")
            if idx + 1 >= len(tokens):
                return BuildCommandError(f"缺少版本号数值（如 `1.2.20`）。用法：{usage}")
            ver, ver_err = _parse_version(tokens[idx + 1])
            if ver_err:
                return BuildCommandError(ver_err)
            version_name = ver
            idx += 2
            continue
        matched_kv = False
        for kv_prefix in ("--version-name=", "--version=", "version=", "v="):
            if low.startswith(kv_prefix):
                if version_name:
                    return BuildCommandError(f"重复的版本号参数：`{tok}`。用法：{usage}")
                ver, ver_err = _parse_version(tok[len(kv_prefix) :])
                if ver_err:
                    return BuildCommandError(ver_err)
                version_name = ver
                matched_kv = True
                break
        if matched_kv:
            idx += 1
            continue
        stripped_v = tok[1:] if tok.startswith(("v", "V")) else tok
        if VERSION_NAME_RE.match(stripped_v):
            if version_name:
                return BuildCommandError(f"重复的版本号参数：`{tok}`。用法：{usage}")
            version_name = stripped_v
            idx += 1
            continue
        if VERSION_LIKE_RE.match(tok):
            return BuildCommandError(f"版本号格式不合法：`{tok}`（请使用类似 `1.2.20` 的三段版本号，末段两位）。")
        env_tokens.append(tok)
        idx += 1

    if len(env_tokens) > 1:
        return BuildCommandError(f"参数过多（暂不支持额外开关参数），仅支持：{usage}")

    allowed_envs = [str(e).strip() for e in (config.get("build_allowed_envs") or DEFAULT_BUILD_ENVS) if str(e).strip()]
    default_env = str(config.get("build_default_env") or (allowed_envs[0] if allowed_envs else "dev")).strip()
    env_raw = env_tokens[0] if env_tokens else default_env
    env_val, env_err = _validate_env(env_raw, allowed_envs=allowed_envs, default_env=default_env)
    if env_err:
        return BuildCommandError(env_err)

    return BuildCommand(
        branch=branch,
        ref=f"{ref_prefix}{branch}" if ref_prefix else branch,
        env=env_val,
        raw_prefix=matched_prefix,
        force=force,
        version_name=version_name,
    )


def resolve_build_script(script_path: str) -> Path:
    """校验并返回可用的本地构建脚本路径（仅允许 .py 或 .sh 普通文件）。"""
    raw = (script_path or "").strip()
    if not raw:
        raise ValueError("尚未配置本地构建脚本路径，请联系管理员在 AI Meeting 飞书 Bot 面板中配置。")
    path = Path(raw).expanduser().resolve()
    if not path.exists() or not path.is_file():
        raise ValueError("本地构建脚本不存在，请联系管理员检查飞书 Bot 脚本路径配置。")
    if path.suffix.lower() not in (".py", ".sh"):
        raise ValueError("本地构建脚本仅支持 .py 或 .sh 文件。")
    return path


def sanitize_build_line(line: str) -> str:
    """脱敏单行构建日志，隐藏宿主本机用户目录路径。"""
    text = (line or "").strip()
    if not text:
        return ""
    return HOME_DIR_RE.sub("~", text)


def _is_highlight_line(line: str) -> bool:
    """识别值得提取或展示的结构化构建/发布摘要行。"""
    prefixes = (
        "[目标]",
        "[时间]",
        "[计时]",
        "[飞书]",
        "[done]",
        "[直链]",
        "[warn]",
        "[复用]",
        "[跳过构建]",
        "[跳过发布]",
        "[导出]",
        "package:",
        "application-label:",
    )
    if any(line.startswith(p) for p in prefixes):
        return True
    keywords = ("包名", "版本", "验签", "APK 签名验证通过", "https://", "http://")
    return any(k in line for k in keywords)


def format_build_only_help_markdown(*, config: dict[str, Any]) -> str:
    """生成受限用户专用的精简帮助（不泄露 AI 频道与模型预设信息）。"""
    script_ok = bool(str(config.get("build_script_path") or "").strip())
    status_hint = "已就绪" if script_ok else "管理员尚未配置构建脚本路径"
    envs = [str(e).strip() for e in (config.get("build_allowed_envs") or DEFAULT_BUILD_ENVS) if str(e).strip()]
    default_env = str(config.get("build_default_env") or "dev").strip() or "dev"
    env_desc = "、".join(f"`{e}`" for e in envs) if envs else f"`{default_env}`"
    return "\n".join(
        [
            "**📦 飞书直连打包指令说明**",
            f"- 服务状态：{status_hint}（直连本地脚本，不唤起 AI）",
            f"- 触发语法：{build_usage_example(config)}",
            f"- 环境选项：{env_desc}（默认 `{default_env}`，支持逗号组合）",
            "- 目标版本：可选填三段版本号覆盖（如 `1.2.20` 或 `v1.2.20`），不填则沿用分支默认版本。",
            "- 缓存复用：无新提交时默认复用已有 APK 直接返回，追加 `--force` 或 `重打` 可强制重打。",
            "- 并发限制：同一时间仅允许 1 个打包任务，构建中会提示稍后再试。",
            "",
            "**⚙️ 可用内置指令**",
            "- `/help` — 查看本打包说明",
            "- `/status` — 查看当前是否有打包任务正在执行",
        ]
    )


def format_build_only_status_markdown(active_build: dict[str, Any] | None) -> str:
    """生成受限用户专用的运行状态（不泄露 AI 席位信息）。"""
    if not active_build:
        return "**📦 打包服务状态**\n- 当前空闲，可随时发送打包指令发起构建。"
    elapsed = max(0, int(time.monotonic() - float(active_build.get("started_at") or time.monotonic())))
    ref = str(active_build.get("ref") or "")
    env = str(active_build.get("env") or "dev")
    return "\n".join(
        [
            "**📦 打包服务状态**",
            f"- 状态：正在构建中（已耗时 {elapsed}s）",
            f"- 分支：`{ref}`",
            f"- 环境：`{env}`",
            "- 请等待本轮构建完成后再发起新的打包请求。",
        ]
    )


def format_build_summary(
    *,
    cmd: BuildCommand,
    ok: bool,
    timed_out: bool,
    returncode: int,
    elapsed_sec: float,
    highlights: list[str],
    tail_lines: list[str],
) -> str:
    """将构建输出整理为面向飞书阅读的精简脱敏 Markdown 摘要。"""
    commit_hash = ""
    reused = False
    verified = False
    packages: list[str] = []
    direct_links: list[tuple[str, str]] = []
    seen_direct_urls: set[str] = set()
    doc_urls: list[str] = []

    pkg_re = re.compile(r"package:\s+name='([^']+)'\s+versionCode='([^']+)'\s+versionName='([^']+)'")
    target_re = re.compile(r"^\[目标\]\s+\S+\s+([0-9a-fA-F]{7,40})\b")
    done_re = re.compile(r"成功：(.+?)\s+token=\S+\s+url=(https?://\S+)")
    direct_re = re.compile(r"^\[直链\]\s+(.+?)\s+url=(https?://\S+)")

    for line in highlights:
        if not commit_hash:
            mt = target_re.search(line)
            if mt:
                commit_hash = mt.group(1)[:12]
        if line.startswith("[跳过构建]"):
            reused = True
            verified = True
        if "APK 签名验证通过" in line:
            verified = True
        mp = pkg_re.search(line)
        if mp:
            pkg_desc = f"`{mp.group(1)}` · v{mp.group(3)}（{mp.group(2)}）"
            if pkg_desc not in packages:
                packages.append(pkg_desc)
        md = done_re.search(line) or direct_re.search(line)
        if md:
            label = md.group(1).strip()
            url = md.group(2).strip()
            if url not in seen_direct_urls:
                seen_direct_urls.add(url)
                direct_links.append((label, url))
            continue
        for url in URL_RE.findall(line):
            if url not in seen_direct_urls and url not in doc_urls:
                doc_urls.append(url)

    if ok:
        title_suffix = "（命中缓存，未重编）" if reused else ""
        branch_line = f"- 分支：`{cmd.ref}`（`{commit_hash}`）" if commit_hash else f"- 分支：`{cmd.ref}`"
        lines = [
            f"✅ **直连打包完成{title_suffix}**（{int(elapsed_sec)}s）",
            branch_line,
            f"- 环境：`{cmd.env}`",
        ]
        if cmd.version_name:
            lines.append(f"- 目标版本：`v{cmd.version_name}`")
        if cmd.force:
            lines.append("- 模式：强制重打（`--force`）")
        if packages:
            verify_tag = " · 验签通过" if verified else ""
            if len(packages) == 1:
                lines.append(f"- 包信息：{packages[0]}{verify_tag}")
            else:
                lines.append(f"- 包信息（{len(packages)} 个，已验签）：")
                for p_desc in packages:
                    lines.append(f"  - {p_desc}")
        elif verified:
            lines.append("- 验签：APK 签名验证通过")

        if direct_links:
            lines.append("")
            lines.append("**📥 APK 下载直链**")
            for label, url in direct_links:
                lines.append(f"- [{label}]({url})")

        if doc_urls:
            lines.append("")
            lines.append("**📄 产物汇总文档**" if direct_links else "**产物链接**")
            for url in doc_urls[-3:]:
                lines.append(f"- {url}")

        # 兼容极简自定义/测试脚本：未解析到结构化包信息与直链时，保留脱敏后的简要摘要
        if not packages and not direct_links:
            filtered = [
                h
                for h in highlights
                if not h.startswith(("[目录]", "[导出]", "[计时]"))
                and "~/" not in h
                and "pid=" not in h
            ]
            if filtered:
                lines.append("")
                lines.append("**构建摘要**")
                for item in filtered[-6:]:
                    lines.append(f"- {item[:220]}")
        return "\n".join(lines)

    reason = f"超过 {int(elapsed_sec)}s 超时已终止" if timed_out else f"脚本退出码 {returncode}"
    lines = [
        f"❌ **直连打包失败**（{reason}）",
        f"- 分支：`{cmd.ref}`",
        f"- 环境：`{cmd.env}`",
    ]
    err_lines = [line for line in tail_lines if line][-8:]
    if err_lines:
        lines.append("")
        lines.append("**关键错误输出**")
        lines.append("```")
        lines.extend(line[:240] for line in err_lines)
        lines.append("```")
    return "\n".join(lines)


async def run_direct_build(
    *,
    script_path: str,
    cmd: BuildCommand,
    timeout_sec: int,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
    on_process: Callable[[asyncio.subprocess.Process | None], None] | None = None,
) -> BuildExecutionResult:
    """以非 shell 参数数组方式执行本地构建脚本，并实时回调进度。"""
    script = resolve_build_script(script_path)
    if script.suffix.lower() == ".py":
        argv = [sys.executable, "-Bu", str(script), cmd.ref, "--env", cmd.env, "--sync-publish"]
    else:
        argv = ["/bin/bash", str(script), cmd.ref, "--env", cmd.env, "--sync-publish"]
    if cmd.version_name:
        argv.extend(["--version-name", cmd.version_name])
    if cmd.force:
        argv.append("--force")

    env = build_runtime_env()
    env.setdefault("HOME", os.path.expanduser("~"))
    env["PYTHONUNBUFFERED"] = "1"

    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    if on_process is not None:
        on_process(proc)

    highlights: list[str] = []
    tail_lines: list[str] = []
    timed_out = False

    async def _consume_output() -> None:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            clean = sanitize_build_line(raw.decode("utf-8", errors="replace"))
            if not clean:
                continue
            tail_lines.append(clean)
            if len(tail_lines) > 30:
                del tail_lines[:-30]
            if _is_highlight_line(clean):
                highlights.append(clean)
                if len(highlights) > 40:
                    del highlights[:-40]
            if on_progress is not None:
                await on_progress(clean)

    reader_task = asyncio.create_task(_consume_output())
    try:
        await asyncio.wait_for(proc.wait(), timeout=float(timeout_sec))
    except asyncio.TimeoutError:
        timed_out = True
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
        except ProcessLookupError:
            pass
    finally:
        await asyncio.gather(reader_task, return_exceptions=True)
        if on_process is not None:
            on_process(None)

    elapsed = time.monotonic() - started
    returncode = proc.returncode if proc.returncode is not None else -1
    ok = (not timed_out) and returncode == 0
    summary = format_build_summary(
        cmd=cmd,
        ok=ok,
        timed_out=timed_out,
        returncode=returncode,
        elapsed_sec=elapsed,
        highlights=highlights,
        tail_lines=tail_lines,
    )
    err_text = ""
    if not ok:
        if timed_out:
            err_text = f"打包超时（>{timeout_sec}s）"
        else:
            err_text = (tail_lines[-1] if tail_lines else f"exit={returncode}")[:240]

    return BuildExecutionResult(
        ok=ok,
        returncode=returncode,
        timed_out=timed_out,
        elapsed_sec=elapsed,
        summary_markdown=summary,
        error=err_text,
    )

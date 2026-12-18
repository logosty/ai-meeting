"""白名单验证执行器（D06）：只接受 check_id，禁止任意 shell 命令，执行前后核对快照一致性并脱敏输出。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_meeting.adapters.git_snapshot import canonicalize_root, capture_stable_snapshot
from ai_meeting.application.security import redact_text
from ai_meeting.domain.enums import CheckResultStatus, ErrorCode
from ai_meeting.domain.errors import MeetingError


@dataclass
class CheckRunOutcome:
    check_id: str
    snapshot_id: str
    status: CheckResultStatus
    exit_code: int | None
    summary_text: str
    config_digest: str


def compute_check_config_digest(check_cfg: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(check_cfg, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def run_whitelisted_check(
    *,
    project_root: str | Path,
    check_id: str,
    check_cfg: dict[str, Any],
    expected_snapshot_id: str,
    baseline_commit: str | None = None,
    allowed_paths: list[str] | None = None,
) -> CheckRunOutcome:
    """运行用户预先授权的白名单检查，执行前后核对 snapshot_id 一致性。"""
    root = canonicalize_root(project_root)
    argv = check_cfg.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"检查项 {check_id} 缺少有效的 argv 列表。", http_status=400)

    rel_cwd = check_cfg.get("cwd", ".")
    cwd = Path(os.path.realpath(root / rel_cwd))
    try:
        cwd.relative_to(root)
    except ValueError as exc:
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"检查项 {check_id} 的 cwd 越界。", http_status=400) from exc

    allow_env = check_cfg.get("env_allowlist") or ["PATH", "HOME", "LANG", "LC_ALL"]
    clean_env = {k: os.environ[k] for k in allow_env if k in os.environ}
    timeout_sec = int(check_cfg.get("timeout_sec", 120))
    cfg_digest = compute_check_config_digest(check_cfg)

    # 执行前核对快照一致
    before_snap = capture_stable_snapshot(
        root, baseline_commit=baseline_commit, allowed_paths=allowed_paths or []
    )
    if before_snap.snapshot_id != expected_snapshot_id:
        return CheckRunOutcome(
            check_id=check_id,
            snapshot_id=expected_snapshot_id,
            status=CheckResultStatus.STALE,
            exit_code=None,
            summary_text="检查启动前工作区已偏离待测快照。",
            config_digest=cfg_digest,
        )

    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=clean_env,
            shell=False,
            capture_output=True,
            timeout=timeout_sec,
            check=False,
        )
        raw_out = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", errors="replace")
        summary = redact_text(raw_out).strip()
        if len(summary) > 1500:
            summary = summary[-1500:]
        exit_code = proc.returncode
        if exit_code == 0:
            status = CheckResultStatus.PASS
        elif exit_code == 5:
            # pytest exit code 5 表示未收集到测试（空/全跳过视为未通过）
            status = CheckResultStatus.SKIPPED
        else:
            status = CheckResultStatus.FAIL
    except subprocess.TimeoutExpired:
        return CheckRunOutcome(
            check_id=check_id,
            snapshot_id=expected_snapshot_id,
            status=CheckResultStatus.TIMEOUT,
            exit_code=None,
            summary_text=f"检查 {check_id} 超时（>{timeout_sec}s）。",
            config_digest=cfg_digest,
        )
    except OSError as exc:
        return CheckRunOutcome(
            check_id=check_id,
            snapshot_id=expected_snapshot_id,
            status=CheckResultStatus.UNKNOWN,
            exit_code=None,
            summary_text=f"检查执行失败: {redact_text(str(exc))}",
            config_digest=cfg_digest,
        )

    # 执行后核对快照一致（测试期间工作区被改则作废为 STALE）
    after_snap = capture_stable_snapshot(
        root, baseline_commit=baseline_commit, allowed_paths=allowed_paths or []
    )
    if after_snap.snapshot_id != expected_snapshot_id:
        return CheckRunOutcome(
            check_id=check_id,
            snapshot_id=expected_snapshot_id,
            status=CheckResultStatus.STALE,
            exit_code=exit_code,
            summary_text="检查执行期间工作区发生变化，结果已作废（STALE）。",
            config_digest=cfg_digest,
        )

    return CheckRunOutcome(
        check_id=check_id,
        snapshot_id=expected_snapshot_id,
        status=status,
        exit_code=exit_code,
        summary_text=summary or f"exit_code={exit_code}",
        config_digest=cfg_digest,
    )

"""只读 Git 快照适配器（D06）：绝不修改索引或工作树，精确捕获已暂存/未暂存/未跟踪/删除/重命名/边界异常。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError

MAX_SNAPSHOT_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB


@dataclass
class SnapshotResult:
    snapshot_id: str
    canonical_root: str
    baseline_commit: str
    head_commit: str
    scope_complete: bool
    manifest: list[dict[str, Any]]
    unreadable_or_blocked: list[dict[str, str]]


def _run_git_readonly(root: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"Git 只读命令失败 ({' '.join(args)}): {err}",
            http_status=400,
        )
    return proc.stdout


def canonicalize_root(project_root: str | Path) -> Path:
    """解析真实物理根目录，防止符号链接别名绕过写锁。"""
    p = Path(project_root).expanduser()
    if not p.exists():
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"项目目录不存在: {project_root}", http_status=400)
    return Path(os.path.realpath(p))


def validate_rel_path(canonical_root: Path, rel_path: str) -> Path:
    """校验相对路径不越界且不通过符号链接指向工作区外部。"""
    if os.path.isabs(rel_path):
        raise MeetingError(ErrorCode.INVALID_PAYLOAD, f"禁止绝对路径: {rel_path}", http_status=400)
    candidate = canonical_root / rel_path
    # 逐级检查符号链接指向是否在 canonical_root 内
    resolved = Path(os.path.realpath(candidate))
    try:
        resolved.relative_to(canonical_root)
    except ValueError as exc:
        raise MeetingError(
            ErrorCode.INVALID_PAYLOAD,
            f"路径越界或包含指向工作区外的符号链接: {rel_path}",
            http_status=400,
        ) from exc
    return resolved


def _path_in_allowed_scope(rel_path: str, allowed_paths: list[str]) -> bool:
    if not allowed_paths:
        return True
    norm = rel_path.replace("\\", "/")
    for ap in allowed_paths:
        ap_norm = ap.rstrip("/").replace("\\", "/")
        if norm == ap_norm or norm.startswith(ap_norm + "/"):
            return True
    return False


def _compute_snapshot_once(
    root: Path,
    baseline_commit: str | None,
    allowed_paths: list[str],
    max_file_bytes: int = MAX_SNAPSHOT_FILE_BYTES,
) -> SnapshotResult:
    head_commit = _run_git_readonly(root, "rev-parse", "HEAD").decode("utf-8").strip()
    baseline = (
        _run_git_readonly(root, "rev-parse", baseline_commit).decode("utf-8").strip()
        if baseline_commit
        else head_commit
    )

    # 1. 工作区状态（含已暂存、未暂存、未跟踪、重命名、冲突）
    status_raw = _run_git_readonly(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    tokens = [t for t in status_raw.split(b"\x00") if t]

    changes: dict[str, str] = {}  # rel_path -> status_code
    unreadable_or_blocked: list[dict[str, str]] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx].decode("utf-8", errors="replace")
        idx += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path_a = entry[3:]
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            # -z 模式下重命名后紧跟原路径 token
            orig_path = tokens[idx].decode("utf-8", errors="replace") if idx < len(tokens) else ""
            idx += 1
            if orig_path:
                changes[orig_path] = "D"
            changes[path_a] = "R"
        elif "U" in xy or xy in ("AA", "DD"):
            unreadable_or_blocked.append({"path": path_a, "reason": f"UNMERGED:{xy}"})
            changes[path_a] = xy
        else:
            changes[path_a] = xy.strip() or "?"

    # 2. 若 baseline != HEAD，补充基线到 HEAD 的差异路径
    if baseline != head_commit:
        diff_raw = _run_git_readonly(root, "diff", "--name-status", "-z", baseline, "HEAD")
        dtokens = [t for t in diff_raw.split(b"\x00") if t]
        didx = 0
        while didx < len(dtokens):
            st = dtokens[didx].decode("utf-8", errors="replace")
            didx += 1
            if st.startswith(("R", "C")) and didx + 1 < len(dtokens):
                old_p = dtokens[didx].decode("utf-8", errors="replace")
                new_p = dtokens[didx + 1].decode("utf-8", errors="replace")
                didx += 2
                changes.setdefault(old_p, "D")
                changes.setdefault(new_p, "M")
            elif didx < len(dtokens):
                p = dtokens[didx].decode("utf-8", errors="replace")
                didx += 1
                changes.setdefault(p, st)

    manifest: list[dict[str, Any]] = []
    for rel_path in sorted(changes):
        if not _path_in_allowed_scope(rel_path, allowed_paths):
            continue
        code = changes[rel_path]
        candidate = root / rel_path

        # 检查向外符号链接
        if candidate.is_symlink():
            resolved = Path(os.path.realpath(candidate))
            try:
                resolved.relative_to(root)
            except ValueError:
                unreadable_or_blocked.append({"path": rel_path, "reason": "EXTERNAL_SYMLINK"})
                continue

        # 检查 gitlink / 子模块目录
        if candidate.is_dir() and (candidate / ".git").exists():
            unreadable_or_blocked.append({"path": rel_path, "reason": "SUBMODULE_DIRTY"})
            continue

        if not candidate.exists() and not candidate.is_symlink():
            manifest.append(
                {
                    "path": rel_path,
                    "change_type": "D" if "D" in code else code,
                    "mode": "000000",
                    "sha256": None,
                    "size": 0,
                    "binary": False,
                }
            )
            continue

        try:
            real_file = validate_rel_path(root, rel_path)
            if real_file.is_dir():
                continue
            stat = real_file.stat()
            if stat.st_size > max_file_bytes:
                unreadable_or_blocked.append({"path": rel_path, "reason": f"OVERSIZE:{stat.st_size}"})
                continue
            raw_bytes = real_file.read_bytes()
        except MeetingError as exc:
            unreadable_or_blocked.append({"path": rel_path, "reason": exc.message})
            continue
        except OSError as exc:
            unreadable_or_blocked.append({"path": rel_path, "reason": f"UNREADABLE:{exc}"})
            continue

        is_bin = b"\x00" in raw_bytes[:8192]
        sha = hashlib.sha256(raw_bytes).hexdigest()
        mode = f"{stat.st_mode & 0o777:06o}"
        manifest.append(
            {
                "path": rel_path,
                "change_type": code,
                "mode": mode,
                "sha256": sha,
                "size": len(raw_bytes),
                "binary": is_bin,
            }
        )

    scope_complete = len(unreadable_or_blocked) == 0
    snap_obj = {
        "canonical_root": str(root),
        "baseline_commit": baseline,
        "head_commit": head_commit,
        "allowed_paths": sorted(allowed_paths),
        "scope_complete": scope_complete,
        "manifest": manifest,
        "unreadable_or_blocked": sorted(unreadable_or_blocked, key=lambda x: x["path"]),
    }
    snapshot_id = hashlib.sha256(
        json.dumps(snap_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return SnapshotResult(
        snapshot_id=snapshot_id,
        canonical_root=str(root),
        baseline_commit=baseline,
        head_commit=head_commit,
        scope_complete=scope_complete,
        manifest=manifest,
        unreadable_or_blocked=unreadable_or_blocked,
    )


def capture_stable_snapshot(
    project_root: str | Path,
    *,
    baseline_commit: str | None = None,
    allowed_paths: list[str] | None = None,
    readonly_copy_dir: Path | None = None,
) -> SnapshotResult:
    """采集代码快照并做前后稳定性校验；若期间工作区被外部修改则拒绝。"""
    root = canonicalize_root(project_root)
    paths = allowed_paths or []
    first = _compute_snapshot_once(root, baseline_commit, paths)
    if readonly_copy_dir is not None and first.scope_complete:
        dest_root = readonly_copy_dir / first.snapshot_id
        if dest_root.exists():
            shutil.rmtree(dest_root)
        dest_root.mkdir(parents=True, exist_ok=True)
        for item in first.manifest:
            if item["sha256"] is None:
                continue
            src_f = root / item["path"]
            dst_f = dest_root / item["path"]
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)
            try:
                os.chmod(dst_f, 0o444)
            except OSError:
                pass
    second = _compute_snapshot_once(root, baseline_commit, paths)
    if first.snapshot_id != second.snapshot_id:
        raise MeetingError(
            ErrorCode.STALE_SNAPSHOT,
            "快照采集期间工作区发生外部变化，请确认停止外部编辑后重试。",
            retryable=True,
            recovery_action="请停止并发修改工作树并重新生成快照。",
            http_status=409,
        )
    return second

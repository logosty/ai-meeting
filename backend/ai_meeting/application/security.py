"""凭据生成、摘要校验、本机管理令牌与日志脱敏工具。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any


_SENSITIVE_RE = re.compile(
    r"(?i)((?:authorization\s*[:=]\s*)?bearer\s+[^\s'\";,}]+|(?:binding|token|secret|password)\s*[:=]\s*['\"]?[^\s'\",}]+)"
)


def hash_secret(raw: str) -> str:
    """计算凭据 SHA-256 摘要，数据库只存摘要不存明文。"""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def canonical_json(obj: Any) -> str:
    """规范 JSON 序列化，用于幂等参数哈希和提案摘要。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def payload_hash(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def generate_binding() -> str:
    return secrets.token_urlsafe(32)


def redact_text(text: str) -> str:
    """脱敏日志或错误输出中的凭据片段。"""
    return _SENSITIVE_RE.sub("[REDACTED]", text)


def load_or_create_admin_token(token_path: Path) -> str:
    """读取或初始化本机管理密码（默认 0827，可通过 AI_MEETING_ADMIN_PASSWORD 覆盖），与参会 binding 分离。"""
    env_pwd = os.environ.get("AI_MEETING_ADMIN_PASSWORD", "").strip()
    if env_pwd:
        return env_pwd
    token_path.parent.mkdir(parents=True, exist_ok=True)
    if token_path.exists():
        val = token_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    token = "0827"
    token_path.write_text(token, encoding="utf-8")
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    return token

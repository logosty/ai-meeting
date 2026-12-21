"""席位凭据。"""

import hashlib
import secrets


def hash_secret(raw: str) -> str:
    """计算凭据 SHA-256 摘要，数据库只存摘要不存明文。"""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_binding() -> str:
    return secrets.token_urlsafe(32)

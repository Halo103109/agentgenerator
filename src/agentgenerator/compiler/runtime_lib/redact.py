"""日志 / 链路追踪脱敏：自动遮盖 sk-...、Bearer ...、api_key / token / secret 等敏感信息。"""
from __future__ import annotations

import re
from typing import Any, Iterable

__all__ = ["MASK", "redact", "redact_text", "redact_literals", "is_sensitive_key"]

MASK = "***"

_SENSITIVE_KEY = re.compile(
    r"(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|^token$|_token$|^secret$|_secret$|"
    r"client[_-]?secret|password|passwd|authorization|credential|cookie)",
    re.IGNORECASE,
)

# 用 re.ASCII：``\b`` 只把 ASCII 字母数字当作单词字符；同时允许环境变量前缀（如 CPIC_API_TOKEN=、DB_PASSWORD=），
# 避免 ``_`` 属于 ``\w`` 导致 ``\b`` 失效，也不会误伤 ``secret_ref=`` / ``max_tokens=``。
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}", re.ASCII), "sk-" + MASK),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{4,}", re.ASCII), "Bearer " + MASK),
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9])([A-Za-z0-9_.\-]*(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|"
            r"token|secret|password|passwd))"
            r"(\s*[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*)([^\s\"',;&}]+)",
            re.ASCII,
        ),
        r"\1\2" + MASK,
    ),
]


def is_sensitive_key(key: Any) -> bool:
    return isinstance(key, str) and bool(_SENSITIVE_KEY.search(key))


def redact_text(text: str, *, secrets: Iterable[str] = ()) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    if secrets:
        for secret in sorted({s for s in secrets if isinstance(s, str) and len(s) >= 6}, key=len, reverse=True):
            if secret in text:
                text = text.replace(secret, MASK)
    return text


def redact_literals(value: Any, secrets: Iterable[str], _depth: int = 0) -> Any:
    """按已配置凭证明文字面量做递归兜底脱敏（防上游错误体无前缀回显凭证）。"""
    items = tuple(sorted({s for s in secrets if isinstance(s, str) and len(s) >= 6}, key=len, reverse=True))
    if not items:
        return value
    if _depth > 20:
        return MASK
    if isinstance(value, str):
        for s in items:
            if s in value:
                value = value.replace(s, MASK)
        return value
    if isinstance(value, dict):
        return {k: redact_literals(v, items, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(redact_literals(v, items, _depth + 1) for v in value)
    return value


def redact(value: Any, _depth: int = 0, *, secrets: Iterable[str] = ()) -> Any:
    """递归脱敏（dict / list / tuple / str），返回新对象，不修改入参。"""
    if _depth > 20:
        return MASK
    if isinstance(value, str):
        return redact_text(value, secrets=secrets)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if is_sensitive_key(key) and item not in (None, "", False):
                out[key] = MASK
            else:
                out[key] = redact(item, _depth + 1, secrets=secrets)
        return out
    if isinstance(value, (list, tuple)):
        return type(value)(redact(item, _depth + 1, secrets=secrets) for item in value)
    return value

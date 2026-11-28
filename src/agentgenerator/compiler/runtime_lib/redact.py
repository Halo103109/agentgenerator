"""日志 / 链路追踪脱敏：自动遮盖 sk-...、Bearer ...、api_key / token / secret 等敏感信息。"""
from __future__ import annotations

import re
from typing import Any

__all__ = ["MASK", "redact", "redact_text", "is_sensitive_key"]

MASK = "***"

_SENSITIVE_KEY = re.compile(
    r"(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|^token$|_token$|^secret$|_secret$|"
    r"client[_-]?secret|password|passwd|authorization|credential|cookie)",
    re.IGNORECASE,
)

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "sk-" + MASK),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{4,}"), "Bearer " + MASK),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|secret|password|passwd)"
            r"(\s*[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*)([^\s\"',;&}]+)"
        ),
        r"\1\2" + MASK,
    ),
]


def is_sensitive_key(key: Any) -> bool:
    return isinstance(key, str) and bool(_SENSITIVE_KEY.search(key))


def redact_text(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact(value: Any, _depth: int = 0) -> Any:
    """递归脱敏（dict / list / tuple / str），返回新对象，不修改入参。"""
    if _depth > 20:
        return MASK
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if is_sensitive_key(key) and item not in (None, "", False):
                out[key] = MASK
            else:
                out[key] = redact(item, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return type(value)(redact(item, _depth + 1) for item in value)
    return value

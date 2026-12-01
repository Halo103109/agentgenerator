"""工作台服务统一业务异常。"""
from __future__ import annotations

import json
from typing import Any

__all__ = ["ServiceError"]


class ServiceError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False, default=str))
        self.status, self.detail = status, detail

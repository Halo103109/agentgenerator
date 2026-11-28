"""结构化诊断信息（导入校验、Spec 校验、缺口检查共用）。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

Level = Literal["error", "warning", "info"]


class Diagnostic(BaseModel):
    level: Level
    code: str
    message: str
    node_id: str | None = None
    edge_id: str | None = None

    def __str__(self) -> str:  # pragma: no cover - 便于调试
        where = self.node_id or self.edge_id or "-"
        return f"[{self.level}] {self.code} @{where}: {self.message}"


def has_errors(diagnostics: list[Diagnostic]) -> bool:
    return any(d.level == "error" for d in diagnostics)

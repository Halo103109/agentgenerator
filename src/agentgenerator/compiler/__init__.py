"""单一编译器：AgentSpec → 零私有依赖的 LangGraph 代码包（Compile-to-Run）。"""
from __future__ import annotations

from typing import Any

__all__ = ["compile_spec", "CompileResult", "ManagedFilesModifiedError", "SpecValidationError", "UnsafeOutputPathError"]


def __getattr__(name: str) -> Any:  # 延迟导入，避免与 models.spec 循环依赖
    if name in __all__:
        from . import codegen
        return getattr(codegen, name)
    raise AttributeError(name)

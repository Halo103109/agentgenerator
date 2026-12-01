"""生成包 ``agent/`` 的 import 白名单静态门禁（纯标准库、零私有依赖）。

本文件会被原样拷进生成包的 ``tests/_import_guard.py``，平台侧测试 / CI 脚本与生成包自带烟雾测试共用同一套规则：

- 允许：Python 标准库（``sys.stdlib_module_names``，但禁用可绕过白名单的动态导入模块 ``importlib`` 等）、
  相对导入、生成包自身（``agent``）、核心第三方白名单 ``langgraph`` / ``langchain_core`` / ``httpx`` / ``pydantic``；
- 可选 extras 显式放行：``persist`` / ``schema`` / ``otel`` / ``mcp``（见 :data:`EXTRA_MODULES`）；
- 拦下：私有导入 ``agentgenerator``、任何非白名单第三方库，以及动态导入 / 执行绕过
  （``__import__`` / ``eval`` / ``exec`` / ``compile`` / ``__builtins__`` / ``builtins``）。

违规以 ``文件路径:行号: 原因`` 报告。
"""
from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

__all__ = [
    "CORE_THIRD_PARTY",
    "EXTRA_MODULES",
    "FORBIDDEN_MODULES",
    "FORBIDDEN_NAMES",
    "PACKAGE_NAME",
    "Violation",
    "allowed_roots",
    "check_source",
    "check_package",
    "format_violations",
]

PACKAGE_NAME = "agent"
PRIVATE_ROOT = "agentgenerator"
CORE_THIRD_PARTY = frozenset({"langgraph", "langchain_core", "httpx", "pydantic"})
EXTRA_MODULES: dict[str, frozenset[str]] = {
    # 持久化：SQLite / Postgres saver（位于 langgraph.checkpoint.* 之下）+ psycopg + EncryptedSerializer 依赖的 pycryptodome
    "persist": frozenset({"psycopg", "psycopg_pool", "aiosqlite", "Crypto"}),
    "schema": frozenset({"jsonschema", "referencing"}),
    "otel": frozenset({"opentelemetry"}),
    "mcp": frozenset({"mcp"}),
}
# 标准库里可绕过静态白名单的动态导入 / 执行模块
FORBIDDEN_MODULES = frozenset({"importlib", "imp", "runpy", "pkgutil", "zipimport", "builtins"})
# 动态导入 / 执行原语（作为名字出现即拦截，包括 ``f = eval`` 这类别名绕过）
FORBIDDEN_NAMES = frozenset({"__import__", "eval", "exec", "compile", "__builtins__"})
_STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    reason: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.reason}"


def allowed_roots(extras: Iterable[str] = ()) -> frozenset[str]:
    roots = set(CORE_THIRD_PARTY) | {PACKAGE_NAME}
    for name in extras:
        name = name.strip()
        if not name:
            continue
        if name not in EXTRA_MODULES:
            raise ValueError(f"未知 extra: {name!r}（可选 {sorted(EXTRA_MODULES)}）")
        roots |= EXTRA_MODULES[name]
    return frozenset(roots)


def _module_reason(module: str, allowed: frozenset[str]) -> str | None:
    root = module.split(".")[0]
    if root == PRIVATE_ROOT:
        return f"私有导入 {module}（生成包必须零 agentgenerator 依赖）"
    if root in FORBIDDEN_MODULES:
        return f"禁止导入 {module}（动态导入 / 执行绕过）"
    if root in allowed or root in _STDLIB:
        return None
    return f"非白名单依赖 {module}（只允许标准库 + {sorted(CORE_THIRD_PARTY)} + 显式 extras）"


def check_source(source: str, path: str = "<string>", extras: Iterable[str] = ()) -> list[Violation]:
    """扫描一段源码，返回违规列表（语法错误也算违规）。"""
    allowed = allowed_roots(extras)
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return [Violation(path, exc.lineno or 0, f"语法错误: {exc.msg}")]
    out: list[Violation] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import):
            for alias in node.names:
                reason = _module_reason(alias.name, allowed)
                if reason:
                    out.append(Violation(path, line, reason))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                reason = _module_reason(node.module or "", allowed)
                if reason:
                    out.append(Violation(path, line, reason))
            for alias in node.names:  # from x import __import__ / eval 等
                if alias.name in FORBIDDEN_NAMES:
                    out.append(Violation(path, line, f"禁止引用 {alias.name}（动态导入 / 执行绕过）"))
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            out.append(Violation(path, line, f"禁止使用 {node.id}（动态导入 / 执行绕过）"))
        elif isinstance(node, ast.Attribute):
            if node.attr in ("__import__", "__builtins__"):
                out.append(Violation(path, line, f"禁止访问 .{node.attr}（动态导入 / 执行绕过）"))
        elif isinstance(node, ast.Constant) and node.value in ("__import__", "__builtins__"):
            out.append(Violation(path, line, f"禁止以字符串引用 {node.value}（getattr 绕过）"))
    return sorted(set(out), key=lambda v: (v.path, v.line, v.reason))


def check_package(root: str | Path, extras: Iterable[str] = ()) -> list[Violation]:
    """扫描生成包：``root`` 可以是 Bot 目录（含 ``agent/``）或 ``agent/`` 目录本身。"""
    base = Path(root)
    agent_dir = base / PACKAGE_NAME if (base / PACKAGE_NAME).is_dir() else base
    if not agent_dir.is_dir():
        raise FileNotFoundError(f"找不到生成包目录: {agent_dir}")
    extras = tuple(extras)
    out: list[Violation] = []
    for path in sorted(agent_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        out.extend(check_source(path.read_text(encoding="utf-8"), str(path), extras))
    return out


def format_violations(violations: Iterable[Violation]) -> str:
    return "\n".join(str(v) for v in violations)

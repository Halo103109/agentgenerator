"""安全受限表达式求值器：功能 + 防注入。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from agentgenerator.compiler.runtime_lib import expr as expr_mod
from agentgenerator.compiler.runtime_lib.expr import ExprError, compile_expr, evaluate, referenced_names

POLICY = {"status": "有效", "effective_date": "2026-10-01", "waiting_period_days": 90, "annual_deductible": 10000}


@pytest.mark.parametrize("source,scope,expected", [
    ('policy["status"] == "有效"', {"policy": POLICY}, True),
    ("days_between(policy['effective_date'], '2026-11-20') < policy['waiting_period_days']", {"policy": POLICY}, True),
    ("max(total - policy['annual_deductible'], 0) * 0.6", {"policy": POLICY, "total": 30000}, 12000.0),
    ('"a" if x > 1 else "b"', {"x": 2}, "a"),
    ("1 < x <= 3", {"x": 3}, True),
    ("intent in ['precheck', 'other'] and not done", {"intent": "precheck", "done": False}, True),
    ("missing_field is None", {}, True),
    ("coalesce(a, b, 3)", {"a": None, "b": None}, 3),
    ("get(policy, 'nope', 'dflt')", {"policy": POLICY}, "dflt"),
    ("水位 >= 警戒水位", {"水位": 5.2, "警戒水位": 5.0}, True),     # 上游中文条件
    ("len(items) + -1", {"items": [1, 2]}, 1),
    ("{'k': [1, (2, 3)]}['k'][1][0]", {}, 2),
])
def test_evaluates_whitelisted_expressions(source, scope, expected):
    assert evaluate(source, scope) == expected


@pytest.mark.parametrize("attack", [
    "__import__('os').system('echo pwned')",
    "open('/etc/passwd').read()",
    "().__class__.__bases__[0].__subclasses__()",
    "policy.__class__",
    "eval('1+1')",
    "exec('x=1')",
    "getattr(policy, 'keys')",
    "globals()",
    "(lambda: 1)()",
    "[x for x in range(10)]",
    "{x: 1 for x in 'ab'}",
    "f'{policy}'",
    "9 ** 999999",
    "_secret",
    "__builtins__",
    "x := 1",
    "items[0:2]",
    "len(*items)",
    "int('1', base=2)",
    "{**policy}",
    "import os",
    "1; 2",
    "a" * 2000,
    "b'bytes'",
])
def test_rejects_injection_attempts(attack):
    with pytest.raises(ExprError):
        compile_expr(attack)


@pytest.mark.parametrize("source,scope", [
    ("'a' * 100000000", {}),
    ("s * n", {"s": "x", "n": 10**9}),
    ("[0] * n", {"n": 10**9}),
    ("s + s", {"s": "x" * 6000}),
])
def test_blocks_resource_exhaustion_at_runtime(source, scope):
    started = time.perf_counter()
    with pytest.raises(ExprError):
        evaluate(source, scope)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("source,scope", [
    ('policy["status"]', {"policy": None}),
    ("x > 1", {"x": None}),
    ("1 / zero", {"zero": 0}),
    ("d['missing']", {"d": {}}),
    ("days_between('bad', '2026-01-01')", {}),
])
def test_runtime_errors_become_expr_error(source, scope):
    with pytest.raises(ExprError):
        evaluate(source, scope)


def test_no_builtin_eval_used():
    source = Path(expr_mod.__file__).read_text(encoding="utf-8")
    code_lines = [ln for ln in source.splitlines() if not ln.lstrip().startswith(("#", '"', "-"))]
    joined = "\n".join(code_lines)
    assert "eval(" not in joined.replace("evaluate(", "").replace("_Evaluator(", "").replace("def evaluate", "")
    assert "exec(" not in joined and "compile(" not in joined.replace("compile_expr(", "")


def test_referenced_names_excludes_functions():
    assert referenced_names("days_between(a, today()) > max(b, 0)") == {"a", "b"}

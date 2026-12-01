"""安全受限表达式求值器（基于 Python AST 白名单，绝不调用 eval/exec）。

规则节点与决策边的条件都用它求值：毫秒级、确定性、不调大模型。

支持：
- 字面量：数字、字符串、True/False/None、列表/元组/字典
- 变量：直接引用 State 字段名（支持中文标识符，如 ``水位 >= 警戒水位``）；未定义的字段取 None
- 运算：+ - * / // %、比较（含链式比较、in / not in / is / is not）、and / or / not、三元 ``a if c else b``
- 下标：``policy["status"]``、``items[0]``（不支持切片）
- 白名单函数：见 ``SAFE_FUNCTIONS``；``today()`` 读取只读业务时钟（未注入时回退系统当前日期）

求值失败分两类（Rule 节点四态语义的基础）：
- :class:`MissingInputError`（``missing_input``）：失败的运算 / 函数调用里有 None 参与（上游字段缺失或为空），
  如 ``None > 0``、``None["k"]``、``days_between(None, ...)``；``coalesce`` / ``x is None`` 等正常产出时不算失败；
- :class:`ExprError`（``eval_error``）：除零、类型不匹配、缺键、非法日期、越界等其余求值异常。

拒绝：属性访问（``x.__class__``）、任意未登记的函数调用、lambda、推导式、f-string、
幂运算、以下划线开头的名字、字符串/列表乘法、超长表达式、超深嵌套等。
"""
from __future__ import annotations

import ast
import operator
from datetime import date, datetime, tzinfo
from functools import lru_cache
from typing import Any, Callable, Mapping

__all__ = [
    "ExprError",
    "MissingInputError",
    "SAFE_FUNCTIONS",
    "compile_expr",
    "evaluate",
    "business_today",
    "referenced_names",
    "is_valid_expr",
]

MAX_EXPR_LENGTH = 1000
MAX_AST_NODES = 200
MAX_DEPTH = 30
MAX_STR_RESULT = 10_000


class ExprError(ValueError):
    """表达式不合法（编译期）或求值失败（运行期）。

    ``status``：运行期失败分类（``eval_error`` / ``missing_input``）；``cause``：底层异常类型名。
    ``safe_message``：不含任何业务取值的摘要（用于日志 / 结构化错误，防止明文泄露）。
    """

    status = "eval_error"

    def __init__(self, message: str, *, cause: str = "", safe_message: str | None = None):
        super().__init__(message)
        self.cause = cause
        self.safe_message = safe_message or message


class MissingInputError(ExprError):
    """求值所需的输入缺失（None 参与了无法对空值成立的运算 / 函数调用 / 下标）。"""

    status = "missing_input"


def _resolve_tz(tz: Any) -> tzinfo | None:
    if tz is None or isinstance(tz, tzinfo):
        return tz
    from zoneinfo import ZoneInfo  # 标准库；只在注入了业务时区时才需要

    return ZoneInfo(str(tz))


def business_today(business_now: Any = None, business_tz: Any = None) -> str:
    """只读业务时钟的“今天”（ISO 日期）。

    ``business_now``：datetime / date / ISO 字符串，或返回它们的无参可调用；为空时回退系统当前时间。
    ``business_tz``：IANA 时区名（如 ``Asia/Shanghai``）或 tzinfo；带时区的 datetime 会先换算到该时区再取日期。
    """
    now = business_now() if callable(business_now) else business_now
    tz = _resolve_tz(business_tz)
    if now is None:
        return (datetime.now(tz) if tz is not None else datetime.now()).date().isoformat()
    if isinstance(now, str):
        text = now.strip()
        now = datetime.fromisoformat(text) if len(text) > 10 else date.fromisoformat(text)
    if isinstance(now, datetime):
        if tz is not None and now.tzinfo is not None:
            now = now.astimezone(tz)
        return now.date().isoformat()
    if isinstance(now, date):
        return now.isoformat()
    raise ValueError(f"business_now 必须是 datetime / date / ISO 字符串，实际为 {type(now).__name__}")


def _to_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value) >= 10:
        return date.fromisoformat(value[:10])
    if value is None:
        raise MissingInputError("无法解析为日期: None", cause="NoneType", safe_message="日期参数缺失（None）")
    raise ExprError(f"无法解析为日期: {value!r}", cause="ValueError", safe_message="无法解析为日期")


def _days_between(start: Any, end: Any) -> int:
    """end - start 的天数（ISO 日期字符串或 date）。"""
    return (_to_date(end) - _to_date(start)).days


def _today() -> str:
    return date.today().isoformat()


def _get(obj: Any, key: Any, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    if isinstance(obj, (list, tuple)) and isinstance(key, int) and -len(obj) <= key < len(obj):
        return obj[key]
    return default


def _lower(value: Any) -> Any:
    return value.lower() if isinstance(value, str) else value


def _upper(value: Any) -> Any:
    return value.upper() if isinstance(value, str) else value


def _contains(container: Any, item: Any) -> bool:
    try:
        return item in container
    except TypeError:
        return False


def _coalesce(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


SAFE_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "len": len,
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "days_between": _days_between,
    "today": _today,
    "get": _get,
    "lower": _lower,
    "upper": _upper,
    "contains": _contains,
    "coalesce": _coalesce,
}

_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

_CMP_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}

_ALLOWED_NODES: tuple[type, ...] = (
    ast.Expression,
    ast.BoolOp, ast.And, ast.Or,
    ast.BinOp, *_BIN_OPS.keys(),
    ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
    ast.Compare, *_CMP_OPS.keys(),
    ast.IfExp,
    ast.Constant,
    ast.Name, ast.Load,
    ast.Subscript,
    ast.Call,
    ast.List, ast.Tuple, ast.Dict,
)


def _check(node: ast.AST, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ExprError("表达式嵌套过深")
    if not isinstance(node, _ALLOWED_NODES):
        raise ExprError(f"不允许的语法: {type(node).__name__}")
    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise ExprError(f"不允许以下划线开头的名字: {node.id}")
    elif isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in SAFE_FUNCTIONS:
            name = node.func.id if isinstance(node.func, ast.Name) else type(node.func).__name__
            raise ExprError(f"不允许调用函数: {name}")
        if node.keywords:
            raise ExprError("函数调用不支持关键字参数")
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                raise ExprError("不允许 *args 展开")
            _check(arg, depth + 1)
        return
    elif isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Slice):
            raise ExprError("不支持切片")
    elif isinstance(node, ast.Constant):
        if not isinstance(node.value, (str, int, float, bool, type(None))):
            raise ExprError(f"不允许的常量类型: {type(node.value).__name__}")
    elif isinstance(node, ast.Dict):
        if any(key is None for key in node.keys):
            raise ExprError("不允许 ** 字典展开")
    for child in ast.iter_child_nodes(node):
        _check(child, depth + 1)


@lru_cache(maxsize=1024)
def compile_expr(source: str) -> ast.Expression:
    """解析并按白名单校验表达式，返回 AST（带缓存）。不合法时抛 ExprError。"""
    if not isinstance(source, str) or not source.strip():
        raise ExprError("表达式为空")
    if len(source) > MAX_EXPR_LENGTH:
        raise ExprError(f"表达式过长（>{MAX_EXPR_LENGTH} 字符）")
    try:
        tree = ast.parse(source.strip(), mode="eval")
    except SyntaxError as exc:
        raise ExprError(f"表达式语法错误: {exc.msg}") from None
    if sum(1 for _ in ast.walk(tree)) > MAX_AST_NODES:
        raise ExprError("表达式过于复杂")
    _check(tree)
    return tree


def is_valid_expr(source: str) -> bool:
    try:
        compile_expr(source)
    except ExprError:
        return False
    return True


def referenced_names(source: str) -> set[str]:
    """表达式引用的 State 字段名（不含白名单函数名）。"""
    tree = compile_expr(source)
    func_nodes = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    return {
        n.id for n in ast.walk(tree)
        if isinstance(n, ast.Name) and id(n) not in func_nodes
    }


_RUNTIME_ERRORS = (TypeError, KeyError, IndexError, ValueError, ZeroDivisionError, OverflowError, AttributeError)


def evaluate(source: str, scope: Mapping[str, Any] | None = None, *,
             business_now: Any = None, business_tz: Any = None) -> Any:
    """对表达式求值。scope 通常就是当前 State。所有运行期异常统一转为 ExprError（或其子类 MissingInputError）。

    ``business_now`` / ``business_tz``：只读业务时钟（``today()`` 的取值来源），未注入时回退系统当前日期。
    """
    tree = compile_expr(source)
    try:
        return _Evaluator(scope or {}, business_now, business_tz).visit(tree.body)
    except ExprError:
        raise
    except _RUNTIME_ERRORS as exc:
        name = type(exc).__name__
        raise ExprError(f"求值失败: {name}: {exc}", cause=name, safe_message=f"求值失败: {name}") from None


def _guard(operands: tuple[Any, ...], what: str, fn: Callable[[], Any]) -> Any:
    """执行一次运算；失败且有 None 参与时归类为 missing_input，否则为 eval_error。"""
    try:
        return fn()
    except ExprError:
        raise
    except _RUNTIME_ERRORS as exc:
        name = type(exc).__name__
        if any(v is None for v in operands):
            raise MissingInputError(f"输入缺失: {what} 的参数含 None（{name}: {exc}）", cause=name,
                                    safe_message=f"输入缺失: {what} 的参数含空值（{name}）") from None
        raise ExprError(f"求值失败: {what}: {name}: {exc}", cause=name,
                        safe_message=f"求值失败: {what}（{name}）") from None


class _Evaluator:
    def __init__(self, scope: Mapping[str, Any], business_now: Any = None, business_tz: Any = None):
        self.scope = scope
        self.business_now = business_now
        self.business_tz = business_tz

    def visit(self, node: ast.AST) -> Any:
        method = getattr(self, f"visit_{type(node).__name__}", None)
        if method is None:  # 理论上不可达（compile_expr 已校验）
            raise ExprError(f"不允许的语法: {type(node).__name__}")
        return method(node)

    def visit_Constant(self, node: ast.Constant) -> Any:
        return node.value

    def visit_Name(self, node: ast.Name) -> Any:
        return self.scope.get(node.id)

    def visit_List(self, node: ast.List) -> Any:
        return [self.visit(e) for e in node.elts]

    def visit_Tuple(self, node: ast.Tuple) -> Any:
        return tuple(self.visit(e) for e in node.elts)

    def visit_Dict(self, node: ast.Dict) -> Any:
        return {self.visit(k): self.visit(v) for k, v in zip(node.keys, node.values)}

    def visit_BoolOp(self, node: ast.BoolOp) -> Any:
        if isinstance(node.op, ast.And):
            value: Any = True
            for child in node.values:
                value = self.visit(child)
                if not value:
                    return value
            return value
        value = False
        for child in node.values:
            value = self.visit(child)
            if value:
                return value
        return value

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        operand = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.USub):
            return _guard((operand,), "取负", lambda: -operand)
        return _guard((operand,), "取正", lambda: +operand)

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        left = self.visit(node.left)
        right = self.visit(node.right)
        if isinstance(node.op, ast.Mult) and (
            isinstance(left, (str, list, tuple)) or isinstance(right, (str, list, tuple))
        ):
            raise ExprError("不允许字符串/列表乘法", cause="Forbidden")
        op = type(node.op)
        result = _guard((left, right), f"运算 {op.__name__}", lambda: _BIN_OPS[op](left, right))
        if isinstance(result, (str, list, tuple)) and len(result) > MAX_STR_RESULT:
            raise ExprError("结果过长", cause="Overflow")
        return result

    def visit_Compare(self, node: ast.Compare) -> Any:
        left = self.visit(node.left)
        for op, comparator in zip(node.ops, node.comparators):
            right = self.visit(comparator)
            fn, a = _CMP_OPS[type(op)], left
            if not _guard((a, right), f"比较 {type(op).__name__}", lambda: fn(a, right)):
                return False
            left = right
        return True

    def visit_IfExp(self, node: ast.IfExp) -> Any:
        return self.visit(node.body) if self.visit(node.test) else self.visit(node.orelse)

    def visit_Subscript(self, node: ast.Subscript) -> Any:
        container = self.visit(node.value)
        key = self.visit(node.slice)
        if container is None:
            raise MissingInputError(f"对空值取下标 [{key!r}]", cause="NoneType", safe_message="对空值取下标")
        return _guard((container, key), "取下标", lambda: container[key])

    def visit_Call(self, node: ast.Call) -> Any:
        name = node.func.id  # type: ignore[attr-defined]
        args = [self.visit(a) for a in node.args]
        if name == "today" and not args:  # 只读业务时钟
            try:
                return business_today(self.business_now, self.business_tz)
            except (ValueError, KeyError, OSError) as exc:  # 时钟配置非法（如未知时区）
                raise ExprError(f"业务时钟配置非法: {exc}", cause=type(exc).__name__,
                                safe_message="业务时钟配置非法") from None
        func = SAFE_FUNCTIONS[name]
        return _guard(tuple(args), f"函数 {name}()", lambda: func(*args))

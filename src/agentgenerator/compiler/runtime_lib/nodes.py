"""四类节点（rule / api / agent / human）与两类路由（决策边 / 结果边）的通用实现。

生成的 ``agent/nodes/*.py`` 只声明配置，具体行为都落在这里，保证所有 Bot 行为一致、易于审计。
本模块只依赖标准库、httpx、langgraph（零私有依赖）。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date
from typing import Any, Callable, Mapping, Sequence

from langgraph.graph import END
from langgraph.types import interrupt

from .expr import ExprError, compile_expr, evaluate
from .http import call_operation
from .redact import redact_text
from .trace import emit, traced

__all__ = [
    "make_rule_node",
    "make_api_node",
    "make_agent_node",
    "make_human_node",
    "make_decision_router",
    "make_outcome_router",
    "coerce_value",
    "extract_json_object",
    "payload_hash",
]

NodeFn = Callable[[dict], dict]


# ---------------------------------------------------------------------------
# rule：安全表达式赋值，不调大模型
# ---------------------------------------------------------------------------
def make_rule_node(node_id: str, assignments: Sequence[tuple[str, str]], deps: Any) -> NodeFn:
    for _, expr in assignments:  # 构图时即校验，非法表达式直接失败
        compile_expr(expr)

    def run(state: dict) -> dict:
        scope = dict(state)
        updates: dict[str, Any] = {}
        errors: list[dict] = []
        for field, expr in assignments:
            try:
                value = evaluate(expr, scope)
            except ExprError as exc:
                value = None
                errors.append({"node": node_id, "field": field, "error": str(exc)})
                emit(deps, "rule_error", node=node_id, field=field, error=str(exc))
            scope[field] = value
            updates[field] = value
        if assignments:
            emit(deps, "rule_eval", node=node_id, assigned={k: updates[k] for k, _ in assignments})
        if errors:
            updates["errors"] = errors
        return updates

    return traced(node_id, "rule", deps, run)


# ---------------------------------------------------------------------------
# api：确定性 HTTP 调用，按结果分类走结果边
# ---------------------------------------------------------------------------
def make_api_node(
    node_id: str,
    *,
    capability: Mapping[str, Any],
    operation: Mapping[str, Any],
    path_params: Mapping[str, str],
    query_params: Mapping[str, str],
    result_field: str | None,
    timeout_s: float,
    deps: Any,
) -> NodeFn:
    for expr in [*path_params.values(), *query_params.values()]:
        compile_expr(expr)

    def run(state: dict) -> dict:
        scope = dict(state)
        try:
            pp = {k: evaluate(e, scope) for k, e in path_params.items()}
            qp = {k: evaluate(e, scope) for k, e in query_params.items()}
            missing = [k for k, v in pp.items() if v in (None, "")]
        except ExprError as exc:
            pp, qp, missing = {}, {}, [f"参数求值失败: {exc}"]

        base_url = (getattr(deps, "endpoints", None) or {}).get(capability["id"]) or capability.get("base_url") or ""
        headers: dict[str, str] = {}
        secret_ref = capability.get("secret_ref")
        if capability.get("auth") == "bearer" and secret_ref:
            token = (getattr(deps, "secrets", None) or {}).get(secret_ref)
            if token:
                headers["Authorization"] = f"Bearer {token}"

        if missing:
            outcome, status, elapsed, error, body = "error", None, 0.0, f"缺少必填参数: {missing}", None
        else:
            result = call_operation(
                deps.get_http_client(),
                method=operation["method"],
                base_url=base_url,
                path=operation["path"],
                path_params=pp,
                query_params=qp,
                headers=headers,
                timeout=timeout_s,
            )
            outcome, status, elapsed, error, body = (
                result.outcome, result.status_code, result.elapsed_ms, result.error, result.body)

        emit(deps, "api_call", node=node_id, capability=capability["id"],
             operation_id=operation["operation_id"], method=operation["method"].upper(),
             path=operation["path"], status_code=status, outcome=outcome, elapsed_ms=elapsed,
             error=error)
        updates: dict[str, Any] = {"api_outcomes": {node_id: outcome}}
        if result_field:
            updates[result_field] = body if outcome == "success" else None
        if error:
            updates["errors"] = [{"node": node_id, "error": redact_text(str(error))}]
        return updates

    return traced(node_id, "api", deps, run)


# ---------------------------------------------------------------------------
# agent：受控 LLM 节点（只能写声明过的字段，无法改变路由）
# ---------------------------------------------------------------------------
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_TRUE = {"true", "yes", "y", "1", "是", "对", "已", "已结算", "有"}
_FALSE = {"false", "no", "n", "0", "否", "不是", "未", "未结算", "没有", "无"}


def extract_json_object(text: str) -> dict | None:
    """从模型输出中提取第一个 JSON 对象（兼容 <think> 思考块与 ```json 代码块）。"""
    text = _THINK.sub("", text or "").strip()
    candidates = [m.group(1) for m in _FENCE.finditer(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def coerce_value(value: Any, spec: Mapping[str, Any] | None) -> Any:
    """按字段声明（type / enum）校正大模型输出；不合法抛 ValueError。"""
    if spec is None:
        return value
    ftype = spec.get("type", "any")
    if ftype == "str":
        value = str(value).strip()
    elif ftype == "int":
        value = int(float(str(value).replace(",", "").replace("元", "").strip()))
    elif ftype == "float":
        value = float(str(value).replace(",", "").replace("元", "").strip())
    elif ftype == "bool":
        if not isinstance(value, bool):
            text = str(value).strip().lower()
            if text in _TRUE:
                value = True
            elif text in _FALSE:
                value = False
            else:
                raise ValueError(f"无法解析为布尔值: {value!r}")
    elif ftype == "date":
        value = date.fromisoformat(str(value).strip()[:10]).isoformat()
    elif ftype == "dict" and not isinstance(value, dict):
        raise ValueError("应为对象")
    elif ftype == "list" and not isinstance(value, list):
        raise ValueError("应为列表")
    enum = spec.get("enum")
    if enum and value not in enum:
        raise ValueError(f"取值 {value!r} 不在允许范围 {list(enum)} 内")
    return value


def _message_text(response: Any) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, list):  # 部分模型返回分段内容
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


def make_agent_node(
    node_id: str,
    *,
    system_prompt: str,
    instruction: str,
    reads: Sequence[str],
    writes: Sequence[str],
    field_specs: Mapping[str, Mapping[str, Any]],
    deps: Any,
    max_attempts: int = 2,
) -> NodeFn:
    allowed = list(writes)
    contract_lines = []
    for name in allowed:
        spec = field_specs.get(name, {})
        desc = f"- {name}（{spec.get('type', 'any')}）"
        if spec.get("enum"):
            desc += f"，只能取: {', '.join(map(str, spec['enum']))}"
        if spec.get("description"):
            desc += f"：{spec['description']}"
        contract_lines.append(desc)
    contract = (
        "\n\n【输出要求】只输出一个 JSON 对象，不要输出其他内容。允许的键如下（不确定的键请直接省略）：\n"
        + "\n".join(contract_lines)
    )
    full_system = f"{system_prompt.strip()}\n\n【当前步骤】\n{instruction.strip()}{contract}"

    def run(state: dict) -> dict:
        llm = getattr(deps, "llm", None)
        if llm is None:
            raise RuntimeError(f"节点 {node_id} 需要大模型，但 deps.llm 未配置")
        context = {k: state.get(k) for k in reads}
        human = json.dumps({"用户输入": state.get("user_input", ""), "上下文": context},
                           ensure_ascii=False, default=str)
        messages: list[tuple[str, str]] = [("system", full_system), ("human", human)]
        data: dict | None = None
        raw = ""
        for attempt in range(1, max_attempts + 1):
            started = time.perf_counter()
            raw = _message_text(llm.invoke(messages))
            data = extract_json_object(raw)
            emit(deps, "llm_call", node=node_id, attempt=attempt, parsed=data is not None,
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 2))
            if data is not None:
                break
            messages = [*messages, ("ai", raw), ("human", "上一条不是合法 JSON，请只输出 JSON 对象。")]

        updates: dict[str, Any] = {}
        errors: list[dict] = []
        if data is None:
            if "reply" in allowed and raw.strip():  # 答复类节点：退化为纯文本答复
                updates["reply"] = _THINK.sub("", raw).strip()
            else:
                errors.append({"node": node_id, "error": "大模型输出无法解析为 JSON"})
        else:
            blocked = sorted(k for k in data if k not in allowed)
            if blocked:  # 越权写入（含企图改路由/系统字段）一律丢弃
                emit(deps, "agent_write_blocked", node=node_id, fields=blocked)
            for key in allowed:
                if key not in data or data[key] in (None, ""):
                    continue
                try:
                    updates[key] = coerce_value(data[key], field_specs.get(key))
                except (ValueError, TypeError) as exc:
                    errors.append({"node": node_id, "field": key, "error": str(exc)})
                    emit(deps, "agent_value_rejected", node=node_id, field=key, error=str(exc))
        if errors:
            updates["errors"] = errors
        return updates

    return traced(node_id, "agent", deps, run)


# ---------------------------------------------------------------------------
# human：interrupt() 暂停，checkpointer 存档，Command(resume=...) 恢复
# ---------------------------------------------------------------------------
def payload_hash(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_decision(decision: Any, expected_hash: str) -> tuple[bool, str]:
    if isinstance(decision, Mapping):
        approved = bool(decision.get("approved", False))
        given = decision.get("payload_hash")
        if approved and given and given != expected_hash:
            return False, "payload_changed"
        return approved, str(decision.get("comment", "") or "")
    if isinstance(decision, str):
        return decision.strip().lower() in {"approve", "approved", "yes", "y", "ok", "同意", "确认", "通过"}, ""
    return bool(decision), ""


def make_human_node(
    node_id: str,
    *,
    title: str,
    show_fields: Sequence[str],
    decision_field: str,
    deps: Any,
) -> NodeFn:
    def run(state: dict) -> dict:
        payload = {k: state.get(k) for k in show_fields}
        digest = payload_hash(payload)
        request = {"node_id": node_id, "title": title, "payload": payload, "payload_hash": digest}
        hook = getattr(deps, "confirm_hook", None)
        decision = hook(request) if hook is not None else interrupt(request)
        approved, note = _normalize_decision(decision, digest)
        emit(deps, "human_decision", node=node_id, approved=approved, note=note)
        updates: dict[str, Any] = {decision_field: approved}
        if note == "payload_changed":
            updates["errors"] = [{"node": node_id, "error": "确认内容与待确认载荷不一致，视为未通过"}]
        return updates

    return traced(node_id, "human", deps, run)


# ---------------------------------------------------------------------------
# 路由：决策边（业务条件）与结果边（接口结果）
# ---------------------------------------------------------------------------
def make_decision_router(
    node_id: str,
    branches: Sequence[tuple[str, str, str]],
    default: str | None,
    deps: Any,
) -> Callable[[dict], str]:
    """branches: [(edge_id, condition, target)]，按顺序求值，首个为真者胜出；都不满足走 default。"""
    for _, condition, _ in branches:
        compile_expr(condition)

    def route(state: dict) -> str:
        scope = dict(state)
        for edge_id, condition, target in branches:
            try:
                matched = bool(evaluate(condition, scope))
            except ExprError as exc:
                emit(deps, "route_error", from_node=node_id, edge=edge_id, condition=condition, error=str(exc))
                continue
            if matched:
                emit(deps, "route", from_node=node_id, to=target, edge=edge_id,
                     edge_kind="decision", condition=condition)
                return target
        target = default or END
        emit(deps, "route", from_node=node_id, to=target, edge_kind="decision", condition="<default>")
        return target

    route.__name__ = f"route_{node_id}"
    return route


def make_outcome_router(
    node_id: str,
    outcomes: Mapping[str, str],
    fallback: str | None,
    deps: Any,
) -> Callable[[dict], str]:
    """outcomes: {success / not_found / auth_error / client_error / error: target}。
    未声明的非成功结果先退到 error 边，再退到 fallback，最后结束。"""

    def route(state: dict) -> str:
        outcome = (state.get("api_outcomes") or {}).get(node_id, "error")
        target = outcomes.get(outcome)
        if target is None and outcome != "success":
            target = outcomes.get("error")
        target = target or fallback or END
        emit(deps, "route", from_node=node_id, to=target, edge_kind="outcome", outcome=outcome)
        return target

    route.__name__ = f"route_{node_id}"
    return route

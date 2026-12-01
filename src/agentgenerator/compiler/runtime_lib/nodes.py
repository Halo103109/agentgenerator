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
from .http import call_operation, default_allowed_hosts, url_origin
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
    "outbound_policy",
    "RouteEvaluationError",
    "RuleEvaluationError",
    "RULE_STATUSES",
    "evaluate_assignment",
    "business_clock",
]

# Rule 节点四态语义：ok（非空有效值）/ null_allowed（结果为空且声明 nullable）/
# missing_input（上游输入缺失导致无法求值，或未声明 nullable 却得到空值）/ eval_error（除零、类型、缺键、非法日期……）
RULE_STATUSES = ("ok", "null_allowed", "missing_input", "eval_error")
ON_ERROR_POLICIES = ("halt", "set_null")


class RouteEvaluationError(RuntimeError):
    """决策边条件求值失败（缺字段、类型错误、除零……）。Fail-Closed：中断运行，绝不滑进兜底边。"""

    def __init__(self, node_id: str, edge_id: str, condition: str, reason: str):
        self.node_id, self.edge_id, self.condition, self.reason = node_id, edge_id, condition, reason
        self.details = {"error": "route_evaluation_failed", "node_id": node_id, "edge_id": edge_id,
                        "condition": condition, "reason": reason}
        super().__init__(f"节点 {node_id} 的决策边 {edge_id} 条件 `{condition}` 求值失败: {reason}")


class RuleEvaluationError(RuntimeError):
    """规则赋值求值失败且策略为 ``halt``（默认）。Fail-Closed：中断运行，下游决策边绝不会拿空值滑进兜底边。

    ``details`` 只含节点 / 字段 / 表达式 / 状态 / 不含业务取值的错误摘要。
    """

    def __init__(self, node_id: str, field: str, expr: str, status: str, reason: str):
        self.node_id, self.field, self.expr, self.status, self.reason = node_id, field, expr, status, reason
        self.details = {"error": "rule_evaluation_failed", "node_id": node_id, "field": field, "expr": expr,
                        "status": status, "reason": reason}
        super().__init__(f"节点 {node_id} 的规则赋值 {field} = `{expr}` 求值失败（{status}）: {reason}")


def business_clock(deps: Any) -> dict[str, Any]:
    """从 deps 读取只读业务时钟（``business_now`` / ``business_tz``）；未注入时为空（回退系统当前日期）。"""
    return {"business_now": getattr(deps, "business_now", None), "business_tz": getattr(deps, "business_tz", None)}


def evaluate_assignment(expr: str, scope: Mapping[str, Any], *, nullable: bool = False,
                        clock: Mapping[str, Any] | None = None) -> tuple[str, Any, str | None]:
    """按四态语义求值一条规则赋值，返回 ``(status, value, 脱敏错误摘要)``。"""
    try:
        value = evaluate(expr, scope, **(clock or {}))
    except ExprError as exc:
        return getattr(exc, "status", "eval_error"), None, getattr(exc, "safe_message", "求值失败")
    if value is None:
        return ("null_allowed", None, None) if nullable else ("missing_input", None, "结果为空且未声明 nullable")
    return "ok", value, None


def _normalize_assignment(item: Any) -> tuple[str, str, bool, str]:
    """(字段, 表达式[, {nullable, on_error}]) 或 {field, expr, nullable, on_error} → 规范四元组。"""
    if isinstance(item, Mapping):
        field, expr, opts = item["field"], item["expr"], item
    else:
        field, expr, *rest = item
        opts = rest[0] if rest else {}
    on_error = opts.get("on_error") or "halt"
    if on_error not in ON_ERROR_POLICIES:
        raise ValueError(f"规则赋值 {field} 的 on_error 只能是 {ON_ERROR_POLICIES}: {on_error!r}")
    return field, expr, bool(opts.get("nullable", False)), on_error


def outbound_policy(deps: Any, capability: Mapping[str, Any]) -> tuple[frozenset[str], bool, frozenset[str]]:
    """(出站主机白名单, 是否允许写方法, 本能力凭证可发往的 origin 集合)。

    deps 未提供相应方法时退回默认值：主机 = 本地回环 + 能力地址 + endpoints；
    凭证 origin = 该能力自身的地址（Spec 默认地址 + endpoints 覆盖）。
    """
    endpoints = getattr(deps, "endpoints", None) or {}
    hosts_fn = getattr(deps, "outbound_hosts", None)
    hosts = hosts_fn() if callable(hosts_fn) else None
    if hosts is None:
        hosts = default_allowed_hosts([capability.get("base_url") or "", *endpoints.values()])
    origins_fn = getattr(deps, "credential_origins", None)
    if callable(origins_fn):
        origins = origins_fn(capability.get("id"), capability.get("secret_ref"))
    else:
        urls = [capability.get("base_url") or "", endpoints.get(capability.get("id"), "")]
        origins = {o for o in (url_origin(u) for u in urls) if o}
    return frozenset(hosts), bool(getattr(deps, "allow_write_methods", False)), frozenset(origins)


# ---------------------------------------------------------------------------
# rule：安全表达式赋值，不调大模型
# ---------------------------------------------------------------------------
def make_rule_node(node_id: str, assignments: Sequence[Any], deps: Any) -> NodeFn:
    """规则节点：按顺序求值赋值（后一条可引用前一条结果），每条结果归入四态之一。

    - ``ok`` / ``null_allowed``：正常写入；
    - ``missing_input`` / ``eval_error``：按该条的 ``on_error`` 处理——``halt``（默认）发出脱敏 ``rule_error`` 事件并抛出
      :class:`RuleEvaluationError` 中断运行；``set_null`` 写入 None 并在 ``errors`` 中记录（显式降级，旧行为）。
    """
    items = [_normalize_assignment(a) for a in assignments]
    for _, expr, _, _ in items:  # 构图时即校验，非法表达式直接失败
        compile_expr(expr)

    def run(state: dict) -> dict:
        scope = dict(state)
        clock = business_clock(deps)
        updates: dict[str, Any] = {}
        errors: list[dict] = []
        statuses: dict[str, str] = {}
        for field, expr, nullable, on_error in items:
            status, value, reason = evaluate_assignment(expr, scope, nullable=nullable, clock=clock)
            statuses[field] = status
            if status in ("missing_input", "eval_error"):
                # 只记录节点 / 字段 / 状态 / 不含业务取值的摘要
                emit(deps, "rule_error", node=node_id, field=field, status=status, error=reason, on_error=on_error)
                if on_error == "halt":
                    emit(deps, "rule_eval", node=node_id, assigned_fields=list(updates), failed_fields=[field],
                         statuses=statuses, status="halted")
                    raise RuleEvaluationError(node_id, field, expr, status, reason or status)
                errors.append({"node": node_id, "field": field, "status": status, "error": reason})
            scope[field] = value
            updates[field] = value
        if items:  # 只记录字段名与状态，不记录赋值明文（可能含保单 / 医疗等敏感信息）
            emit(deps, "rule_eval", node=node_id, assigned_fields=list(dict.fromkeys(f for f, *_ in items)),
                 failed_fields=[e["field"] for e in errors], statuses=statuses)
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
        clock = business_clock(deps)
        try:
            pp = {k: evaluate(e, scope, **clock) for k, e in path_params.items()}
            qp = {k: evaluate(e, scope, **clock) for k, e in query_params.items()}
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
            allowed_hosts, allow_write, credential_origins = outbound_policy(deps, capability)
            result = call_operation(
                deps.get_http_client(),
                method=operation["method"],
                base_url=base_url,
                path=operation["path"],
                path_params=pp,
                query_params=qp,
                headers=headers,
                timeout=timeout_s,
                allowed_hosts=allowed_hosts,
                allow_write=allow_write,
                credential_origins=credential_origins,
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
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_DECODER = json.JSONDecoder()
_TRUE = {"true", "yes", "y", "1", "是", "对", "已", "已结算", "有"}
_FALSE = {"false", "no", "n", "0", "否", "不是", "未", "未结算", "没有", "无"}


def _first_object(text: str) -> dict | None:
    """从左到右用 ``raw_decode`` 逐个尝试 ``{`` 起点，返回第一个完整解析出的 JSON 对象。

    不做“首个 { 到最后一个 }”的贪婪截取：模型在 JSON 前后夹带说明文字、示例或第二个对象时也不会误拼接。
    """
    index = text.find("{")
    while index != -1:
        try:
            value, end = _DECODER.raw_decode(text, index)
        except ValueError:
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict):
            return value
        index = text.find("{", end)
    return None


def extract_json_object(text: str) -> dict | None:
    """从模型输出中提取第一个 JSON 对象（兼容 <think> 思考块与 ```json 代码块；代码块优先）。"""
    text = _THINK.sub("", text or "").strip()
    for match in _FENCE.finditer(text):
        value = _first_object(match.group(1))
        if value is not None:
            return value
    return _first_object(text)


def coerce_value(value: Any, spec: Mapping[str, Any] | None) -> Any:
    """按字段声明（type / enum）校正大模型输出；不合法抛 ValueError。"""
    if spec is None:
        return value
    ftype = spec.get("type", "any")
    if ftype == "str":
        value = str(value).strip()
    elif ftype == "int":
        num = float(str(value).replace(",", "").replace("元", "").strip())
        if num != num or num in (float("inf"), float("-inf")):
            raise ValueError(f"非有限数值: {value!r}")
        value = int(num)
    elif ftype == "float":
        num = float(str(value).replace(",", "").replace("元", "").strip())
        if num != num or num in (float("inf"), float("-inf")):
            raise ValueError(f"非有限数值: {value!r}")
        value = num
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
        accepted: dict[str, Any] = {}       # 历次尝试中已通过字段校验的值（后一次的合法值覆盖前一次）
        rejected: dict[str, str] = {}       # 最近一次尝试中仍不合法的字段 -> 原因
        parsed_any = False
        raw = ""
        for attempt in range(1, max_attempts + 1):
            started = time.perf_counter()
            raw = _message_text(llm.invoke(messages))
            data = extract_json_object(raw)
            emit(deps, "llm_call", node=node_id, attempt=attempt, parsed=data is not None,
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 2))
            if data is None:
                messages = [*messages, ("ai", raw), ("human", "上一条不是合法 JSON，请只输出 JSON 对象。")]
                continue
            parsed_any = True
            blocked = sorted(k for k in data if k not in allowed)
            if blocked:  # 越权写入（含企图改路由/系统字段）一律丢弃，不参与重试
                emit(deps, "agent_write_blocked", node=node_id, fields=blocked)
            rejected = {}
            for key in allowed:
                if key not in data or data[key] in (None, ""):
                    continue
                try:
                    accepted[key] = coerce_value(data[key], field_specs.get(key))
                except (ValueError, TypeError, OverflowError) as exc:
                    if key not in accepted:
                        rejected[key] = str(exc)
                    emit(deps, "agent_value_rejected", node=node_id, field=key, error=str(exc), attempt=attempt)
            if not rejected or attempt == max_attempts:
                break
            # 字段校验被拒：在 max_attempts 内把具体错误反馈给模型重试（只要求修正不合法的字段）
            feedback = "；".join(f"{k}: {why}" for k, why in rejected.items())
            emit(deps, "agent_retry", node=node_id, attempt=attempt, fields=sorted(rejected))
            messages = [*messages, ("ai", raw),
                        ("human", f"以下字段取值不合法：{feedback}。请修正这些字段（不确定就省略该键），只输出 JSON 对象。")]

        updates: dict[str, Any] = dict(accepted)
        errors: list[dict] = [{"node": node_id, "field": k, "error": why} for k, why in rejected.items()]
        if not parsed_any:
            if "reply" in allowed and raw.strip():  # 答复类节点：退化为纯文本答复
                updates["reply"] = _THINK.sub("", raw).strip()
            else:
                errors.append({"node": node_id, "error": "大模型输出无法解析为 JSON"})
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
    """严格解析人工确认结果，返回 (是否通过, 说明)。

    只有 ``{"approved": True, "payload_hash": <与待确认载荷一致>}`` 才算通过：
    - ``approved`` 必须是布尔 True（``"false"`` / ``"yes"`` / 1 等一律不算）；
    - ``payload_hash`` 必须提供且与本次待确认载荷一致（确认绑定具体内容，内容变了须重新确认）；
    - 非字典形式（裸 True / "同意"）无法携带载荷哈希，一律不通过。
    说明为 ``""`` / 审批意见表示正常；``payload_hash_missing`` / ``payload_changed`` / ``invalid_decision`` 表示被拒。
    """
    if not isinstance(decision, Mapping):
        return False, "invalid_decision"
    approved = decision.get("approved", False)
    comment = str(decision.get("comment", "") or "")
    if approved is not True:
        return False, ("invalid_decision" if not isinstance(approved, bool) else comment)
    given = decision.get("payload_hash")
    if not isinstance(given, str) or not given:
        return False, "payload_hash_missing"
    if given != expected_hash:
        return False, "payload_changed"
    return True, comment


_DECISION_ERRORS = {
    "invalid_decision": "确认结果格式不合法：必须是 {\"approved\": true/false, \"payload_hash\": ...}，视为未通过",
    "payload_hash_missing": "确认结果缺少 payload_hash（确认必须绑定待确认载荷），视为未通过",
    "payload_changed": "确认内容与待确认载荷不一致，视为未通过",
}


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
        rejected_reason = note if note in _DECISION_ERRORS else None
        emit(deps, "human_decision", node=node_id, approved=approved, rejected_reason=rejected_reason)
        updates: dict[str, Any] = {decision_field: approved}
        if rejected_reason:
            updates["errors"] = [{"node": node_id, "error": _DECISION_ERRORS[rejected_reason]}]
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
    """branches: [(edge_id, condition, target)]，按顺序求值，首个为真者胜出。

    Fail-Closed：任一条件求值出错（缺字段与数字比较、类型错误、除零……）立即发出 ``route_error`` 事件并抛出
    :class:`RouteEvaluationError` 中断运行；只有全部条件都正常求值且都为假时才走 default。
    """
    for _, condition, _ in branches:
        compile_expr(condition)

    def route(state: dict) -> str:
        scope = dict(state)
        clock = business_clock(deps)
        for edge_id, condition, target in branches:
            try:
                matched = bool(evaluate(condition, scope, **clock))
            except ExprError as exc:
                emit(deps, "route_error", from_node=node_id, edge=edge_id, condition=condition, error=str(exc))
                raise RouteEvaluationError(node_id, edge_id, condition, str(exc)) from None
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

"""工作台接口试调与模拟验证。"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from agentgenerator.compiler.runtime_lib.expr import ExprError, evaluate
from agentgenerator.compiler.runtime_lib.http import call_operation, classify_status
from agentgenerator.compiler.runtime_lib.redact import redact, redact_text
from agentgenerator.models.ir import ExecutionType
from agentgenerator.models.workbench import VerificationRecord
from agentgenerator.netpolicy import OutboundPolicyError, check_url_allowed
from agentgenerator.patching import api_hashes
from agentgenerator.persistence import new_id

from .errors import ServiceError

if TYPE_CHECKING:
    from .service import WorkbenchService

__all__ = ["MAX_BODY_PREVIEW", "resolve_test_params", "build_response_summary", "run_test_call"]

MAX_BODY_PREVIEW = 4000
_OUTCOME_NOTES = {
    "success": "试调通过：接口按预期返回",
    "not_found": "接口返回“查无此单”（404）：绑定可用，但测试数据未命中，请换一个存在的测试参数",
    "auth_error": "鉴权失败（401/403）：请在“安全凭证”中录入正确的凭证",
    "client_error": "请求被接口拒绝（4xx）：检查参数映射与测试参数",
    "error": "接口报错或不可达：检查服务地址、网络与接口状态",
}


def resolve_test_params(
    op: Any,
    api: Any,
    params: Mapping[str, Any] | None,
    inputs: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    allowed = set(op.path_params) | set(op.query_params)
    if params is not None:
        unknown = sorted(set(params) - allowed)
        if unknown:
            raise ServiceError(422, f"接口 {op.operation_id} 没有这些参数：{unknown}（可用：{sorted(allowed)}）")
        values = {k: v for k, v in params.items() if v not in (None, "")}
    elif inputs is not None:
        values = {}
        for name, expr in {**api.path_params, **api.query_params}.items():
            try:
                values[name] = evaluate(expr, dict(inputs))
            except ExprError as exc:
                raise ServiceError(422, f"参数 {name} 的映射 `{expr}` 求值失败：{exc}") from None
    elif not allowed:
        values = {}
    else:
        raise ServiceError(422, "请提供测试参数 params（按接口参数名）或 inputs（按 State 字段名）")
    pp = {k: values[k] for k in op.path_params if values.get(k) not in (None, "")}
    missing = [k for k in op.path_params if k not in pp]
    if missing:
        raise ServiceError(422, f"缺少必填路径参数：{missing}")
    qp = {k: values[k] for k in op.query_params if values.get(k) not in (None, "")}
    return pp, qp


def build_response_summary(
    status_code: int | None,
    outcome: str,
    body: Any,
    elapsed: float,
    error: Any,
    result_field: str | None,
    *,
    secrets: Iterable[str] = (),
) -> dict[str, Any]:
    safe = redact(body, secrets=secrets)
    text = json.dumps(safe, ensure_ascii=False, default=str)
    summary: dict[str, Any] = {"status_code": status_code, "outcome": outcome, "elapsed_ms": elapsed,
                               "result_field": result_field}
    if len(text) <= MAX_BODY_PREVIEW:
        summary["body"] = safe
    else:
        summary["body_preview"] = text[:MAX_BODY_PREVIEW] + "…（已截断）"
    if error:
        summary["error"] = redact_text(str(error), secrets=secrets)[:500]
    return summary


def run_test_call(
    svc: WorkbenchService,
    session_id: str,
    node_id: str,
    *,
    params: Mapping[str, Any] | None = None,
    inputs: Mapping[str, Any] | None = None,
    mock_response: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    with svc._lock(session_id):
        session = svc._session(session_id)
        try:
            node = session.spec.graph.node(node_id)
        except KeyError:
            raise ServiceError(404, f"节点不存在：{node_id}") from None
        if node.execution_type is not ExecutionType.api or node.api is None:
            raise ServiceError(422, f"「{node.name}」不是已绑定接口的接口节点，无法试调")
        api = node.api
        cap = session.spec.capability(api.capability)
        op = cap.operation(api.operation_id) if cap else None
        if cap is None or op is None:
            raise ServiceError(422, f"接口未绑定：{api.capability}.{api.operation_id} 不存在（先导入 OpenAPI / AI 预填）")
        if op.method.upper() not in ("GET", "HEAD") and not svc.allow_write:
            raise ServiceError(422, f"当前阶段只允许试调只读接口（GET / HEAD），{op.operation_id} 为 {op.method}")
        if not op.path.startswith("/") or "://" in op.path or not op.path.isprintable():
            raise ServiceError(422, f"接口路径不合法（必须以 / 开头且不含协议）：{op.path!r}")
        pp, qp = resolve_test_params(op, api, params, inputs)
        base_url = (svc.runtime.endpoints or {}).get(cap.id) or cap.base_url
        is_mock = mock_response is not None
        if not is_mock:
            try:
                check_url_allowed(base_url, svc.trusted_hosts)
            except OutboundPolicyError as exc:
                raise ServiceError(422, f"接口地址不允许访问：{exc}") from None
        headers: dict[str, str] = {}
        origins: frozenset[str] | None = None
        secrets_snap, origins_snap = svc.runtime.secrets_snapshot()
        secret_literals = tuple(secrets_snap.values())
        if cap.auth == "bearer" and cap.secret_ref:
            token = secrets_snap.get(cap.secret_ref)
            if token:
                headers["Authorization"] = f"Bearer {token}"
                origins = frozenset(origins_snap.get(cap.secret_ref, frozenset()))
        contract, mapping = api_hashes(session.spec)[node.id]
        if is_mock:
            if not isinstance(mock_response, Mapping):
                raise ServiceError(422, "mock_response 必须是对象，如 {\"status_code\": 200, \"body\": {...}}")
            raw_code = mock_response.get("status_code", 200)
            if isinstance(raw_code, bool) or not isinstance(raw_code, int) or not (100 <= raw_code <= 599):
                raise ServiceError(422, f"mock_response.status_code 必须是 100–599 的整数：{raw_code!r}")
            status_code = raw_code
            outcome, body, elapsed, error = classify_status(status_code), mock_response.get("body"), 0.0, None
            status = "mock_verified" if outcome == "success" else "failed"
        else:
            result = call_operation(svc.runtime.http_client, method=op.method, base_url=base_url, path=op.path,
                                    path_params=pp, query_params=qp, headers=headers, timeout=api.timeout_s,
                                    allowed_hosts=svc.trusted_hosts, allow_write=svc.allow_write,
                                    credential_origins=origins)
            status_code, outcome, body, elapsed, error = (result.status_code, result.outcome, result.body,
                                                          result.elapsed_ms, result.error)
            status = "verified" if outcome == "success" else "failed"
        note = _OUTCOME_NOTES.get(outcome, "")
        if error and status_code is None:
            note = f"请求未发出或失败：{redact_text(str(error), secrets=secret_literals)[:300]}"
        if is_mock:
            note = ("模拟验证通过（未真实调用，发布前仍需真实试调）" if status == "mock_verified" else note)
        record = VerificationRecord(
            verification_id=new_id("v"), session_id=session_id, node_id=node.id, capability_id=cap.id,
            operation_id=op.operation_id, contract_hash=contract or "", mapping_hash=mapping, status=status,  # type: ignore[arg-type]
            outcome=outcome, status_code=status_code, elapsed_ms=elapsed,
            request_summary=redact({"method": op.method.upper(), "base_url": base_url, "path": op.path,
                                    "path_params": pp, "query_params": qp, "auth": bool(headers),
                                    "headers": {"Authorization": "Bearer ***"} if headers else {},
                                    "mode": "mock" if is_mock else "live"}, secrets=secret_literals),
            response_summary=build_response_summary(status_code, outcome, body, elapsed, error, api.result_field,
                                                    secrets=secret_literals),
            note=note)
        svc.verifications.add(record)
        svc._refresh_tickets(session)
        return {"verification": record.model_dump(), "session": svc.view(session)}

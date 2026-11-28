"""确定性 HTTP 调用 + 结果分类（success / not_found / auth_error / client_error / error）。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import quote

import httpx

__all__ = ["OUTCOMES", "ApiResult", "classify_status", "build_url", "call_operation"]

OUTCOMES = ("success", "not_found", "auth_error", "client_error", "error")


@dataclass
class ApiResult:
    outcome: str
    status_code: int | None = None
    body: Any = None
    elapsed_ms: float = 0.0
    error: str | None = None


def classify_status(status_code: int) -> str:
    if 200 <= status_code < 300:
        return "success"
    if status_code == 404:
        return "not_found"
    if status_code in (401, 403):
        return "auth_error"
    if 400 <= status_code < 500:
        return "client_error"
    return "error"


def build_url(base_url: str, path: str, path_params: Mapping[str, Any]) -> str:
    rendered = path
    for name, value in path_params.items():
        rendered = rendered.replace("{" + name + "}", quote(str(value), safe=""))
    if "{" in rendered:
        raise ValueError(f"缺少路径参数: {path}")
    return base_url.rstrip("/") + rendered


def call_operation(
    client: httpx.Client,
    *,
    method: str,
    base_url: str,
    path: str,
    path_params: Mapping[str, Any] | None = None,
    query_params: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
) -> ApiResult:
    started = time.perf_counter()

    def _elapsed() -> float:
        return round((time.perf_counter() - started) * 1000, 2)

    try:
        url = build_url(base_url, path, path_params or {})
    except ValueError as exc:
        return ApiResult(outcome="error", error=str(exc), elapsed_ms=_elapsed())
    query = {k: v for k, v in (query_params or {}).items() if v is not None}
    try:
        response = client.request(method.upper(), url, params=query, headers=dict(headers or {}), timeout=timeout)
    except httpx.TimeoutException as exc:
        return ApiResult(outcome="error", error=f"timeout: {exc}", elapsed_ms=_elapsed())
    except httpx.HTTPError as exc:
        return ApiResult(outcome="error", error=f"{type(exc).__name__}: {exc}", elapsed_ms=_elapsed())
    try:
        body: Any = response.json()
    except ValueError:
        body = response.text[:2000]
    return ApiResult(
        outcome=classify_status(response.status_code),
        status_code=response.status_code,
        body=body,
        elapsed_ms=_elapsed(),
    )

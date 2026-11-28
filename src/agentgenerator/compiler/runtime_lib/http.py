"""确定性 HTTP 调用 + 结果分类（success / not_found / auth_error / client_error / error）。

出站安全边界（M1/M2 默认）：
- 只允许只读方法（GET / HEAD），写方法需显式 ``allow_write=True``（M3 写操作开关）；
- 传入 ``allowed_hosts`` 时，最终 URL 的主机必须在白名单内，否则不发请求；
- 携带 ``Authorization`` 且传入 ``credential_origins`` 时，最终 URL 的标准化 origin（scheme://host:port）
  必须命中该凭证绑定的 origin，否则不发请求（同主机不同端口 / 不同协议也不行）；
- 不跟随重定向。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Collection, Iterable, Mapping
from urllib.parse import quote, urlsplit

import httpx

__all__ = [
    "OUTCOMES",
    "READ_ONLY_METHODS",
    "LOCAL_HOSTS",
    "ApiResult",
    "classify_status",
    "build_url",
    "url_host",
    "url_origin",
    "default_allowed_hosts",
    "call_operation",
]

OUTCOMES = ("success", "not_found", "auth_error", "client_error", "error")
READ_ONLY_METHODS = ("GET", "HEAD")
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})


def url_host(url: str) -> str | None:
    """http(s) 绝对 URL 的主机名（小写，不含端口 / userinfo）；否则 None。"""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return parts.hostname.lower()


_DEFAULT_PORTS = {"http": 80, "https": 443}


def url_origin(url: str) -> str | None:
    """标准化 origin：``scheme://host:port``（补全默认端口）；非 http(s) 绝对 URL 返回 None。"""
    try:
        parts = urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}:{port or _DEFAULT_PORTS[scheme]}"


def default_allowed_hosts(urls: Iterable[str]) -> frozenset[str]:
    """默认出站白名单：本地回环 + 给定地址（Spec 默认地址 / 部署方注入的 endpoints）中的主机。"""
    return LOCAL_HOSTS | {h for h in (url_host(u) for u in urls) if h}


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
    allowed_hosts: Collection[str] | None = None,
    allow_write: bool = False,
    credential_origins: Collection[str] | None = None,
) -> ApiResult:
    started = time.perf_counter()

    def _elapsed() -> float:
        return round((time.perf_counter() - started) * 1000, 2)

    verb = method.upper()
    if verb not in READ_ONLY_METHODS and not allow_write:
        return ApiResult(outcome="error", elapsed_ms=_elapsed(),
                         error=f"当前只允许只读方法 {list(READ_ONLY_METHODS)}，拒绝 {verb}（写操作需开启 allow_write_methods）")
    try:
        url = build_url(base_url, path, path_params or {})
    except ValueError as exc:
        return ApiResult(outcome="error", error=str(exc), elapsed_ms=_elapsed())
    if allowed_hosts is not None:
        host = url_host(url)
        allowed = {h.lower() for h in allowed_hosts}
        if host is None or host not in allowed:
            return ApiResult(outcome="error", elapsed_ms=_elapsed(),
                             error=f"目标主机 {host!r} 不在出站白名单内，已拒绝发送请求")
    if credential_origins is not None and any(k.lower() == "authorization" for k in (headers or {})):
        origin = url_origin(url)
        bound = {o for o in (url_origin(u) for u in credential_origins) if o}
        if origin is None or origin not in bound:
            return ApiResult(outcome="error", elapsed_ms=_elapsed(),
                             error=f"凭证只允许发往其绑定的 origin {sorted(bound)}，拒绝携带凭证发往 {origin!r}")
    query = {k: v for k, v in (query_params or {}).items() if v is not None}
    try:
        response = client.request(verb, url, params=query, headers=dict(headers or {}), timeout=timeout,
                                  follow_redirects=False)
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

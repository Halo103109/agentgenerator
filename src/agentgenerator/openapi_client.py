"""轻量 OpenAPI 解析器 + 试调客户端。

- ``load_openapi``：从 URL（如 FastAPI 导出的 ``/openapi.json``）、本地文件或 dict 读取并解析；
- ``aload_openapi_from_asgi``：通过 ``httpx.ASGITransport`` 直接从 ASGI 应用读取（无需起端口）；
- ``OpenAPIClient``：按 operationId 发起真实 HTTP 试调。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Mapping
from urllib.parse import quote

import httpx
import yaml

from agentgenerator.models.spec import Capability, CapabilityOperation
from agentgenerator.netpolicy import OutboundPolicyError, check_url_allowed, host_of

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


@dataclass
class Parameter:
    name: str
    location: str  # path / query / header / cookie
    required: bool = False
    schema_type: str | None = None
    description: str = ""


@dataclass
class Operation:
    operation_id: str
    method: str
    path: str
    summary: str = ""
    parameters: list[Parameter] = field(default_factory=list)
    responses: dict[str, dict[str, Any]] = field(default_factory=dict)  # status -> {description, fields}
    has_body: bool = False

    @property
    def path_params(self) -> list[str]:
        return [p.name for p in self.parameters if p.location == "path"]

    @property
    def query_params(self) -> list[str]:
        return [p.name for p in self.parameters if p.location == "query"]


@dataclass
class OpenAPIDoc:
    title: str
    version: str
    servers: list[str]
    operations: dict[str, Operation]
    security_schemes: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    def operation(self, operation_id: str) -> Operation:
        try:
            return self.operations[operation_id]
        except KeyError:
            raise KeyError(f"OpenAPI 文档中没有 operationId={operation_id}") from None

    def to_capability(self, cap_id: str, *, base_url: str = "", title: str = "", auth: str | None = None,
                      secret_ref: str | None = None, openapi_url: str | None = None,
                      operation_ids: list[str] | None = None) -> Capability:
        ops = [self.operations[o] for o in operation_ids] if operation_ids else list(self.operations.values())
        return Capability(
            id=cap_id,
            title=title or self.title,
            base_url=base_url or (self.servers[0] if self.servers else ""),
            openapi_url=openapi_url,
            auth=auth or ("bearer" if self.security_schemes else "none"),  # type: ignore[arg-type]
            secret_ref=secret_ref,
            operations=[CapabilityOperation(operation_id=o.operation_id, method=o.method.upper(), path=o.path,
                                            summary=o.summary, path_params=o.path_params,
                                            query_params=o.query_params) for o in ops],
        )


def _resolve(doc: dict[str, Any], node: Any, depth: int = 0) -> Any:
    if depth > 10 or not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        target: Any = doc
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        return _resolve(doc, target, depth + 1)
    return node


def _schema_fields(doc: dict[str, Any], schema: Any) -> dict[str, str]:
    schema = _resolve(doc, schema)
    if not isinstance(schema, dict):
        return {}
    props = schema.get("properties") or {}
    out: dict[str, str] = {}
    for name, prop in props.items():
        prop = _resolve(doc, prop)
        ptype = prop.get("type")
        if ptype is None and "anyOf" in prop:
            ptype = "|".join(str(_resolve(doc, p).get("type", "object")) for p in prop["anyOf"])
        out[name] = str(ptype or "object")
    return out


def parse_openapi(doc: Mapping[str, Any]) -> OpenAPIDoc:
    doc = dict(doc)
    if "paths" not in doc:
        raise ValueError("不是合法的 OpenAPI 文档：缺少 paths")
    operations: dict[str, Operation] = {}
    for path, item in (doc.get("paths") or {}).items():
        item = _resolve(doc, item)
        shared = item.get("parameters", [])
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            op_id = op.get("operationId") or f"{method}_{path.strip('/').replace('/', '_').replace('{', '').replace('}', '')}"
            params = []
            for raw in [*shared, *op.get("parameters", [])]:
                p = _resolve(doc, raw)
                schema = _resolve(doc, p.get("schema", {}))
                params.append(Parameter(name=p["name"], location=p.get("in", "query"),
                                        required=bool(p.get("required", p.get("in") == "path")),
                                        schema_type=schema.get("type"), description=p.get("description", "")))
            responses = {}
            for status, resp in (op.get("responses") or {}).items():
                resp = _resolve(doc, resp)
                content = (resp.get("content") or {}).get("application/json", {})
                responses[str(status)] = {"description": resp.get("description", ""),
                                          "fields": _schema_fields(doc, content.get("schema"))}
            operations[op_id] = Operation(operation_id=op_id, method=method.upper(), path=path,
                                          summary=op.get("summary", ""), parameters=params,
                                          responses=responses, has_body="requestBody" in op)
    info = doc.get("info") or {}
    return OpenAPIDoc(
        title=info.get("title", ""),
        version=str(info.get("version", "")),
        servers=[s.get("url", "") for s in doc.get("servers", []) if isinstance(s, dict)],
        operations=operations,
        security_schemes=(doc.get("components") or {}).get("securitySchemes", {}),
        raw=doc,
    )


def load_openapi(source: str | Path | Mapping[str, Any], *, client: httpx.Client | None = None,
                 timeout: float = 10.0, allowed_hosts: Collection[str] | None = None,
                 allow_local_files: bool = True) -> OpenAPIDoc:
    """读取 OpenAPI 文档。

    平台接口（不可信输入）调用时必须传 ``allow_local_files=False`` 与 ``allowed_hosts``：
    只允许 http(s) 且主机在白名单内，禁止读取服务器本地文件；任何情况下都不跟随重定向。
    """
    if isinstance(source, Mapping):
        return parse_openapi(source)
    text = str(source).strip()
    if host_of(text) is not None:
        if allowed_hosts is not None:
            check_url_allowed(text, allowed_hosts)
        own = client is None
        http = client or httpx.Client(timeout=timeout)
        try:
            response = http.get(text, follow_redirects=False)
            response.raise_for_status()
            return parse_openapi(response.json())
        finally:
            if own:
                http.close()
    if not allow_local_files:
        raise OutboundPolicyError(f"只允许从 http(s) 地址读取 OpenAPI 文档，拒绝本地路径 / 其他协议: {text!r}")
    raw = Path(text).read_text(encoding="utf-8")
    data = json.loads(raw) if text.endswith(".json") else yaml.safe_load(raw)
    return parse_openapi(data)


async def aload_openapi_from_asgi(app: Any, path: str = "/openapi.json") -> OpenAPIDoc:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://asgi") as client:
        response = await client.get(path)
        response.raise_for_status()
        return parse_openapi(response.json())


class OpenAPIClient:
    """按 operationId 做真实 HTTP 试调（平台侧使用；生成包里由 runtime_lib.http 负责）。"""

    def __init__(self, doc: OpenAPIDoc, base_url: str, *, http_client: httpx.Client | None = None,
                 token: str | None = None, timeout: float = 10.0):
        self.doc = doc
        self.base_url = base_url.rstrip("/")
        self._owns_http = http_client is None
        self.http = http_client or httpx.Client(timeout=timeout)
        self.token = token
        self.timeout = timeout

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    def __enter__(self) -> "OpenAPIClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def call(self, operation_id: str, **params: Any) -> httpx.Response:
        op = self.doc.operation(operation_id)
        path = op.path
        query: dict[str, Any] = {}
        for p in op.parameters:
            if p.name not in params:
                if p.required:
                    raise ValueError(f"缺少必填参数 {p.name}")
                continue
            if p.location == "path":
                path = path.replace("{" + p.name + "}", quote(str(params[p.name]), safe=""))
            elif p.location == "query":
                query[p.name] = params[p.name]
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        return self.http.request(op.method, self.base_url + path, params=query, headers=headers, timeout=self.timeout)

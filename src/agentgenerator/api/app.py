"""平台 FastAPI 接口（M1 最小可用）。

- ``POST /api/workflows/import``：上传上游原生 JSON → 返回 Workflow IR 与结构化诊断
- ``POST /api/specs/build``：IR + 装配单 → Agent Spec（含缺口诊断；上游导入的结构错误同样阻断）
- ``POST /api/bots/compile``：编译 Spec → 原子发布代码包 → 保存 Spec 版本（两阶段提交：任一步失败都回滚，
  产物与版本库始终一致，不留孤儿版本）
- ``GET  /api/bots/{bot}/versions``：Spec 版本历史；``GET /api/bots/{bot}/diff``：版本对比
- ``POST /api/bots/{bot}/runs``：运行；``POST /api/bots/{bot}/runs/{thread_id}/resume``：人工节点恢复
所有返回中的运行状态与链路追踪均已脱敏。

安全基线：
- 默认只监听 127.0.0.1（``python -m agentgenerator.api``）；配置 ``API_TOKEN`` 后，除 ``/api/health`` 外
  所有接口要求 ``Authorization: Bearer <token>``；
- ``bot_name`` / ``thread_id`` 严格校验，拒绝路径遍历；
- OpenAPI 文档只允许从白名单主机的 http(s) 地址读取，禁止读服务器本地文件；能力 base_url 也必须在白名单内；
- M1/M2 只允许只读接口（GET / HEAD）。

启动：``python -m agentgenerator.api``（或 ``uvicorn agentgenerator.api.app:app --host 127.0.0.1 --port 8800``）
"""
from __future__ import annotations

import hmac
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Collection, Mapping

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from agentgenerator.compiler.codegen import (
    ManagedFilesModifiedError,
    SpecValidationError,
    UnsafeOutputPathError,
    compile_spec,
    rollback_publish,
)
from agentgenerator.config import Settings, get_settings
from agentgenerator.importer import WorkflowImportError, import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec_with_diagnostics
from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.ir import WorkflowIR
from agentgenerator.models.spec import AgentSpec, is_identifier, validate_spec
from agentgenerator.netpolicy import OutboundPolicyError, parse_hosts
from agentgenerator.openapi_client import OpenAPIDoc, load_openapi
from agentgenerator.runtime.host import (
    AgentRunError,
    HostedRuntime,
    InvalidRunInputError,
    NoPendingInterruptError,
    SpecVersionMismatchError,
)
from agentgenerator.spec_store import InvalidBotNameError, SpecStore

THREAD_ID_PATTERN = r"^[A-Za-z0-9_.\-]{1,128}$"
_THREAD_ID = re.compile(THREAD_ID_PATTERN)
PUBLIC_PATHS = frozenset({"/api/health"})


class BuildSpecRequest(BaseModel):
    workflow_id: str
    assembly: dict[str, Any] = Field(default_factory=dict)


class CompileRequest(BaseModel):
    spec: dict[str, Any] | None = None
    workflow_id: str | None = None
    assembly: dict[str, Any] = Field(default_factory=dict)
    force: bool = False
    message: str = ""


class RunRequest(BaseModel):
    user_input: str = ""
    inputs: dict[str, Any] = Field(default_factory=dict)
    thread_id: str | None = Field(default=None, pattern=THREAD_ID_PATTERN)


class ResumeRequest(BaseModel):
    value: Any = Field(description='人工确认结果：{"approved": true/false, "payload_hash": <中断返回的 payload_hash>}')


def _diag_dump(diags: list) -> list[dict[str, Any]]:
    return [d.model_dump() for d in diags]


def create_app(
    *,
    settings: Settings | None = None,
    llm: Any = None,
    http_client: Any = None,
    secrets: Mapping[str, str] | None = None,
    endpoints: Mapping[str, str] | None = None,
    generated_dir: str | Path | None = None,
    spec_store_dir: str | Path | None = None,
    openapi_docs: Mapping[str, OpenAPIDoc] | None = None,
    api_token: str | None = None,
    allowed_hosts: Collection[str] | None = None,
    allow_write_methods: bool | None = None,
    secret_origins: Mapping[str, Collection[str]] | None = None,
) -> FastAPI:
    s = settings or get_settings()
    generated = Path(generated_dir or s.generated_dir)
    store = SpecStore(spec_store_dir or s.spec_store_dir)
    workflows: dict[str, WorkflowIR] = {}
    tainted_sources: dict[str, list[Diagnostic]] = {}  # 曾导入过且带结构错误的源哈希（即使之后被同 ID 覆盖）
    docs: dict[str, OpenAPIDoc] = dict(openapi_docs or {})
    token = api_token if api_token is not None else s.api_token.get_secret_value()
    hosts = parse_hosts(allowed_hosts) if allowed_hosts is not None else s.allowed_hosts()
    write_ok = s.allow_write_methods if allow_write_methods is None else allow_write_methods

    def llm_factory() -> Any:
        from agentgenerator.llm import get_llm
        return get_llm(s)

    runtime = HostedRuntime(generated, llm=llm, llm_factory=None if llm is not None else llm_factory,
                            http_client=http_client, secrets=secrets, endpoints=endpoints,
                            allowed_hosts=hosts, allow_write_methods=write_ok,
                            secret_origins=secret_origins if secret_origins is not None else (s.secret_origins or None))
    # 显式注入的 endpoints 属于部署方可信配置：其主机同样允许作为能力地址
    trusted_hosts = runtime.allowed_hosts

    def require_token(request: Request) -> None:
        if not token or request.url.path in PUBLIC_PATHS:
            return
        header = request.headers.get("authorization", "")
        scheme, _, given = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), token.encode()):
            raise HTTPException(status_code=401, detail="未授权：需要 Authorization: Bearer <API_TOKEN>",
                                headers={"WWW-Authenticate": "Bearer"})

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        runtime.close()

    app = FastAPI(title="agentgenerator 平台接口", version="0.1.0", lifespan=lifespan,
                  dependencies=[Depends(require_token)])
    app.state.runtime = runtime
    app.state.store = store
    app.state.workflows = workflows

    def check_bot_name(bot_name: str) -> str:
        if not is_identifier(bot_name):
            raise HTTPException(status_code=422, detail=f"bot_name 必须是合法标识符: {bot_name!r}")
        return bot_name

    def check_thread_id(thread_id: str) -> str:
        if not _THREAD_ID.match(thread_id):
            raise HTTPException(status_code=422, detail=f"thread_id 只能包含字母、数字、_ . -（≤128）: {thread_id!r}")
        return thread_id

    def resolve_docs(assembly: Mapping[str, Any]) -> dict[str, OpenAPIDoc]:
        for cap in assembly.get("capabilities") or []:
            if not isinstance(cap, Mapping):
                continue
            cap_id, url = cap.get("id"), cap.get("openapi_url")
            if cap_id in docs or not url or cap.get("operations"):
                continue
            try:
                docs[cap_id] = load_openapi(str(url), client=http_client, allowed_hosts=trusted_hosts,
                                            allow_local_files=False)
            except OutboundPolicyError as exc:
                raise HTTPException(status_code=422, detail=f"OpenAPI 地址不被允许（{cap_id}）: {exc}") from None
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"读取 OpenAPI 失败（{cap_id}）: {type(exc).__name__}") from None
        return docs

    def build(workflow_id: str, assembly: Mapping[str, Any]) -> tuple[AgentSpec, list]:
        ir = workflows.get(workflow_id)
        if ir is None:
            raise HTTPException(status_code=404, detail=f"未导入的工作流: {workflow_id}")
        try:
            return ir_to_spec_with_diagnostics(ir, assembly, openapi_docs=resolve_docs(assembly),
                                               allow_write_methods=write_ok, allowed_hosts=trusted_hosts)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=f"装配单格式错误: {exc.errors()[:3]}") from None
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=f"装配单格式错误: {type(exc).__name__}: {exc}") from None

    def server_import_errors(spec: AgentSpec) -> list[Diagnostic]:
        """裸 Spec 关联到服务端已导入的工作流（workflow_id 或 source_hash 命中）时，重验该 IR 的 error 级诊断。

        堵住旁路：调用方拿 /api/specs/build 返回的 spec、删掉 source_snapshot.import_errors 再来编译也没用。
        """
        snap = spec.source_snapshot
        errors: list[Diagnostic] = list(tainted_sources.get(snap.source_hash or "", []))
        for ir in workflows.values():
            if (snap.workflow_id and ir.workflow_id == snap.workflow_id) or (
                    snap.source_hash and ir.source_hash == snap.source_hash):
                errors += [d for d in ir.diagnostics if d.level == "error"]
        unique = {(d.code, d.node_id, d.edge_id, d.message): d for d in errors}
        return [d.model_copy(update={"message": f"服务端已导入的工作流存在结构错误: {d.message}"})
                for d in unique.values()]

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "llm_model": s.llm_model, "auth_required": bool(token)}

    @app.post("/api/workflows/import")
    def import_workflow(payload: Any = Body(...)) -> dict[str, Any]:
        try:
            ir = import_workflow_json(payload if isinstance(payload, dict) else {"_invalid": payload})
        except WorkflowImportError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc), "diagnostics": _diag_dump(exc.diagnostics)})
        key = ir.workflow_id or ir.source_hash[:16]
        workflows[key] = ir
        if any(d.level == "error" for d in ir.diagnostics):
            tainted_sources[ir.source_hash] = [d for d in ir.diagnostics if d.level == "error"]
        return {"workflow_id": key, "ir": ir.model_dump(mode="json"), "diagnostics": _diag_dump(ir.diagnostics)}

    @app.post("/api/specs/build")
    def build_spec(req: BuildSpecRequest) -> dict[str, Any]:
        spec, diags = build(req.workflow_id, req.assembly)
        return {"spec": spec.to_dict(), "diagnostics": _diag_dump(diags)}

    @app.post("/api/bots/compile")
    def compile_bot(req: CompileRequest) -> dict[str, Any]:
        if req.spec is not None:
            try:
                spec = AgentSpec.model_validate(req.spec)
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=f"Spec 格式错误: {exc.errors()[:3]}") from None
            diags = validate_spec(spec, allow_write_methods=write_ok, allowed_hosts=trusted_hosts)
            diags = server_import_errors(spec) + diags
        elif req.workflow_id:
            spec, diags = build(req.workflow_id, req.assembly)
        else:
            raise HTTPException(status_code=422, detail="需要提供 spec 或 workflow_id")
        if any(d.level == "error" for d in diags):
            raise HTTPException(status_code=422, detail={"message": "Spec 存在阻断性缺口，无法编译",
                                                         "diagnostics": _diag_dump(diags)})
        # 先在不可变暂存构建里完成全部编译校验，再在原子切换发布指针前落盘版本：
        # - 409 / 422 编译失败不会留下孤儿版本；
        # - store.save() 失败时指针从未切换，并发读者不会看到任何待回滚或被删除的构建目录。
        with store.lock(spec.bot.name):
            prev_revision = store.latest_revision(spec.bot.name)
            staged = store.prepare(spec)
            saved_box: list[AgentSpec] = []

            class _VersionSaveError(RuntimeError):
                pass

            def _commit_version(_res: Any) -> None:
                try:
                    saved_spec = store.save(staged, req.message or "compile")
                    if saved_spec.revision != staged.revision:  # pragma: no cover - 同一把锁内不应发生
                        raise RuntimeError(f"版本号不一致：产物 {staged.revision} / 版本库 {saved_spec.revision}")
                    saved_box.append(saved_spec)
                except Exception as exc:  # noqa: BLE001
                    raise _VersionSaveError(f"{type(exc).__name__}: {exc}") from exc

            try:
                result = compile_spec(staged, generated, force=req.force, allow_write_methods=write_ok,
                                      allowed_hosts=trusted_hosts, before_publish=_commit_version)
            except ManagedFilesModifiedError as exc:
                raise HTTPException(status_code=409, detail={"message": str(exc), "modified_files": exc.files})
            except SpecValidationError as exc:
                raise HTTPException(status_code=422, detail={"message": str(exc),
                                                             "diagnostics": _diag_dump(exc.diagnostics)})
            except UnsafeOutputPathError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            except _VersionSaveError as exc:
                raise HTTPException(status_code=500, detail={
                    "message": "保存 Spec 版本失败，已回滚本次发布（发布指针未切换，运行产物保持为上一版本）",
                    "error": str(exc)}) from None
            except Exception as exc:  # noqa: BLE001
                if saved_box and saved_box[0].revision != prev_revision:
                    store.rollback(spec.bot.name, saved_box[0].revision)
                raise HTTPException(status_code=500, detail={
                    "message": "切换发布指针失败，已回滚本次版本与未发布产物",
                    "error": f"{type(exc).__name__}: {exc}"}) from None
            saved = saved_box[0]
        return {"bot_name": result.bot_name, "revision": saved.revision, "spec_hash": result.spec_hash,
                "output_dir": str(result.output_dir), "files": result.written,
                "forced_overwrites": result.forced_overwrites, "diagnostics": _diag_dump(diags)}

    @app.get("/api/bots/{bot_name}/versions")
    def versions(bot_name: str) -> list[dict[str, Any]]:
        check_bot_name(bot_name)
        return [v.__dict__ for v in store.list_versions(bot_name)]

    @app.get("/api/bots/{bot_name}/diff")
    def diff(bot_name: str, from_rev: int, to_rev: int) -> dict[str, Any]:
        check_bot_name(bot_name)
        try:
            d = store.diff(bot_name, from_rev, to_rev)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except InvalidBotNameError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return d.__dict__

    def ensure_bot(bot_name: str) -> None:
        check_bot_name(bot_name)
        if not (generated / bot_name / "agent" / "__init__.py").exists():
            raise HTTPException(status_code=404, detail=f"Bot 未编译: {bot_name}")

    def run_or_raise(fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs).to_dict()
        except InvalidRunInputError as exc:
            raise HTTPException(status_code=422, detail=exc.details) from None
        except (SpecVersionMismatchError, NoPendingInterruptError) as exc:
            raise HTTPException(status_code=409, detail=exc.details) from None
        except AgentRunError as exc:
            raise HTTPException(status_code=500, detail=exc.details) from None

    @app.post("/api/bots/{bot_name}/runs")
    def run(bot_name: str, req: RunRequest) -> dict[str, Any]:
        ensure_bot(bot_name)
        return run_or_raise(runtime.run, bot_name, req.user_input, inputs=req.inputs, thread_id=req.thread_id)

    @app.post("/api/bots/{bot_name}/runs/{thread_id}/resume")
    def resume(bot_name: str, thread_id: str, req: ResumeRequest) -> dict[str, Any]:
        ensure_bot(bot_name)
        check_thread_id(thread_id)
        return run_or_raise(runtime.resume, bot_name, thread_id, req.value)

    return app


def main() -> None:  # pragma: no cover - 手动启动入口
    import uvicorn

    s = get_settings()
    uvicorn.run(create_app(settings=s), host=s.api_host, port=s.api_port)


def __getattr__(name: str) -> Any:  # uvicorn agentgenerator.api.app:app 时按需创建
    if name == "app":
        return create_app()
    raise AttributeError(name)

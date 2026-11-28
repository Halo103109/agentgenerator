"""平台 FastAPI 接口（M1 最小可用）。

- ``POST /api/workflows/import``：上传上游原生 JSON → 返回 Workflow IR 与结构化诊断
- ``POST /api/specs/build``：IR + 装配单 → Agent Spec（含缺口诊断）
- ``POST /api/bots/compile``：编译 Spec → 生成代码包，并保存 Spec 版本
- ``GET  /api/bots/{bot}/versions``：Spec 版本历史；``GET /api/bots/{bot}/diff``：版本对比
- ``POST /api/bots/{bot}/runs``：运行；``POST /api/bots/{bot}/runs/{thread_id}/resume``：人工节点恢复
所有返回中的运行状态与链路追踪均已脱敏。

启动：``uvicorn agentgenerator.api.app:app --port 8800``
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from fastapi import Body, FastAPI, HTTPException
from pydantic import BaseModel, Field, ValidationError

from agentgenerator.compiler.codegen import ManagedFilesModifiedError, SpecValidationError, compile_spec
from agentgenerator.config import Settings, get_settings
from agentgenerator.importer import WorkflowImportError, import_workflow_json
from agentgenerator.ir_to_spec import ir_to_spec_with_diagnostics
from agentgenerator.models.ir import WorkflowIR
from agentgenerator.models.spec import AgentSpec, validate_spec
from agentgenerator.openapi_client import OpenAPIDoc, load_openapi
from agentgenerator.runtime.host import HostedRuntime
from agentgenerator.spec_store import SpecStore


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
    thread_id: str | None = None


class ResumeRequest(BaseModel):
    value: Any = True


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
) -> FastAPI:
    s = settings or get_settings()
    generated = Path(generated_dir or s.generated_dir)
    store = SpecStore(spec_store_dir or s.spec_store_dir)
    workflows: dict[str, WorkflowIR] = {}
    docs: dict[str, OpenAPIDoc] = dict(openapi_docs or {})

    def llm_factory() -> Any:
        from agentgenerator.llm import get_llm
        return get_llm(s)

    runtime = HostedRuntime(generated, llm=llm, llm_factory=None if llm is not None else llm_factory,
                            http_client=http_client, secrets=secrets, endpoints=endpoints)

    app = FastAPI(title="agentgenerator 平台接口", version="0.1.0")
    app.state.runtime = runtime
    app.state.store = store
    app.state.workflows = workflows

    def resolve_docs(assembly: Mapping[str, Any]) -> dict[str, OpenAPIDoc]:
        for cap in assembly.get("capabilities") or []:
            if cap.get("id") not in docs and cap.get("openapi_url") and not cap.get("operations"):
                try:
                    docs[cap["id"]] = load_openapi(cap["openapi_url"], client=http_client)
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(status_code=502, detail=f"读取 OpenAPI 失败（{cap['id']}）: {exc}") from None
        return docs

    def build(workflow_id: str, assembly: Mapping[str, Any]) -> tuple[AgentSpec, list]:
        ir = workflows.get(workflow_id)
        if ir is None:
            raise HTTPException(status_code=404, detail=f"未导入的工作流: {workflow_id}")
        try:
            return ir_to_spec_with_diagnostics(ir, assembly, openapi_docs=resolve_docs(assembly))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=f"装配单格式错误: {exc.errors()[:3]}") from None

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "llm_model": s.llm_model, "llm_base_url": s.llm_base_url}

    @app.post("/api/workflows/import")
    def import_workflow(payload: Any = Body(...)) -> dict[str, Any]:
        try:
            ir = import_workflow_json(payload if isinstance(payload, dict) else {"_invalid": payload})
        except WorkflowImportError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc),
                                                         "diagnostics": [d.model_dump() for d in exc.diagnostics]})
        key = ir.workflow_id or ir.source_hash[:16]
        workflows[key] = ir
        return {"workflow_id": key, "ir": ir.model_dump(mode="json"),
                "diagnostics": [d.model_dump() for d in ir.diagnostics]}

    @app.post("/api/specs/build")
    def build_spec(req: BuildSpecRequest) -> dict[str, Any]:
        spec, diags = build(req.workflow_id, req.assembly)
        return {"spec": spec.to_dict(), "diagnostics": [d.model_dump() for d in diags]}

    @app.post("/api/bots/compile")
    def compile_bot(req: CompileRequest) -> dict[str, Any]:
        if req.spec is not None:
            try:
                spec = AgentSpec.model_validate(req.spec)
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=f"Spec 格式错误: {exc.errors()[:3]}") from None
            diags = validate_spec(spec)
        elif req.workflow_id:
            spec, diags = build(req.workflow_id, req.assembly)
        else:
            raise HTTPException(status_code=422, detail="需要提供 spec 或 workflow_id")
        if any(d.level == "error" for d in diags):
            raise HTTPException(status_code=422, detail={"message": "Spec 存在阻断性缺口，无法编译",
                                                         "diagnostics": [d.model_dump() for d in diags]})
        saved = store.save(spec, req.message or "compile")
        try:
            result = compile_spec(saved, generated, force=req.force)
        except ManagedFilesModifiedError as exc:
            raise HTTPException(status_code=409, detail={"message": str(exc), "modified_files": exc.files})
        except SpecValidationError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc),
                                                         "diagnostics": [d.model_dump() for d in exc.diagnostics]})
        return {"bot_name": result.bot_name, "revision": saved.revision, "spec_hash": result.spec_hash,
                "output_dir": str(result.output_dir), "files": result.written,
                "forced_overwrites": result.forced_overwrites,
                "diagnostics": [d.model_dump() for d in diags]}

    @app.get("/api/bots/{bot_name}/versions")
    def versions(bot_name: str) -> list[dict[str, Any]]:
        return [v.__dict__ for v in store.list_versions(bot_name)]

    @app.get("/api/bots/{bot_name}/diff")
    def diff(bot_name: str, from_rev: int, to_rev: int) -> dict[str, Any]:
        try:
            d = store.diff(bot_name, from_rev, to_rev)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        return d.__dict__

    def ensure_bot(bot_name: str) -> None:
        if not (generated / bot_name / "agent" / "__init__.py").exists():
            raise HTTPException(status_code=404, detail=f"Bot 未编译: {bot_name}")

    @app.post("/api/bots/{bot_name}/runs")
    def run(bot_name: str, req: RunRequest) -> dict[str, Any]:
        ensure_bot(bot_name)
        return runtime.run(bot_name, req.user_input, inputs=req.inputs, thread_id=req.thread_id).to_dict()

    @app.post("/api/bots/{bot_name}/runs/{thread_id}/resume")
    def resume(bot_name: str, thread_id: str, req: ResumeRequest) -> dict[str, Any]:
        ensure_bot(bot_name)
        return runtime.resume(bot_name, thread_id, req.value).to_dict()

    return app


def __getattr__(name: str) -> Any:  # uvicorn agentgenerator.api.app:app 时按需创建
    if name == "app":
        return create_app()
    raise AttributeError(name)

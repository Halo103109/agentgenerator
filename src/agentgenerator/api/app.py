"""平台 FastAPI 接口（M1 最小闭环 + M2 装配工作台）。

- ``POST /api/workflows/import``：上传上游原生 JSON → 返回 Workflow IR 与结构化诊断
- ``POST /api/specs/build``：IR + 装配单 → Agent Spec（含缺口诊断；上游导入的结构错误同样阻断）
- ``POST /api/bots/compile``：编译 Spec → 原子发布代码包 → 保存 Spec 版本（两阶段提交：任一步失败都回滚，
  产物与版本库始终一致，不留孤儿版本）
- ``GET  /api/bots/{bot}/versions``：Spec 版本历史；``GET /api/bots/{bot}/diff``：版本对比
- ``POST /api/bots/{bot}/runs``：运行；``POST /api/bots/{bot}/runs/{thread_id}/resume``：人工节点恢复
所有返回中的运行状态与链路追踪均已脱敏。

M2 装配工作台（``/api/sessions/*``、``/api/secrets/*``，见 ``api/workbench.py``）：会话、带乐观锁的类型化补丁、
AI 预填、建造对话、真实只读试调、开发待办、托管凭证、从会话一键编译；工作流快照 / 会话等持久化到 SQLite
（默认 ``.agentgenerator/workspace.db``，重启不丢）。``/`` 提供三栏网页工作台（``web_dist`` 构建产物）。

安全基线：
- 默认只监听 127.0.0.1（``python -m agentgenerator.api``）；配置 ``API_TOKEN`` 后，除 ``/api/health`` 外
  所有 ``/api/*`` 接口要求 ``Authorization: Bearer <token>``（网页静态资源本身不含数据，无需令牌）；
- ``bot_name`` / ``thread_id`` 严格校验，拒绝路径遍历；
- OpenAPI 文档只允许从白名单主机的 http(s) 地址读取，禁止读服务器本地文件；能力 base_url 也必须在白名单内；
- M1/M2 只允许只读接口（GET / HEAD）。

启动：``python -m agentgenerator.api``（或 ``uvicorn agentgenerator.api.app:app --host 127.0.0.1 --port 8800``）
"""
from __future__ import annotations

import hmac
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Collection, Mapping

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.exception_handlers import http_exception_handler
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, Field, ValidationError

from agentgenerator.compiler.codegen import (
    ManagedFilesModifiedError,
    SpecValidationError,
    UnsafeOutputPathError,
    compile_spec,
    rollback_publish,
)
from agentgenerator.config import Settings, get_settings
from agentgenerator.importer import WorkflowImportError
from agentgenerator.ir_to_spec import ir_to_spec_with_diagnostics
from agentgenerator.models.diagnostics import Diagnostic
from agentgenerator.models.spec import AgentSpec, is_identifier, validate_spec
from agentgenerator.netpolicy import OutboundPolicyError, host_of, normalize_origins, parse_hosts
from agentgenerator.openapi_client import OpenAPIDoc, load_openapi
from agentgenerator.persistence import SecretVault, SecretVaultError, WorkflowRepo, WorkspaceDB
from agentgenerator.runtime.host import (
    AgentRunError,
    HostedRuntime,
    InvalidRunInputError,
    NoPendingInterruptError,
    SpecVersionMismatchError,
)
from agentgenerator.spec_store import InvalidBotNameError, SpecStore
from agentgenerator.workbench import ServiceError, WorkbenchService

from .workbench import register_workbench_routes

THREAD_ID_PATTERN = r"^[A-Za-z0-9_.\-]{1,128}$"
_THREAD_ID = re.compile(THREAD_ID_PATTERN)
PUBLIC_PATHS = frozenset({"/api/health"})
WEB_DIST = Path(__file__).resolve().parent.parent / "web_dist"
_UNSET: Any = object()
_logger = logging.getLogger("agentgenerator.api")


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
    db_path: str | Path | None = None,
    secret_vault_path: str | Path | None = None,
    builder_llm: Any = _UNSET,
    web_dist_dir: str | Path | None = None,
) -> FastAPI:
    """创建平台应用。

    M2 新增：``db_path``（SQLite 工作区数据库，测试可指向 ``tmp_path``）、``secret_vault_path``（托管凭证文件）、
    ``builder_llm``（Builder Agent / AI 预填用的大模型；不传时：注入了 ``llm`` 的测试环境不启用，
    生产环境在配置了 LLM 时按需创建）、``web_dist_dir``（网页工作台构建产物目录）。
    """
    s = settings or get_settings()
    generated = Path(generated_dir or s.generated_dir)
    store = SpecStore(spec_store_dir or s.spec_store_dir)
    db = WorkspaceDB(db_path or s.workspace_db)
    workflow_repo = WorkflowRepo(db)  # 工作流快照 + 永久含错源哈希（重启不丢）
    vault = SecretVault(secret_vault_path or s.secret_vault_file or Path(db.path).parent / "secrets.json")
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
    policy_origins = secret_origins if secret_origins is not None else (s.secret_origins or None)
    # 托管凭证：部署方注入的同名凭证优先；加载 vault 时同样强制白名单主机与部署 SECRET_ORIGINS 上限
    try:
        vault_values = vault.values()
        vault_origins = vault.origins()
    except SecretVaultError as exc:
        _logger.error("%s", exc)
        vault_values, vault_origins = {}, {}
    for ref, value in vault_values.items():
        if runtime.is_deployment_secret(ref):
            continue
        bound = frozenset(o for o in normalize_origins(vault_origins.get(ref, [])) if host_of(o) in trusted_hosts)
        if policy_origins and ref in policy_origins:
            bound = bound & normalize_origins(policy_origins[ref])
        runtime.set_managed_secret(ref, value, bound)

    if builder_llm is _UNSET:
        builder_llm, builder_factory = None, (llm_factory if llm is None and s.llm_configured() else None)
    else:
        builder_factory = None
    cpic_base = s.cpic_api_base_url.rstrip("/")
    if cpic_base == "http://127.0.0.1:8900" and s.mock_cpic_port != 8900:
        cpic_base = f"http://127.0.0.1:{s.mock_cpic_port}"
    workbench = WorkbenchService(
        db=db, vault=vault, runtime=runtime, store=store, trusted_hosts=trusted_hosts,
        allow_write_methods=write_ok, http_client=http_client, openapi_docs=docs, builder_llm=builder_llm,
        builder_llm_factory=builder_factory,
        settings_secret_origins=policy_origins,
        correction_threshold=s.upstream_correction_threshold,
        default_openapi_url=cpic_base + "/openapi.json")

    def require_token(request: Request) -> None:
        path = request.url.path
        if not token or path in PUBLIC_PATHS or not path.startswith("/api/"):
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
        db.close()

    app = FastAPI(title="agentgenerator 平台接口", version="0.1.0", lifespan=lifespan,
                  dependencies=[Depends(require_token)])
    app.state.runtime = runtime
    app.state.store = store
    app.state.db = db
    app.state.workflows = workflow_repo
    app.state.workbench = workbench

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
        ir = workflow_repo.get(workflow_id)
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
        errors: list[Diagnostic] = list(workflow_repo.tainted(snap.source_hash or ""))
        errors += workflow_repo.import_errors_for(snap.workflow_id or None, snap.source_hash or None)
        unique = {(d.code, d.node_id, d.edge_id, d.message): d for d in errors}
        return [d.model_copy(update={"message": f"服务端已导入的工作流存在结构错误: {d.message}"})
                for d in unique.values()]

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "llm_model": s.llm_model, "auth_required": bool(token),
                "builder_llm": workbench.builder_llm is not None if builder_llm is not None else bool(builder_factory)}

    @app.post("/api/workflows/import")
    def import_workflow(payload: Any = Body(...)) -> dict[str, Any]:
        try:
            key, ir = workbench.import_workflow(payload if isinstance(payload, dict) else {"_invalid": payload})
        except WorkflowImportError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc), "diagnostics": _diag_dump(exc.diagnostics)})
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
        return publish(spec, force=req.force, message=req.message, diags=diags)

    def publish(spec: AgentSpec, *, force: bool = False, message: str = "", diags: list | None = None,
                before_switch: Callable[[Any, AgentSpec], None] | None = None) -> dict[str, Any]:
        """编译 + 原子发布 + 保存版本（/api/bots/compile 与工作台会话编译共用）。"""
        diags = list(diags or [])
        if any(d.level == "error" for d in diags):
            raise HTTPException(status_code=422, detail={"message": "Spec 存在阻断性缺口，无法编译",
                                                         "diagnostics": _diag_dump(diags)})
        # 先在不可变暂存构建里完成全部编译校验，再在原子切换发布指针前落盘版本：
        # - 409 / 422 编译失败不会留下孤儿版本；
        # - store.save() 或 before_switch 失败时指针从未切换，并发读者不会看到任何待回滚或被删除的构建目录。
        with store.lock(spec.bot.name):
            prev_revision = store.latest_revision(spec.bot.name)
            staged = store.prepare(spec)
            saved_box: list[AgentSpec] = []

            class _VersionSaveError(RuntimeError):
                pass

            def _commit_version(compile_res: Any) -> None:
                try:
                    saved_spec = store.save(staged, message or "compile")
                    if saved_spec.revision != staged.revision:  # pragma: no cover - 同一把锁内不应发生
                        raise RuntimeError(f"版本号不一致：产物 {staged.revision} / 版本库 {saved_spec.revision}")
                    saved_box.append(saved_spec)
                except Exception as exc:  # noqa: BLE001
                    raise _VersionSaveError(f"{type(exc).__name__}: {exc}") from exc
                if before_switch is not None:
                    try:
                        before_switch(compile_res, saved_spec)
                    except BaseException:
                        if saved_box and saved_box[0].revision != prev_revision:
                            store.rollback(spec.bot.name, saved_box[0].revision)
                            saved_box.clear()
                        raise

            try:
                result = compile_spec(staged, generated, force=force, allow_write_methods=write_ok,
                                      allowed_hosts=trusted_hosts, before_publish=_commit_version)
            except ServiceError:
                raise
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

    register_workbench_routes(app, workbench, publish=publish)
    _mount_web(app, Path(web_dist_dir) if web_dist_dir else WEB_DIST)
    return app


_MISSING_UI = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>agentgenerator</title>
<body style="font-family:system-ui;padding:48px;color:#1f2937">
<h2>agentgenerator 装配工作台</h2>
<p>网页前端尚未构建。请执行：</p>
<pre style="background:#f3f4f6;padding:12px;border-radius:8px">cd frontend &amp;&amp; npm install &amp;&amp; npm run build</pre>
<p>构建产物会输出到 <code>src/agentgenerator/web_dist</code>，刷新本页即可。接口文档见 <a href="/docs">/docs</a>。</p>
</body></html>"""


def _mount_web(app: FastAPI, dist: Path) -> None:
    """单端口集成：``/`` 返回工作台页面，``/assets`` 动态提供静态资源；``/api``、``/docs`` 不受影响。"""
    dist = dist.resolve()
    index = dist / "index.html"
    assets_dir = (dist / "assets").resolve()

    def _safe_file(root: Path, rel: str) -> Path | None:
        if not rel or "\x00" in rel:
            return None
        try:
            candidate = (root / rel).resolve()
            if candidate.is_file() and candidate.is_relative_to(root):
                return candidate
        except (ValueError, OSError):
            return None
        return None

    @app.get("/assets/{asset_path:path}", include_in_schema=False)
    def web_asset(asset_path: str) -> Any:
        # 动态定位构建产物：即使服务启动后再执行 npm run build，刷新页面也能直接加载资源
        target = _safe_file(assets_dir, asset_path)
        if target is None:
            raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(target)

    @app.get("/", include_in_schema=False)
    def web_index() -> Any:
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return HTMLResponse(_MISSING_UI)

    async def not_found(request: Request, exc: StarletteHTTPException) -> Any:
        """未匹配到路由的 GET：根目录静态文件或回落到单页应用；``/api`` 等其余情况保持原有 JSON 错误。"""
        path = request.url.path.lstrip("/")
        is_web = request.method in ("GET", "HEAD") and exc.status_code == 404 and not (
            path.startswith(("api/", "assets/")) or path in ("api", "docs", "redoc", "openapi.json"))
        if is_web:
            candidate = _safe_file(dist, path)
            if candidate is not None and candidate != index:
                return FileResponse(candidate)
            if index.is_file():
                return FileResponse(index, headers={"Cache-Control": "no-cache"})
            return HTMLResponse(_MISSING_UI)
        return await http_exception_handler(request, exc)

    app.add_exception_handler(StarletteHTTPException, not_found)


def _start_mock_cpic(s: Settings) -> None:  # pragma: no cover - 手动启动入口
    """端口空闲且服务仅监听本机回环时，在后台线程启动本地模拟太平洋后台，方便打开网页即可试调。"""
    import socket
    import threading

    import uvicorn

    from agentgenerator.mock_cpic.app import create_app as create_mock

    if s.api_host not in ("127.0.0.1", "localhost", "::1"):
        _logger.info("非本机回环监听（%s），跳过自动启动本地模拟太平洋后台", s.api_host)
        return
    if "127.0.0.1" not in s.allowed_hosts():
        _logger.info("出站白名单不含 127.0.0.1，跳过自动启动本地模拟太平洋后台")
        return
    if s.mock_cpic_port == s.api_port:
        _logger.warning("mock_cpic_port (%s) 与 api_port 冲突，跳过启动本地模拟太平洋后台", s.mock_cpic_port)
        return
    with socket.socket() as sock:
        sock.settimeout(1.0)
        if sock.connect_ex(("127.0.0.1", s.mock_cpic_port)) == 0:
            _logger.warning("端口 %s 已被占用，跳过启动本地模拟太平洋后台", s.mock_cpic_port)
            return
    token = s.mock_cpic_token.get_secret_value() or None
    server = uvicorn.Server(uvicorn.Config(create_mock(api_token=token), host="127.0.0.1", port=s.mock_cpic_port,
                                           log_level="warning"))
    threading.Thread(target=server.run, name="mock-cpic", daemon=True).start()
    hint = "（演示令牌：在“安全凭证”中为 CPIC_API_TOKEN 填入 cpic-demo-token）" if token == "cpic-demo-token" else ""
    print(f"本地模拟太平洋后台：http://127.0.0.1:{s.mock_cpic_port}/openapi.json {hint}")


def main() -> None:  # pragma: no cover - 手动启动入口
    import uvicorn

    s = get_settings()
    if s.mock_cpic_autostart:
        _start_mock_cpic(s)
    print(f"agentgenerator 装配工作台：http://{s.api_host}:{s.api_port}/   （接口文档 /docs）")
    uvicorn.run(create_app(settings=s), host=s.api_host, port=s.api_port)


def __getattr__(name: str) -> Any:  # uvicorn agentgenerator.api.app:app 时按需创建
    if name == "app":
        return create_app()
    raise AttributeError(name)

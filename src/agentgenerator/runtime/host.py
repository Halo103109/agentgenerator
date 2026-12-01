"""Compile-to-Run 托管运行时：直接加载并运行编译器产出的 ``generated/<bot>/agent`` 代码包。

平台不另写 Spec 解释器——托管运行与独立剥离交付跑的是同一份生成代码，行为一致。
默认使用 MemorySaver 作为 checkpointer，支持人工节点 interrupt 后用 Command(resume=...) 恢复。

运行一致性与安全：
- 代码包加载全局加锁，执行成功后才对外可见；``agent/custom/`` 的改动也纳入指纹，改了即热重载；
- 同一会话（bot + thread_id）串行执行；会话首次运行时把代码包 ``SPEC_HASH`` 写入 checkpoint 元数据，
  之后的 run / resume 若发现当前代码包版本与会话绑定的版本不一致，明确拒绝（防止旧断点跑新代码）；
- 外部输入只接受 Spec 声明的业务字段，系统字段与未声明字段一律拒绝；
- 凭证强制绑定目标 origin（scheme://host:port），Spec 无法把 A 服务的凭证配到 B 服务上发出去；
- 日志只记录事件元数据（字段名、耗时、状态码、路由），不记录用户原文、完整 State 与规则赋值明文。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Collection, Mapping

import httpx
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from agentgenerator.compiler.codegen import MANIFEST_NAME
from agentgenerator.compiler.runtime_lib.redact import redact, redact_text
from agentgenerator.netpolicy import DEFAULT_ALLOWED_HOSTS, host_of, normalize_origins

__all__ = [
    "HostedRuntime",
    "RunResult",
    "TraceCollector",
    "RedactingFilter",
    "load_agent_package",
    "package_fingerprint",
    "module_fingerprint",
    "RuntimeHostError",
    "InvalidRunInputError",
    "SpecVersionMismatchError",
    "NoPendingInterruptError",
    "AgentRunError",
]

TRACE_LOGGER = "agentgenerator.trace"
PIN_KEYS = ("spec_hash", "package_fingerprint")  # 会话绑定的代码包版本信息（写入 checkpoint 元数据）
SYSTEM_FIELD_NAMES_FALLBACK = ("user_input", "api_outcomes", "errors")


class RedactingFilter(logging.Filter):
    """日志脱敏过滤器：格式化后的消息统一过一遍 redact_text。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_text(record.getMessage())
        record.args = ()
        return True


_logger = logging.getLogger(TRACE_LOGGER)
if not any(isinstance(f, RedactingFilter) for f in _logger.filters):
    _logger.addFilter(RedactingFilter())


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class RuntimeHostError(RuntimeError):
    """托管运行时的可预期错误，带结构化详情（供 API 转成 4xx/5xx）。"""

    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        self.details = {"message": message, **details}


class InvalidRunInputError(RuntimeHostError, ValueError):
    """外部输入包含系统字段或未在 Spec 中声明的字段。"""


class SpecVersionMismatchError(RuntimeHostError):
    """会话绑定的代码包版本与当前代码包不一致（重新编译过）。"""


class NoPendingInterruptError(RuntimeHostError):
    """恢复一个不存在或没有待确认中断的会话。"""


class AgentRunError(RuntimeHostError):
    """生成代码运行失败（决策条件求值失败、模型不可用等）。"""


# ---------------------------------------------------------------------------
# 链路追踪：完整（已脱敏）事件回传给调用方；日志只写元数据
# ---------------------------------------------------------------------------
_LOG_KEYS = frozenset({
    "ts", "event", "bot", "thread_id", "run_id", "node", "execution_type", "elapsed_ms", "status_code", "outcome",
    "operation_id", "capability", "method", "path", "from_node", "to", "edge", "edge_kind", "condition", "status",
    "pending_nodes", "attempt", "parsed", "fields", "approved", "rejected_reason", "updated_fields", "input_fields",
    "assigned_fields", "failed_fields", "statuses", "field", "on_error", "user_input_chars", "spec_hash", "has_payload_hash", "error_type", "error",
})
_LOG_ERROR_LIMIT = 300


def _log_view(record: Mapping[str, Any]) -> dict[str, Any]:
    view = {k: v for k, v in record.items() if k in _LOG_KEYS}
    if isinstance(view.get("error"), str) and len(view["error"]) > _LOG_ERROR_LIMIT:
        view["error"] = view["error"][:_LOG_ERROR_LIMIT] + "…"
    return view


class TraceCollector:
    """收集一次运行的结构化链路事件（入库前再次脱敏），并把元数据写入 agentgenerator.trace 日志。"""

    def __init__(self, bot_name: str, thread_id: str, run_id: str):
        self.bot_name, self.thread_id, self.run_id = bot_name, thread_id, run_id
        self.events: list[dict[str, Any]] = []

    def __call__(self, event: Mapping[str, Any]) -> None:
        record = redact({**event, "bot": self.bot_name, "thread_id": self.thread_id, "run_id": self.run_id})
        self.events.append(record)
        _logger.info(json.dumps(_log_view(record), ensure_ascii=False, default=str))


@dataclass
class RunResult:
    bot_name: str
    thread_id: str
    run_id: str
    status: str                     # completed / interrupted
    state: dict[str, Any]
    interrupts: list[Any] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    elapsed_ms: float = 0.0
    spec_hash: str | None = None

    @property
    def reply(self) -> str | None:
        return self.state.get("reply")

    def to_dict(self) -> dict[str, Any]:
        return {"bot_name": self.bot_name, "thread_id": self.thread_id, "run_id": self.run_id,
                "status": self.status, "reply": self.reply, "state": self.state, "interrupts": self.interrupts,
                "trace": self.trace, "elapsed_ms": self.elapsed_ms, "spec_hash": self.spec_hash}


# ---------------------------------------------------------------------------
# 代码包加载
# ---------------------------------------------------------------------------
_LOAD_LOCK = threading.RLock()
_LOADED: dict[str, ModuleType] = {}       # 模块名 -> 已完整执行的代码包
_CURRENT_BY_DIR: dict[str, str] = {}      # Bot 目录（逻辑路径）-> 当前模块名（用于回收旧版本）


FINGERPRINT_ATTR = "__agentgenerator_package_fingerprint__"


RUNTIME_EXCLUDED_PREFIXES = ("tests/",)  # 测试与 scenarios.yaml 不属于运行工件：改测例不改变指纹，不误伤挂起会话


def _runtime_manifest_bytes(raw: bytes) -> bytes:
    """受管清单中与运行相关的部分（剔除 tests/ 下的文件）的规范化字节。清单损坏时退回原始字节。"""
    try:
        data = json.loads(raw.decode("utf-8"))
        files = {k: v for k, v in (data.get("files") or {}).items() if not k.startswith(RUNTIME_EXCLUDED_PREFIXES)}
    except (ValueError, AttributeError):
        return raw
    return json.dumps({**data, "files": files}, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _package_fingerprint(bot_dir: Path, agent_dir: Path) -> bytes:
    """受管清单（剔除 tests/）+ custom/ 下全部文件内容：任何运行工件变化都会得到新的模块名（即热重载）。"""
    manifest = bot_dir / MANIFEST_NAME
    h = hashlib.sha256()
    if manifest.exists():
        h.update(_runtime_manifest_bytes(manifest.read_bytes()))
    else:
        h.update(str((agent_dir / "__init__.py").stat().st_mtime_ns).encode())
    custom = agent_dir / "custom"
    if custom.is_dir():
        for path in sorted(custom.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                h.update(path.relative_to(custom).as_posix().encode("utf-8") + b"\0")
                h.update(path.read_bytes())
    return h.digest()


def package_fingerprint(bot_dir: str | Path) -> str:
    """运行代码包指纹（受管清单剔除 tests/ + agent/custom/ 全部文件），十六进制。"""
    real = Path(bot_dir).resolve()
    return _package_fingerprint(real, real / "agent").hex()


def module_fingerprint(module: ModuleType) -> str | None:
    """已加载代码包的指纹（加载时计算并固定在模块上）。"""
    return getattr(module, FINGERPRINT_ATTR, None)


def _purge_modules(name: str) -> None:
    for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        sys.modules.pop(mod, None)
    _LOADED.pop(name, None)


def load_agent_package(bot_dir: str | Path) -> ModuleType:
    """以唯一模块名加载 ``<bot_dir>/agent``（互不污染；重新编译或改了 custom/ 后自动加载新代码）。

    - 先把发布指针解析成具体的不可变构建目录，指纹计算与模块加载都固定在这一个目录里：
      加载过程中即使发生新的发布，也不会混入新旧两个版本的子模块；
    - 全局加锁：并发调用只会拿到完整执行过的模块。相对导入要求执行期间父包已在 ``sys.modules`` 中，
      因此执行期间临时登记；执行失败会连同子模块一起清除，成功后才登记到可复用缓存。
    """
    logical = os.path.abspath(bot_dir)
    with _LOAD_LOCK:
        real = Path(bot_dir).resolve()
        agent_dir = real / "agent"
        init = agent_dir / "__init__.py"
        if not init.exists():
            raise FileNotFoundError(f"没有找到生成的代码包: {Path(bot_dir) / 'agent'}")
        fingerprint = _package_fingerprint(real, agent_dir)
        digest = hashlib.sha256(str(agent_dir).encode() + fingerprint).hexdigest()[:12]
        name = f"agbot_{Path(bot_dir).name}_{digest}"
        cached = _LOADED.get(name)
        if cached is not None:
            return cached
        spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[str(agent_dir)])
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            _purge_modules(name)
            raise
        setattr(module, FINGERPRINT_ATTR, fingerprint.hex())
        previous = _CURRENT_BY_DIR.get(logical)
        if previous and previous != name:  # 回收同一 Bot 的旧版本模块（已在运行的调用持有自己的引用，不受影响）
            _purge_modules(previous)
        _CURRENT_BY_DIR[logical] = name
        _LOADED[name] = module
        return module


# ---------------------------------------------------------------------------
# 托管运行时
# ---------------------------------------------------------------------------
class HostedRuntime:
    def __init__(
        self,
        generated_root: str | Path,
        *,
        llm: Any = None,
        llm_factory: Callable[[], Any] | None = None,
        http_client: Any = None,
        secrets: Mapping[str, str] | None = None,
        endpoints: Mapping[str, str] | None = None,
        checkpointer: Any = None,
        confirm_hook: Callable[[dict], Any] | None = None,
        allowed_hosts: Collection[str] | None = None,
        allow_write_methods: bool = False,
        secret_origins: Mapping[str, Collection[str]] | None = None,
        business_now: Any = None,
        business_tz: str | None = None,
    ):
        self.generated_root = Path(generated_root)
        self._llm = llm
        self._llm_factory = llm_factory
        self._llm_lock = threading.Lock()
        self._owns_http = http_client is None
        self.http_client = http_client if http_client is not None else httpx.Client(timeout=10.0)
        self.secrets = dict(secrets or {})
        self.endpoints = dict(endpoints or {})
        self.checkpointer = checkpointer or MemorySaver()
        self.confirm_hook = confirm_hook
        # 出站白名单 = 平台配置（默认本机回环）+ 部署方显式注入的 endpoints 主机（可信配置）。
        # 注意：不包含 Spec 里的 base_url —— Spec 可能来自不可信输入，凭证绝不能跟着它发往任意主机。
        base = {h.lower() for h in (allowed_hosts if allowed_hosts is not None else DEFAULT_ALLOWED_HOSTS)}
        self.allowed_hosts = frozenset(base | {h for h in map(host_of, self.endpoints.values()) if h})
        self.allow_write_methods = allow_write_methods
        self.business_now = business_now      # 只读业务时钟（None = 系统当前日期）
        self.business_tz = business_tz
        self.secret_origins = self._bind_secret_origins(secret_origins)
        self._secrets_lock = threading.RLock()
        self._deployment_secrets: frozenset[str] = frozenset(self.secrets.keys())
        self._thread_locks: dict[str, threading.Lock] = {}
        self._thread_locks_guard = threading.Lock()

    # ---- 凭证原子快照与托管更新 -------------------------------------------
    def is_deployment_secret(self, secret_ref: str) -> bool:
        return secret_ref in self._deployment_secrets

    def secrets_snapshot(self) -> tuple[dict[str, str], dict[str, frozenset[str]]]:
        """在同一临界区内成对读取凭证与 origin 绑定，消除轮换时的跨 origin TOCTOU 窗口。"""
        with self._secrets_lock:
            return dict(self.secrets), dict(self.secret_origins)

    def set_managed_secret(self, secret_ref: str, value: str, origins: Collection[str]) -> None:
        """原子替换托管凭证与绑定 origin（部署注入的同名凭证受保护不可覆盖）。"""
        with self._secrets_lock:
            if secret_ref in self._deployment_secrets:
                raise PermissionError(f"凭证 {secret_ref} 由部署环境注入，不可覆写")
            new_secrets = dict(self.secrets)
            new_origins = dict(self.secret_origins)
            new_secrets[secret_ref] = value
            new_origins[secret_ref] = normalize_origins(origins)
            self.secrets = new_secrets
            self.secret_origins = new_origins

    def remove_managed_secret(self, secret_ref: str) -> None:
        """原子移除托管凭证（部署注入的同名凭证受保护不可删除）。"""
        with self._secrets_lock:
            if secret_ref in self._deployment_secrets:
                raise PermissionError(f"凭证 {secret_ref} 由部署环境注入，不可删除")
            new_secrets = dict(self.secrets)
            new_origins = dict(self.secret_origins)
            new_secrets.pop(secret_ref, None)
            new_origins.pop(secret_ref, None)
            self.secrets = new_secrets
            self.secret_origins = new_origins

    # ---- 内部 -------------------------------------------------------------
    def _bind_secret_origins(self, explicit: Mapping[str, Collection[str]] | None) -> dict[str, frozenset[str]]:
        """托管运行时强制凭证绑定 origin：显式配置优先；未配置时只在唯一 origin 无歧义时推导。

        推导规则：只有当所有 endpoints 指向同一个 origin 时，才能唯一确定凭证归属；
        只要存在凭证且配置了多个服务 origin，无法判断该凭证属于哪个服务，直接拒绝启动，要求显式配置 secret_origins。
        """
        if explicit is not None:
            return {ref: normalize_origins(urls) for ref, urls in explicit.items()}
        origins = normalize_origins(self.endpoints.values())
        if self.secrets and len(origins) > 1:
            raise ValueError("存在凭证且配置了多个服务地址时必须显式配置 secret_origins（secret_ref -> 允许的 origin），"
                             f"当前凭证 {sorted(self.secrets)}，服务 origin {sorted(origins)}")
        return {ref: origins for ref in self.secrets}

    @property
    def llm(self) -> Any:
        if self._llm is None and self._llm_factory is not None:
            with self._llm_lock:
                if self._llm is None:
                    self._llm = self._llm_factory()
        return self._llm

    def package(self, bot_name: str) -> ModuleType:
        return load_agent_package(self.generated_root / bot_name)

    def _deps(self, module: ModuleType, tracer: Callable[[dict], None] | None) -> Any:
        secrets_snap, origins_snap = self.secrets_snapshot()
        return module.AgentDeps(
            llm=self.llm,
            checkpointer=self.checkpointer,
            http_client=self.http_client,
            secrets=secrets_snap,
            endpoints=self.endpoints,
            confirm_hook=self.confirm_hook,
            tracer=tracer,
            allowed_hosts=self.allowed_hosts,
            allow_write_methods=self.allow_write_methods,
            secret_origins=origins_snap,
            **{k: v for k, v in (("business_now", self.business_now), ("business_tz", self.business_tz))
               if v is not None},
        )

    @staticmethod
    def _config(bot_name: str, thread_id: str, pins: Mapping[str, str | None] | None = None) -> dict[str, Any]:
        config: dict[str, Any] = {"configurable": {"thread_id": f"{bot_name}:{thread_id}"}}
        if pins:  # 写入本次产生的每个 checkpoint 的元数据：会话与代码包版本绑定
            config["metadata"] = {**{k: v for k, v in pins.items() if v}, "bot": bot_name}
        return config

    def _thread_lock(self, bot_name: str, thread_id: str) -> threading.Lock:
        key = f"{bot_name}:{thread_id}"
        with self._thread_locks_guard:
            return self._thread_locks.setdefault(key, threading.Lock())

    @staticmethod
    def _bound_pins(app: Any, config: Mapping[str, Any]) -> tuple[bool, dict[str, str]]:
        """(会话是否已有存档, 会话绑定的版本信息)。取最近一个带绑定元数据的 checkpoint。"""
        has_checkpoint = False
        for snapshot in app.get_state_history(config):
            has_checkpoint = True
            meta = snapshot.metadata or {}
            bound = {k: meta[k] for k in PIN_KEYS if meta.get(k)}
            if bound:
                return True, bound
        return has_checkpoint, {}

    @staticmethod
    def _check_inputs(module: ModuleType, inputs: Mapping[str, Any]) -> None:
        system = set(getattr(module, "SYSTEM_FIELD_NAMES", SYSTEM_FIELD_NAMES_FALLBACK))
        declared = set(getattr(module, "FIELD_SPECS", {})) - system
        forbidden = sorted(set(inputs) & system)
        unknown = sorted(set(inputs) - system - declared)
        if forbidden or unknown:
            raise InvalidRunInputError(
                "运行输入只能包含 Spec 声明的业务字段" + (f"；不允许写系统字段 {forbidden}" if forbidden else "")
                + (f"；未声明字段 {unknown}" if unknown else ""),
                forbidden_fields=forbidden, unknown_fields=unknown)

    def _execute(self, bot_name: str, thread_id: str, payload: Any, kind: str,
                 start_fields: Mapping[str, Any], *, module: ModuleType, resume: bool) -> RunResult:
        spec_hash = getattr(module, "SPEC_HASH", None)
        pins = {"spec_hash": spec_hash, "package_fingerprint": module_fingerprint(module)}
        run_id = uuid.uuid4().hex[:12]
        collector = TraceCollector(bot_name, thread_id, run_id)
        app = self._deps_app(module, collector)
        config = self._config(bot_name, thread_id, pins)

        has_checkpoint, bound = self._bound_pins(app, config)
        if resume:
            snapshot = app.get_state(config) if has_checkpoint else None
            if snapshot is None or not snapshot.next:
                raise NoPendingInterruptError(f"会话 {thread_id} 没有待恢复的人工确认中断", thread_id=thread_id)
        changed = sorted(k for k, v in bound.items() if pins.get(k) and v != pins[k])
        if changed:
            what = "Spec 内容" if "spec_hash" in changed else "代码包（含 agent/custom/ 扩展）"
            raise SpecVersionMismatchError(
                f"会话 {thread_id} 绑定的{what}与当前版本不一致，拒绝在新代码上继续旧会话",
                thread_id=thread_id, changed=changed,
                bound_spec_hash=bound.get("spec_hash"), current_spec_hash=spec_hash,
                bound_package_fingerprint=bound.get("package_fingerprint"),
                current_package_fingerprint=pins["package_fingerprint"])

        collector({"ts": round(time.time(), 3), "event": kind, "spec_hash": spec_hash, **start_fields})
        started = time.perf_counter()
        try:
            app.invoke(payload, config)
        except Exception as exc:  # noqa: BLE001 - 统一转成结构化运行错误
            error = redact_text(f"{type(exc).__name__}: {exc}")
            collector({"ts": round(time.time(), 3), "event": "run_error", "error_type": type(exc).__name__,
                       "error": error})
            details = getattr(exc, "details", None)
            raise AgentRunError(error, **(dict(details) if isinstance(details, Mapping) else {}),
                                error_type=type(exc).__name__, thread_id=thread_id) from exc
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        snapshot = app.get_state(config)
        interrupts = [i.value for i in getattr(snapshot, "interrupts", ())]
        status = "interrupted" if snapshot.next else "completed"
        collector({"ts": round(time.time(), 3), "event": "run_end", "status": status, "elapsed_ms": elapsed,
                   "pending_nodes": list(snapshot.next)})
        return RunResult(bot_name=bot_name, thread_id=thread_id, run_id=run_id, status=status,
                         state=redact(dict(snapshot.values)), interrupts=redact(interrupts),
                         trace=collector.events, elapsed_ms=elapsed, spec_hash=spec_hash)

    def _deps_app(self, module: ModuleType, collector: TraceCollector) -> Any:
        return module.build_graph(self._deps(module, collector)).compile(checkpointer=self.checkpointer)

    def close(self) -> None:
        if self._owns_http:
            self.http_client.close()

    def __enter__(self) -> "HostedRuntime":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---- 公共接口 ---------------------------------------------------------
    def run(self, bot_name: str, user_input: str = "", *, inputs: Mapping[str, Any] | None = None,
            thread_id: str | None = None) -> RunResult:
        thread_id = thread_id or uuid.uuid4().hex[:12]
        module = self.package(bot_name)
        inputs = dict(inputs or {})
        self._check_inputs(module, inputs)
        payload = {**inputs, "user_input": user_input}
        with self._thread_lock(bot_name, thread_id):
            return self._execute(bot_name, thread_id, payload, "run_start",
                                 {"user_input_chars": len(user_input), "input_fields": sorted(payload)},
                                 module=module, resume=False)

    def resume(self, bot_name: str, thread_id: str, value: Any) -> RunResult:
        module = self.package(bot_name)
        start = {"has_payload_hash": isinstance(value, Mapping) and bool(value.get("payload_hash")),
                 "approved": value.get("approved") if isinstance(value, Mapping) else None}
        with self._thread_lock(bot_name, thread_id):
            return self._execute(bot_name, thread_id, Command(resume=value), "run_resume", start,
                                 module=module, resume=True)

    def get_state(self, bot_name: str, thread_id: str) -> dict[str, Any]:
        module = self.package(bot_name)
        app = module.build_graph(self._deps(module, None)).compile(checkpointer=self.checkpointer)
        return redact(dict(app.get_state(self._config(bot_name, thread_id)).values))

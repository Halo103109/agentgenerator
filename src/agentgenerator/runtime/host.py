"""Compile-to-Run 托管运行时：直接加载并运行编译器产出的 ``generated/<bot>/agent`` 代码包。

平台不另写 Spec 解释器——托管运行与独立剥离交付跑的是同一份生成代码，行为一致。
默认使用 MemorySaver 作为 checkpointer，支持人工节点 interrupt 后用 Command(resume=...) 恢复。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping

import httpx
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from agentgenerator.compiler.codegen import MANIFEST_NAME
from agentgenerator.compiler.runtime_lib.redact import redact, redact_text

__all__ = ["HostedRuntime", "RunResult", "TraceCollector", "RedactingFilter", "load_agent_package"]

TRACE_LOGGER = "agentgenerator.trace"


class RedactingFilter(logging.Filter):
    """日志脱敏过滤器：格式化后的消息统一过一遍 redact_text。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_text(record.getMessage())
        record.args = ()
        return True


_logger = logging.getLogger(TRACE_LOGGER)
if not any(isinstance(f, RedactingFilter) for f in _logger.filters):
    _logger.addFilter(RedactingFilter())


class TraceCollector:
    """收集一次运行的结构化链路事件（入库前再次脱敏），并写入 agentgenerator.trace 日志。"""

    def __init__(self, bot_name: str, thread_id: str, run_id: str):
        self.bot_name, self.thread_id, self.run_id = bot_name, thread_id, run_id
        self.events: list[dict[str, Any]] = []

    def __call__(self, event: Mapping[str, Any]) -> None:
        record = redact({**event, "bot": self.bot_name, "thread_id": self.thread_id, "run_id": self.run_id})
        self.events.append(record)
        _logger.info(json.dumps(record, ensure_ascii=False, default=str))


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

    @property
    def reply(self) -> str | None:
        return self.state.get("reply")

    def to_dict(self) -> dict[str, Any]:
        return {"bot_name": self.bot_name, "thread_id": self.thread_id, "run_id": self.run_id,
                "status": self.status, "reply": self.reply, "state": self.state, "interrupts": self.interrupts,
                "trace": self.trace, "elapsed_ms": self.elapsed_ms}


def load_agent_package(bot_dir: str | Path) -> ModuleType:
    """以唯一模块名加载 ``<bot_dir>/agent``（互不污染，重新编译后自动加载新代码）。"""
    agent_dir = Path(bot_dir) / "agent"
    init = agent_dir / "__init__.py"
    if not init.exists():
        raise FileNotFoundError(f"没有找到生成的代码包: {agent_dir}")
    manifest = Path(bot_dir) / MANIFEST_NAME
    fingerprint = manifest.read_bytes() if manifest.exists() else str(init.stat().st_mtime_ns).encode()
    digest = hashlib.sha256(str(agent_dir.resolve()).encode() + fingerprint).hexdigest()[:12]
    name = f"agbot_{Path(bot_dir).name}_{digest}"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[str(agent_dir)])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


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
    ):
        self.generated_root = Path(generated_root)
        self._llm = llm
        self._llm_factory = llm_factory
        self._owns_http = http_client is None
        self.http_client = http_client if http_client is not None else httpx.Client(timeout=10.0)
        self.secrets = dict(secrets or {})
        self.endpoints = dict(endpoints or {})
        self.checkpointer = checkpointer or MemorySaver()
        self.confirm_hook = confirm_hook

    # ---- 内部 -------------------------------------------------------------
    @property
    def llm(self) -> Any:
        if self._llm is None and self._llm_factory is not None:
            self._llm = self._llm_factory()
        return self._llm

    def package(self, bot_name: str) -> ModuleType:
        return load_agent_package(self.generated_root / bot_name)

    def _app(self, bot_name: str, collector: TraceCollector) -> Any:
        module = self.package(bot_name)
        deps = module.AgentDeps(
            llm=self.llm,
            checkpointer=self.checkpointer,
            http_client=self.http_client,
            secrets=self.secrets,
            endpoints=self.endpoints,
            confirm_hook=self.confirm_hook,
            tracer=collector,
        )
        return module.build_graph(deps).compile(checkpointer=self.checkpointer)

    @staticmethod
    def _config(bot_name: str, thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": f"{bot_name}:{thread_id}"}}

    def _execute(self, bot_name: str, thread_id: str, payload: Any, kind: str,
                 start_fields: Mapping[str, Any]) -> RunResult:
        run_id = uuid.uuid4().hex[:12]
        collector = TraceCollector(bot_name, thread_id, run_id)
        app = self._app(bot_name, collector)
        config = self._config(bot_name, thread_id)
        collector({"ts": round(time.time(), 3), "event": kind, **start_fields})
        started = time.perf_counter()
        try:
            app.invoke(payload, config)
        except Exception as exc:
            collector({"ts": round(time.time(), 3), "event": "run_error", "error": f"{type(exc).__name__}: {exc}"})
            raise
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        snapshot = app.get_state(config)
        interrupts = [i.value for i in getattr(snapshot, "interrupts", ())]
        status = "interrupted" if snapshot.next else "completed"
        collector({"ts": round(time.time(), 3), "event": "run_end", "status": status, "elapsed_ms": elapsed,
                   "pending_nodes": list(snapshot.next)})
        return RunResult(bot_name=bot_name, thread_id=thread_id, run_id=run_id, status=status,
                         state=redact(dict(snapshot.values)), interrupts=redact(interrupts),
                         trace=collector.events, elapsed_ms=elapsed)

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
        payload = {"user_input": user_input, **dict(inputs or {})}
        return self._execute(bot_name, thread_id, payload, "run_start",
                             {"user_input": user_input, "input_fields": sorted(payload)})

    def resume(self, bot_name: str, thread_id: str, value: Any) -> RunResult:
        return self._execute(bot_name, thread_id, Command(resume=value), "run_resume", {"resume": value})

    def get_state(self, bot_name: str, thread_id: str) -> dict[str, Any]:
        module = self.package(bot_name)
        app = module.build_graph(module.AgentDeps(llm=self.llm, checkpointer=self.checkpointer)).compile(
            checkpointer=self.checkpointer)
        return redact(dict(app.get_state(self._config(bot_name, thread_id)).values))

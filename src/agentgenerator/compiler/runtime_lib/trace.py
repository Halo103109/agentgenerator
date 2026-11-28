"""结构化链路追踪：节点进入/退出、路由决策、接口状态码、耗时。所有事件发出前先脱敏。"""
from __future__ import annotations

import time
from typing import Any, Callable

from langgraph.errors import GraphBubbleUp

from .redact import redact, redact_text

__all__ = ["emit", "traced"]


def emit(deps: Any, event: str, **fields: Any) -> None:
    """把一条追踪事件交给 deps.tracer（未配置时静默丢弃）。tracer 自身异常不影响业务。"""
    tracer = getattr(deps, "tracer", None)
    if tracer is None:
        return
    payload = {"ts": round(time.time(), 3), "event": event, **fields}
    try:
        tracer(redact(payload))
    except Exception:  # noqa: BLE001 - 追踪失败绝不能打断业务
        pass


def traced(node_id: str, execution_type: str, deps: Any, fn: Callable[[dict], dict]) -> Callable[[dict], dict]:
    """包装节点函数：记录进入/退出/中断/异常及耗时。"""

    def node(state: dict) -> dict:
        emit(deps, "node_enter", node=node_id, execution_type=execution_type)
        started = time.perf_counter()
        try:
            result = fn(state) or {}
        except GraphBubbleUp:  # interrupt() 等 LangGraph 控制流
            emit(deps, "node_interrupt", node=node_id, execution_type=execution_type,
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 2))
            raise
        except Exception as exc:
            emit(deps, "node_error", node=node_id, execution_type=execution_type,
                 error=redact_text(f"{type(exc).__name__}: {exc}"),
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 2))
            raise
        emit(deps, "node_exit", node=node_id, execution_type=execution_type,
             elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
             updated_fields=sorted(result))
        return result

    node.__name__ = node_id
    node.__qualname__ = node_id
    return node

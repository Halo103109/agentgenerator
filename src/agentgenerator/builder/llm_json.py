"""受控 LLM 调用：只接受 JSON 对象输出，任何异常都降级为 None（Builder 永远可以退回确定性规则）。"""
from __future__ import annotations

import json
import logging
from typing import Any

from agentgenerator.compiler.runtime_lib.nodes import _FENCE, _THINK, extract_json_object
from agentgenerator.compiler.runtime_lib.redact import redact_text

__all__ = ["invoke_json", "pick_object"]

_logger = logging.getLogger("agentgenerator.builder")


def _text(response: Any) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


_DECODER = json.JSONDecoder()


def _all_objects(text: str) -> list[dict]:
    """按出现顺序列出文本中所有可完整解析的 JSON 对象（代码块优先，raw_decode 逐个起点尝试）。"""
    text = _THINK.sub("", text or "")
    chunks = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    out: list[dict] = []
    for chunk in chunks:
        index = chunk.find("{")
        while index != -1:
            try:
                value, end = _DECODER.raw_decode(chunk, index)
            except ValueError:
                index = chunk.find("{", index + 1)
                continue
            if isinstance(value, dict):
                out.append(value)
            index = chunk.find("{", end)
    return out


def pick_object(text: str, expect_key: str | None) -> dict | None:
    """优先返回包含 ``expect_key`` 的第一个对象（模型常在结果前夹带示例对象），否则退回第一个对象。"""
    if expect_key:
        for obj in _all_objects(text):
            if expect_key in obj:
                return obj
    return extract_json_object(text)


def invoke_json(llm: Any, system: str, payload: Any, *, max_attempts: int = 2,
                expect_key: str | None = None) -> dict | None:
    """调用大模型并解析出 JSON 对象；失败时把错误反馈给模型重试一次，仍失败返回 None。"""
    if llm is None:
        return None
    human = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    messages: list[tuple[str, str]] = [("system", system), ("human", human)]
    for _ in range(max_attempts):
        try:
            raw = _text(llm.invoke(messages))
        except Exception as exc:  # noqa: BLE001 - 模型不可用时静默降级
            _logger.warning("builder LLM 调用失败：%s", redact_text(f"{type(exc).__name__}: {exc}")[:300])
            return None
        data = pick_object(raw, expect_key)
        if data is not None and (expect_key is None or expect_key in data):
            return data
        messages = [*messages, ("ai", raw), ("human", "上一条不是合法 JSON，请只输出一个 JSON 对象。")]
    return None

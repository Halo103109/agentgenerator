"""统一 LLM 工厂：所有调用走标准 OpenAI-compatible（LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）。

- DeepSeek：LLM_BASE_URL=https://api.deepseek.com/v1, LLM_MODEL=deepseek-flash
- 本地 Qwen 3.8 27B（vLLM / Ollama）：LLM_BASE_URL=http://127.0.0.1:8000/v1, LLM_MODEL=qwen3.8-27b
测试中可用 ``override_llm(MockChatModel(...))`` 注入 Mock LLM。

命令行连通性自检：``python -m agentgenerator.llm``（不会打印 API Key）。
"""
from __future__ import annotations

import sys
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Sequence

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from .config import Settings, get_settings

_override: BaseChatModel | None = None


def get_llm(settings: Settings | None = None, **overrides: Any) -> BaseChatModel:
    """返回 ChatOpenAI（或测试注入的 Mock）。"""
    if _override is not None:
        return _override
    from langchain_openai import ChatOpenAI

    s = settings or get_settings()
    params: dict[str, Any] = {
        "base_url": s.llm_base_url,
        "api_key": s.llm_api_key,
        "model": s.llm_model,
        "temperature": s.llm_temperature,
        "timeout": s.llm_timeout_s,
        "max_retries": s.llm_max_retries,
    }
    params.update(overrides)
    return ChatOpenAI(**params)


@contextmanager
def override_llm(llm: BaseChatModel) -> Iterator[BaseChatModel]:
    global _override
    previous, _override = _override, llm
    try:
        yield llm
    finally:
        _override = previous


class MockChatModel(BaseChatModel):
    """测试用 Mock LLM：handler(messages) -> 文本。兼容 LangChain 标准接口。"""

    handler: Callable[[Sequence[BaseMessage]], str]
    calls: list[list[BaseMessage]] = []

    @property
    def _llm_type(self) -> str:
        return "agentgenerator-mock"

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None,
                  **kwargs: Any) -> ChatResult:
        self.calls.append(list(messages))
        text = self.handler(messages)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])


def check_connectivity(settings: Settings | None = None) -> dict[str, Any]:
    """真实调用一次大模型，返回不含密钥的结果摘要。"""
    s = settings or get_settings()
    llm = get_llm(s)
    started = time.perf_counter()
    response = llm.invoke([("system", "你是连通性自检助手。"), ("human", "请只回复两个大写字母：OK")])
    return {
        "provider": s.llm_provider,
        "base_url": s.llm_base_url,
        "model": s.llm_model,
        "reply": str(response.content).strip()[:200],
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def main() -> int:
    s = get_settings()
    if not s.llm_configured():
        print("LLM 未配置：请在 .env 中设置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL", file=sys.stderr)
        return 2
    result = check_connectivity(s)
    for key, value in result.items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""统一配置：从环境变量 / .env 读取（LLM 一律走 OpenAI-compatible 三元组）。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM（DeepSeek / 本地 Qwen 等 OpenAI-compatible 服务，改 .env 即可切换）
    llm_provider: str = "openai_compatible"
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "deepseek-flash"
    llm_temperature: float = 0.0
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 2

    # 平台
    generated_dir: Path = Path("generated")
    spec_store_dir: Path = Path(".agentgenerator/specs")
    cpic_api_base_url: str = "http://127.0.0.1:8900"

    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_model and self.llm_api_key.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

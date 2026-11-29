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

    # M2 工作台
    workspace_db: Path = Path(".agentgenerator/workspace.db")
    """SQLite 工作区数据库（工作流快照 / 会话 / 开发待办 / 试调记录）。"""
    secret_vault_file: Path | None = None
    """托管凭证文件（权限 0600）；为空时放在工作区数据库同目录的 secrets.json。"""
    upstream_correction_threshold: float = 0.35
    """上游纠错率止损阈值：超过后提示降级为“上游仅作参考”。"""
    mock_cpic_autostart: bool = True
    """``python -m agentgenerator.api`` 时是否在后台顺带启动本地模拟太平洋后台（端口空闲时）。"""
    mock_cpic_port: int = 8900
    mock_cpic_token: SecretStr = SecretStr("cpic-demo-token")
    """本地模拟后台要求的演示令牌（为空则不鉴权）。仅用于本地演示，不是任何真实凭证。"""

    # 平台服务（python -m agentgenerator.api）：默认只监听本机回环
    api_host: str = "127.0.0.1"
    api_port: int = 8800
    api_token: SecretStr = SecretStr("")
    """非空时所有 /api/*（/api/health 除外）要求 ``Authorization: Bearer <token>``。"""

    # 出站安全边界
    outbound_allowed_hosts: str = "127.0.0.1,localhost"
    """平台允许访问的业务系统主机（逗号分隔）：OpenAPI 文档地址、能力 base_url、携带凭证的接口调用都必须命中。"""
    allow_write_methods: bool = False
    """M1/M2 只允许只读接口（GET / HEAD）；M3 写操作上线时再开启。"""
    secret_origins: dict[str, list[str]] = {}
    """凭证绑定的目标 origin，JSON：``{"CPIC_API_TOKEN": ["http://127.0.0.1:8900"]}``。
    为空时托管运行时从 endpoints 推导（有歧义则拒绝启动）。"""

    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_model and self.llm_api_key.get_secret_value())

    def allowed_hosts(self) -> frozenset[str]:
        from agentgenerator.netpolicy import parse_hosts
        return parse_hosts(self.outbound_allowed_hosts)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

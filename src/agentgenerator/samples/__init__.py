"""内置样例：打开工作台即可一键载入体验。

- ``cpic``：太平洋医疗险理赔试点（9 节点 / 17 条边，含进度查询、保单查询、医院校验三个只读接口），
  附带历史装配单作为 AI 预填的高把握来源；
- ``water``：值班水情样例（2 节点，接口 queryWaterLevel 在模拟后台中不存在，用来体验“技术缺口 → 开发待办”）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

__all__ = ["Sample", "SAMPLES", "SAMPLES_DIR", "CPIC_SCENARIOS_FILE", "load_sample_workflow", "load_sample_history",
           "build_sample_spec", "compile_sample"]

_DIR = Path(__file__).parent
SAMPLES_DIR = _DIR
CPIC_SCENARIOS_FILE = _DIR / "cpic_scenarios.yaml"   # CPIC scenarios.yaml v1 行为快照（复制到生成包 tests/ 下运行）


@dataclass(frozen=True)
class Sample:
    key: str
    title: str
    description: str
    workflow_file: str
    history_file: str | None = None
    credential_hint: str = ""
    test_params: dict[str, dict[str, Any]] = field(default_factory=dict)  # operationId -> 推荐测试参数

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "title": self.title, "description": self.description,
                "has_history": self.history_file is not None, "credential_hint": self.credential_hint}


SAMPLES: dict[str, Sample] = {
    "cpic": Sample(
        key="cpic",
        title="太平洋医疗险理赔试点",
        description="诉求接待 → 保单查询 → 有效期 / 等待期 / 医院 / 免赔额预审 → 人工确认；或理赔进度查询。"
                    "附带历史装配单，点“一键 AI 预填”即可把接口、参数映射、规则与提示词预填到位。",
        workflow_file="cpic_medical_claim_workflow.json",
        history_file="cpic_claim_assembly.yaml",
        credential_hint="本地模拟后台（随 python -m agentgenerator.api 自动启动在 8900 端口）默认演示令牌为 "
                        "cpic-demo-token，可用环境变量 MOCK_CPIC_TOKEN 修改。",
        test_params={
            "getPolicy": {"policy_no": "CPIC-2025-001"},
            "getClaim": {"claim_id": "CLM-2026-0001"},
            "checkHospital": {"name": "北京协和医院", "department": "普通部"},
        },
    ),
    "water": Sample(
        key="water",
        title="值班水情样例",
        description="核查实时水位 → 发布防洪预警。接口 queryWaterLevel 在模拟后台中不存在、预警节点上游未采纳，"
                    "适合体验“缺口清单 → 一键转开发待办”。",
        workflow_file="water_regime_workflow.json",
    ),
}


def load_sample_workflow(key: str) -> bytes:
    return (_DIR / SAMPLES[key].workflow_file).read_bytes()


def load_sample_history(key: str) -> dict[str, Any] | None:
    sample = SAMPLES[key]
    if sample.history_file is None:
        return None
    return yaml.safe_load((_DIR / sample.history_file).read_text(encoding="utf-8"))


def build_sample_spec(key: str, *, assembled: bool = True) -> Any:
    """离线构建样例 Spec（OpenAPI 取自内置模拟后台，不联网）。

    ``assembled=False`` 时不带历史装配单，即“导入初始 Spec 快照”（离线纠错率审计的基线）。
    """
    from agentgenerator.importer import import_workflow_json
    from agentgenerator.ir_to_spec import ir_to_spec
    from agentgenerator.mock_cpic.app import create_app
    from agentgenerator.openapi_client import parse_openapi

    sample = SAMPLES[key]
    ir = import_workflow_json(_DIR / sample.workflow_file)
    history = load_sample_history(key) if assembled else None
    docs = {"cpic_core": parse_openapi(create_app().openapi())} if key == "cpic" and history else None
    return ir_to_spec(ir, history, openapi_docs=docs)


def compile_sample(key: str, output_root: str | Path) -> Any:
    """把装配完成的样例编译到 ``output_root``，返回 CompileResult。"""
    from agentgenerator.compiler import compile_spec

    return compile_spec(build_sample_spec(key), output_root)

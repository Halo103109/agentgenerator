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

__all__ = ["Sample", "SAMPLES", "load_sample_workflow", "load_sample_history"]

_DIR = Path(__file__).parent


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

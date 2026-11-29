"""AI 自动预填 + 对话式 Builder Agent（规则优先，受控大模型兜底，只产出类型化补丁）。"""
from .chat import HELP_TEXT, ChatPlan, contains_secret, plan_chat, resolve_node, summarize_gaps
from .prefill import (
    PROVENANCE_LABELS,
    PrefillContext,
    capability_base_url,
    generate_prefill,
    ordered,
    slot_rank,
    suggest_capability_id,
)

__all__ = [
    "ChatPlan", "plan_chat", "resolve_node", "summarize_gaps", "contains_secret", "HELP_TEXT",
    "PrefillContext", "generate_prefill", "ordered", "slot_rank", "capability_base_url", "suggest_capability_id",
    "PROVENANCE_LABELS",
]

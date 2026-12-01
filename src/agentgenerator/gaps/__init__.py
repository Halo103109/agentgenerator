"""确定性缺口检查引擎。"""
from .engine import (
    DRAFT_PROMPT_MARK,
    compute_gaps,
    latest_verification,
    verification_state,
)

__all__ = ["compute_gaps", "latest_verification", "verification_state", "DRAFT_PROMPT_MARK"]

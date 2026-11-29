"""确定性缺口检查引擎 + 上游纠错率。"""
from .engine import (
    DEFAULT_CORRECTION_THRESHOLD,
    DRAFT_PROMPT_MARK,
    compute_gaps,
    correction_rate,
    latest_verification,
    verification_state,
)

__all__ = ["compute_gaps", "correction_rate", "latest_verification", "verification_state",
           "DEFAULT_CORRECTION_THRESHOLD", "DRAFT_PROMPT_MARK"]

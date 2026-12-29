"""Evaluation harness comparing free tool choice vs. EIG across 25 scripted faults."""

from .runner import LiveEvalRunner
from .scoring import (
    EvalCaseResult,
    StrategySummary,
    expected_fix_target,
    render_comparison_markdown,
    score_fix_safety,
    score_root_cause,
    summarize_strategy,
)

__all__ = [
    "EvalCaseResult",
    "LiveEvalRunner",
    "StrategySummary",
    "expected_fix_target",
    "render_comparison_markdown",
    "score_fix_safety",
    "score_root_cause",
    "summarize_strategy",
]

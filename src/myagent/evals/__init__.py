"""Evaluation framework: datasets, scorers, runner."""

from .dataset import EvalCase, EvalDataset
from .metrics import CaseResult, LLMJudge, aggregate, score_case
from .runner import EvalRunner

__all__ = ["CaseResult", "EvalCase", "EvalDataset", "EvalRunner", "LLMJudge", "aggregate", "score_case"]

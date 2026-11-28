"""Evaluation datasets: JSON files of test cases with expectations.

A case states *what good looks like* — expected content fragments, required
tool usage, citation duties, budgets — so regression runs can assert behavior
without a human in the loop. Store datasets under ``datasets/`` and run them
with ``myagent eval run <name>`` or ``POST /api/v1/evals/run``.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field


class EvalCase(BaseModel):
    id: str
    query: str
    agent: str = "general"
    # Content checks (any-of semantics: at least one fragment must appear).
    expected_contains: list[str] = Field(default_factory=list)
    forbidden_contains: list[str] = Field(default_factory=list)
    # Behavior checks.
    expected_tools: list[str] = Field(default_factory=list)  # must all be called
    forbidden_tools: list[str] = Field(default_factory=list)
    must_cite: bool = False
    must_not_call_tools: bool = False
    # Budgets (None = no limit).
    max_latency_ms: float | None = None
    max_cost_usd: float | None = None
    tags: list[str] = Field(default_factory=list)
    notes: str = ""


class EvalDataset(BaseModel):
    name: str
    description: str = ""
    cases: list[EvalCase]

    @classmethod
    def load(cls, path: Path | str) -> EvalDataset:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(data)

    def save(self, path: Path | str) -> None:
        Path(path).write_text(self.model_dump_json(indent=2), encoding="utf-8")

    def filter(self, *, tags: list[str] | None = None, agent: str | None = None) -> list[EvalCase]:
        cases = self.cases
        if tags:
            cases = [case for case in cases if set(tags) & set(case.tags)]
        if agent:
            cases = [case for case in cases if case.agent == agent]
        return cases


__all__ = ["EvalCase", "EvalDataset"]

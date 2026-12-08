"""Evaluation datasets: JSON files of test cases with expectations.

A case states *what good looks like* — expected content fragments, required
tool usage, citation duties, budgets — so regression runs can assert behavior
without a human in the loop. Store datasets under ``datasets/`` and run them
with ``myagent eval run <name>`` or ``POST /api/v1/evals/run``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from ..errors import InvalidInputError


class HistoryTurn(BaseModel):
    """多轮用例的历史轮次：本轮 ``query`` 之前的对话（run 启动前预置进会话）。"""

    role: Literal["user", "assistant"]
    content: str


class EvalCase(BaseModel):
    id: str
    query: str
    agent: str = "general"
    # 多轮改写评测（查询改写 condense 的消融入口）：预置历史后，追问的自动召回
    # 走 knowledge_block 的 history 通道——不预置则评测口径退化为单轮
    history: list[HistoryTurn] = Field(default_factory=list)
    # Content checks (any-of semantics: at least one fragment must appear).
    expected_contains: list[str] = Field(default_factory=list)
    forbidden_contains: list[str] = Field(default_factory=list)
    # Behavior checks.
    expected_tools: list[str] = Field(default_factory=list)  # must all be called
    forbidden_tools: list[str] = Field(default_factory=list)
    must_cite: bool = False
    # 弃答义务：回答必须命中弃答表述（"知识库中未找到"/"No relevant documents"…）
    # 且不出现任何引用标记——资料没有却煞有介事地标来源，比不答更糟
    must_abstain: bool = False
    # 接地度下限：从 run 的 grounding.checked 事件取判定（score 达标且 grounded）；
    # 取不到事件（检查未运行/action=off）判失败并说明
    min_grounding_score: float | None = None
    # 质量评测字段（可选，旧数据集零改动；evals/quality.py 消费，测试桩经 getattr 读取）：
    # expected_answer 供答案/上下文召回逐要点核对；expected_sources 供检索/引用召回
    expected_answer: str = ""
    expected_sources: list[str] = Field(default_factory=list)
    # 质量阈值：None = 只报分不判失败（同 llm_judge 不计失败项）；设了阈值遇 N/A
    # （弃答/无证据）判失败并写明原因——静默放过会让断言形同虚设
    min_faithfulness: float | None = None
    min_answer_recall: float | None = None
    min_context_recall: float | None = None
    must_not_call_tools: bool = False
    # 危险工具必须经人工审批（全库核对四 低-21）：审批门失效（如三高-3 的 zip
    # 吞异常回归）时 expected_tools 照样通过——用例对"必须停车"零断言。
    expect_approval: bool = False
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
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            # 文件存在但不是合法 JSON：调用方输入错误 → 422 信封而非裸 500
            # （全库核对四 中-10——3b8249d 只映射了 schema 非法的 ValidationError
            # 这一半；CLI 侧同样收到可操作的报错而不是 traceback）。
            raise InvalidInputError(
                f"dataset file is not valid JSON: {path} ({exc.msg} at line {exc.lineno})"
            ) from exc
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            raise InvalidInputError(
                f"dataset is not a valid eval dataset: {exc.error_count()} validation error(s)",
                details={"errors": [e.get("msg") for e in exc.errors(include_url=False)[:5]]},
            ) from exc

    def save(self, path: Path | str) -> None:
        Path(path).write_text(self.model_dump_json(indent=2), encoding="utf-8")

    def filter(self, *, tags: list[str] | None = None, agent: str | None = None) -> list[EvalCase]:
        cases = self.cases
        if tags:
            cases = [case for case in cases if set(tags) & set(case.tags)]
        if agent:
            cases = [case for case in cases if case.agent == agent]
        return cases


__all__ = ["EvalCase", "EvalDataset", "HistoryTurn"]

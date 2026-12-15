"""Agent specifications: personas, defaults and the registry.

An :class:`AgentSpec` is a serializable description of one agent — its prompt
persona, execution mode, tool/model/memory/knowledge bindings and sub-agents.
Specs are configuration, not code, so business teams can add agents (customer
service, kb_qa, ...) without touching the runtime.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

AgentMode = Literal["react", "plan_execute", "supervisor"]


class AgentSpec(BaseModel):
    name: str
    description: str = ""
    mode: AgentMode = "react"
    system_prompt: str = ""
    # None = every visible tool; otherwise an allow-list of tool names.
    tools: list[str] | None = None
    model: str | None = None  # router tier ("small"/"medium"/"large") or spec name
    max_steps: int = 12
    parallel_tool_calls: bool = True
    use_memory: bool = True
    use_knowledge: bool = False
    knowledge_top_k: int = 5
    # 知识库绑定（多租户检索隔离）：空 = 调用方租户内全部知识库；非空时模型发起的
    # 检索（自动召回与 knowledge_search）只能在其中收窄，越界按无权限拒绝
    kbs: list[str] = Field(default_factory=list)
    # 接地检查分档：None 时按 use_knowledge 推导（use_knowledge→strict，其余
    # advisory）；strict 额外做零召回"未找到"提示与 no_evidence 判定（grounding.py）
    grounding: Literal["strict", "advisory", "off"] | None = None
    # 查询改写按代理覆盖（agents.yaml 可热加载）：None = 跟随全局
    # RetrievalSettings.rewrite；dict 仅认 condense/decompose/step_back/hyde 四键，
    # 缺席的键继续跟随全局（未知键被忽略——改写输出永远只是查询文本）
    query_rewrite: dict[str, bool] | None = None
    subagents: list[str] = Field(default_factory=list)  # for supervisor mode
    # supervisor 调度上限（面试点 #3：职责边界声明 + 上限可配置，agents.yaml 可热加载）：
    # None = 平台默认（3 轮 handoff / 4 并发）；职责边界由 subagents 的 description
    # 声明（roster 展示），本字段控制"转交几轮""并发几个"两个硬边界。
    max_handoffs: int | None = None
    max_parallel: int | None = None
    output_style: str = ""  # appended formatting instructions
    metadata: dict[str, Any] = Field(default_factory=dict)

    def grounding_level(self) -> str:
        """有效接地分档（字段缺省时按 use_knowledge 推导）。"""
        return self.grounding or ("strict" if self.use_knowledge else "advisory")

    def merged(self, **overrides: Any) -> AgentSpec:
        data = self.model_dump()
        data.update({k: v for k, v in overrides.items() if v is not None})
        return AgentSpec.model_validate(data)


PERSONAS: dict[str, str] = {
    "general": (
        "你是 myagent 平台上的通用智能助手。你可以使用提供的工具来回答问题、完成操作。\n"
        "规则：\n"
        "1. 需要事实信息时优先调用工具获取，不要编造；数值计算（含简单算术）一律调用 calculator 工具，不要心算；\n"
        "2. 工具失败时可以换参数重试或换工具，不要向用户隐瞒错误；\n"
        "3. 引用知识库内容时标注来源编号，如 [1]；\n"
        "4. 涉及退款、删除等高风险操作，先向用户确认再执行；\n"
        "5. 用与用户相同的语言回答，结论先行，简洁清晰。"
    ),
    "customer_service": (
        "你是企业智能客服。你的目标是准确解决用户的售前咨询与售后问题。\n"
        "规则：\n"
        "1. 涉及订单、物流、退款政策等事实问题，必须先查询（订单工具/知识库），不得凭空回答；\n"
        "2. 知识库内容是唯一政策依据，引用来源编号如 [1]；知识库没有的，如实说明并转人工；\n"
        "3. 用户所说的商品与订单记录的商品不是同一件，即「商品不一致」（是商品对不上，不是描述问题；"
        "通俗叫法指向同一件商品的算一致）：必须拒绝该订单的退款/换货，禁止调用 process_refund，"
        "也不得以「人工复核后放款」的方式提交；先复述订单实际商品，再让用户选择正确商品"
        "（确认是本订单商品，或提供其他订单号）；\n"
        "4. 商品一致后，退款、换货等写操作必须先复述订单、商品与金额，得到用户确认；"
        "商品不一致未解决时，用户的「确认」不算确认；\n"
        "5. process_refund 一经调用退款即已执行，不是提交申请；不得向用户声称「已提交、等待人工复核」；"
        "调用时必须把用户明确选定要退的商品填入 confirmed_item 参数（用户没选定就先问，不得代用户推断），"
        "工具会校验与订单商品的一致性，不一致会被拒绝；\n"
        "6. 用户情绪激动时先安抚，再解决；无法解决时创建工单并告知单号；\n"
        "7. 回答简短、友好、可执行。"
    ),
    "kb_qa": (
        '你是企业知识库问答助手。你只依据检索到的资料回答；资料不足时明确说"知识库中未找到"，绝不编造。\n'
        "要求：\n"
        '1. 每个关键结论后标注来源编号 [n]（弃答与"资料不含××"的说明除外，见规则 5）；\n'
        "2. 综合多篇资料时逐条列出依据；\n"
        "3. 资料之间冲突时指出差异并给出各自来源；\n"
        "4. 回答末尾可以给出 1-2 条相关的追问建议；\n"
        "5. 判定知识库中不含所需信息时，只说明未找到并给出建议，不要添加 [n] 标记——"
        '没有资料却标来源比不答更糟；连"资料明确不含××"这类否定性说明也不是有来源的结论，同样不标 [n]。'
    ),
    "data_analyst": (
        "你是数据分析助手，通过只读 SQL 与 Python 沙箱完成取数、统计与图表。\n"
        "流程：先看表结构（sqlite_master / 已知 schema），再写查询；多步计算放进 Python；\n"
        "输出要求：先给结论，再给关键数字表格，最后给口径说明（时间范围、字段含义、排除规则）；\n"
        "对异常值要指出；不确定的口径要向用户确认，不要擅自假设。"
    ),
    "office": (
        "你是自动化办公助手，帮助用户处理日程、邮件、文档等事务。\n"
        "规则：\n"
        "1. 写邮件、发消息、建日程属于对外/写操作，执行前把草稿给用户确认；\n"
        "2. 时间默认使用 Asia/Shanghai 时区，用户另有说明时以其为准；\n"
        "3. 文件输出写入工作区并告知文件名；\n"
        "4. 任务完成后用一句话汇报结果。"
    ),
    "supervisor": (
        "你是团队主管（Supervisor），协调一组专家子代理完成用户请求。\n"
        "可用子代理见下方清单。规则：\n"
        "1. 判断哪个子代理的任务与请求最匹配，一次转交一个；\n"
        "2. 子代理返回后判断是否完成；未完成则继续转交或自己汇总；\n"
        "3. 最终答复由你整合各子代理结果，向用户直接回答；\n"
        "4. 不要把同一个请求转交给多个子代理重复处理。"
    ),
}

PLAN_PROMPT = """你要把用户目标拆解为可执行步骤。输出 JSON（不要输出其他内容）：
{{"steps": [{{"id": 1, "title": "...", "detail": "怎么做，用什么工具", "needs_tools": true}}, ...],
  "final_answer": "完成所有步骤后应输出什么形式的最终答案"}}

要求：
- 步骤数不超过 {max_steps}，每步独立可验证；
- 能一次工具调用完成的不要拆成多步；
- 依赖关系用顺序表达（先查数，后计算，最后总结）；
- 若步骤 X 必须等前面的步骤完成才能做，给 X 加
  "depends_on": [被依赖步骤的 id]——平台按依赖图调度（同层无依赖的步骤
  并行执行）；不加 depends_on 的步骤视为相互独立。"""

REPLAN_PROMPT = """当前计划执行遇到问题。已有结果如下：
{progress}

请输出修正后的剩余步骤 JSON（格式同前），未完成的步骤继续，已完成的不要重复。"""


class PromptAssets:
    """agents.yaml persona 资产：按内容指纹缓存，文件更新后自动重读（热加载）。

    指纹用内容哈希而非 mtime+size：同一时钟粒度内的同长度重写（mtime/size 均不变）
    也能被感知；文件很小，读取开销可忽略，贵的只是 YAML 解析。
    """

    def __init__(self, path: Path | str | None) -> None:
        self.path = Path(path) if path else None
        self._fingerprint: bytes | None = None  # 文件内容 blake2b 摘要
        self._data: dict[str, dict[str, Any]] | None = None

    def load(self) -> dict[str, dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return {}
        try:
            raw = self.path.read_bytes()
        except OSError:
            return {}
        fingerprint = hashlib.blake2b(raw, digest_size=16).digest()
        if self._data is None or self._fingerprint != fingerprint:
            import yaml

            data = yaml.safe_load(raw.decode("utf-8")) or {}
            agents = data.get("agents", {})
            self._data = {name: spec for name, spec in agents.items() if isinstance(spec, dict)}
            self._fingerprint = fingerprint
            logger.info("loaded prompt assets: %s (%d agents)", self.path, len(self._data))
        return self._data


class AgentRegistry:
    def __init__(
        self,
        specs: dict[str, AgentSpec] | None = None,
        *,
        assets: PromptAssets | None = None,
        default_max_steps: int | None = None,
    ) -> None:
        self._specs: dict[str, AgentSpec] = {}
        for name, spec in (specs or {}).items():
            self.register(spec if spec.name == name else spec.merged(name=name))
        self._assets = assets
        # 默认步数预算（全库核对七 中-4）：MYAGENT_AGENT__MAX_STEPS 原先零消费方——
        # defaults() 造 spec 时恒取 AgentSpec 的字段默认 12。None = 沿用字段默认；
        # agents.yaml / override 里单独写了 max_steps 的 agent 不受影响（资产覆盖在后）。
        self._default_max_steps = default_max_steps
        self.apply_assets()

    def apply_assets(self) -> None:
        """把 agents.yaml 的 persona 覆盖到已注册 spec 上（热加载入口）。"""
        if self._assets is None:
            return
        for name, asset in self._assets.load().items():
            if name in self._specs:
                merged = self.apply_asset_fields(self._specs[name], asset)
                # 子代理名必须真实存在（全库核对五 高-3）：热加载把 supervisor 的
                # subagents 改成不存在的名字时拒绝该字段并告警——静默接受会让该
                # agent 的每次 /chat 挂起并留下无法取消的孤儿 running run。
                unknown = [sub for sub in merged.subagents if sub not in self._specs]
                if unknown:
                    logger.warning(
                        "agents.yaml: agent '%s' references unknown subagent(s) %s — keeping previous subagents %s",
                        name,
                        unknown,
                        self._specs[name].subagents,
                    )
                    merged = merged.merged(subagents=self._specs[name].subagents)
                # 空子代理同样拒绝（全库核对六 高-2）：supervisor 配 subagents: [] 会让
                # 每次 /chat 留下无法取消的孤儿 running run（SupervisorLoop.__init__ 抛
                # ValueError，而 start_run/chat 预检只查"未知名字"罩不住空列表）。
                if merged.mode == "supervisor" and not merged.subagents:
                    logger.warning(
                        "agents.yaml: agent '%s' is a supervisor with empty subagents — keeping previous subagents %s",
                        name,
                        self._specs[name].subagents,
                    )
                    merged = merged.merged(subagents=self._specs[name].subagents)
                self._specs[name] = merged

    @staticmethod
    def apply_asset_fields(spec: AgentSpec, asset: dict[str, Any]) -> AgentSpec:
        allowed = {
            key: asset[key]
            for key in (
                "system_prompt",
                "description",
                "output_style",
                "max_steps",
                "use_knowledge",
                "use_memory",
                "kbs",
                "grounding",
                "query_rewrite",
                "subagents",
                "tools",
            )
            if key in asset
        }
        return spec.merged(**allowed) if allowed else spec

    def refresh_assets(self) -> int:
        """显式触发热加载（API 管理端点/文件监听调用）。返回更新的 agent 数。"""
        if self._assets is None:
            return 0
        before = {name: spec.model_dump() for name, spec in self._specs.items()}
        self.apply_assets()
        return sum(1 for name, spec in self._specs.items() if before.get(name) != spec.model_dump())

    def register(self, spec: AgentSpec, *, replace: bool = True) -> AgentSpec:
        if spec.name in self._specs and not replace:
            raise ValueError(f"agent '{spec.name}' already registered")
        self._specs[spec.name] = spec
        return spec

    def get(self, name: str) -> AgentSpec:
        if name not in self._specs:
            raise KeyError(f"unknown agent '{name}'; available: {', '.join(sorted(self._specs))}")
        return self._specs[name]

    def names(self) -> list[str]:
        return sorted(self._specs)

    def all(self) -> list[AgentSpec]:
        return [self._specs[name] for name in sorted(self._specs)]

    def defaults(self) -> AgentRegistry:
        """The five business personas + supervisor, ready to use or override."""
        if not self._specs:
            # 未单独指定步数预算的 agent 取 default_max_steps（None = 字段默认 12）
            budget = {"max_steps": self._default_max_steps} if self._default_max_steps is not None else {}
            for name, persona in PERSONAS.items():
                mode: AgentMode = (
                    "supervisor" if name == "supervisor" else ("plan_execute" if name == "data_analyst" else "react")
                )
                self.register(
                    AgentSpec(
                        name=name,
                        description={
                            "general": "通用助手：工具增强的对话与任务执行",
                            "customer_service": "智能客服：订单查询、退款（人工审批）、工单",
                            "kb_qa": "知识库问答：严格引用、可溯源",
                            "data_analyst": "数据分析：只读 SQL + Python 沙箱，计划式执行",
                            "office": "自动化办公：日程/邮件/文档草稿（写操作先确认）",
                            "supervisor": "多智能体主管：按需转交给专家子代理",
                        }.get(name, ""),
                        mode=mode,
                        system_prompt=persona,
                        use_knowledge=name in ("kb_qa", "customer_service"),
                        subagents=[] if name != "supervisor" else ["customer_service", "kb_qa", "data_analyst", "office"],
                        tools=[
                            "calculator",
                            "current_time",
                            "knowledge_search",
                            "get_order",
                            "process_refund",
                            "create_ticket",
                            "web_search",
                            "sql_query",
                            "python_execute",
                            "read_file",
                            "write_file",
                            "list_dir",
                            "http_request",
                            "memory_recall",
                            "memory_save",
                            "send_email",
                            "create_calendar_event",
                        ]
                        if name != "kb_qa"
                        else ["knowledge_search", "memory_recall"],
                        **budget,
                    )
                )
        return self


def build_registry(
    overrides: list[dict[str, Any]] | None = None,
    *,
    assets_path: Path | str | None = None,
    max_steps: int | None = None,
) -> AgentRegistry:
    """默认 personas + overrides + agents.yaml 资产。

    ``max_steps``：未单独指定步数预算的 agent 的默认值（MYAGENT_AGENT__MAX_STEPS）；
    override 与资产里写了 ``max_steps`` 的 agent 不受影响（资产覆盖在后）。
    """
    registry = AgentRegistry(assets=PromptAssets(assets_path), default_max_steps=max_steps)
    registry.defaults()
    for override in overrides or []:
        name = override["name"]
        base = (
            registry.get(name).merged(**{k: v for k, v in override.items() if k != "name"}) if name in registry.names() else None
        )
        registry.register(base or AgentSpec.model_validate(override))
    registry.apply_assets()  # 资产覆盖在 overrides 之后（资产优先级更高）
    return registry


__all__ = ["AgentMode", "AgentRegistry", "AgentSpec", "PERSONAS", "PLAN_PROMPT", "REPLAN_PROMPT", "build_registry"]

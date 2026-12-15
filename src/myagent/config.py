"""Application configuration (12-factor: environment variables + ``.env``).

Nested settings map to env vars with the ``MYAGENT_`` prefix and ``__`` as the
delimiter, e.g. ``MYAGENT_LLM__API_KEY`` or ``MYAGENT_ROUTING__POLICY=cost``.
"""

from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .core.llm.pricing import Pricing

logger = logging.getLogger(__name__)

Tier = Literal["small", "medium", "large"]

# Environment variables checked (in order) when no API key is configured
# explicitly, so `OPENAI_API_KEY=... myagent serve` works in shells. Each
# fallback key is paired with its vendor's canonical endpoint: picking up a
# vendor key must not silently send it to a *different* vendor's base_url
# (审计 P1-6：否则 OPENAI_API_KEY 会被发往默认的智谱端点).
_KEY_FALLBACKS: dict[str, str | None] = {
    "MYAGENT_LLM__API_KEY": None,  # explicit platform config: keep base_url as-is
    "OPENAI_API_KEY": "https://api.openai.com/v1",
    "DEEPSEEK_API_KEY": "https://api.deepseek.com",
    "ZHIPUAI_API_KEY": "https://open.bigmodel.cn/api/paas/v4",
    "GLM_API_KEY": "https://open.bigmodel.cn/api/paas/v4",
    "DASHSCOPE_API_KEY": "https://dashscope.aliyuncs.com/compatible-mode/v1",
}
_DEV_ADMIN_KEY = "change-me-admin-key"
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _is_dev_key(key: str) -> bool:
    """开发/默认凭据：随机 dev key，或源码/.env.example 里可读到的固定弱值。"""
    return key.startswith("dev-") or key == _DEV_ADMIN_KEY


def _default_admin_key() -> str:
    """零配置开发模式的 admin key：每进程随机生成（审计 P1-1）。

    固定值（源码/.env.example 里可读到）配 0.0.0.0 监听 = 任何读过仓库的人
    都是 admin。随机 key 启动时由 `myagent serve` 打印到 stdout；生产必须显式
    配置 MYAGENT_AUTH__API_KEYS（校验见 Settings._validate）。
    """
    return "dev-" + secrets.token_urlsafe(18)


class ModelSpec(BaseModel):
    """One callable chat model behind an OpenAI-compatible endpoint."""

    name: str = "default"
    model: str
    provider: str = "openai"  # label for logs/metrics, e.g. deepseek, zhipu, openai
    api_key: str | None = None
    base_url: str | None = None
    tier: Tier = "medium"
    capabilities: set[str] = Field(default_factory=lambda: {"tools"})
    context_window: int = 128_000
    max_output_tokens: int = 4096
    pricing: Pricing | None = None
    params: dict[str, Any] = Field(default_factory=dict)  # temperature, top_p, extra_body...
    timeout: float | None = None
    stream_idle_timeout: float | None = 120.0  # None 关闭流式 idle 超时
    max_retries: int | None = None
    stream_usage: bool | None = None
    fallbacks: list[str] = Field(default_factory=list)


class LLMSettings(BaseModel):
    api_key: str = ""
    base_url: str = "https://open.bigmodel.cn/api/paas/v4"
    model: str = "glm-4-flash"
    tier: Tier = "medium"
    temperature: float = 0.3
    max_tokens: int = 4096
    timeout: float = 120.0
    stream_idle_timeout: float | None = 120.0  # 流式相邻 chunk 间的最大等待；None 关闭
    max_retries: int = 2
    stream_usage: bool = True
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _fallback_key(self) -> LLMSettings:
        if not self.api_key:
            for var, vendor_url in _KEY_FALLBACKS.items():
                value = os.environ.get(var, "").strip()
                if value:
                    self.api_key = value
                    # 仅当用户未显式配置 base_url 时才切到该 key 的厂商端点；
                    # 显式配置过的 base_url 永远尊重用户选择。
                    if vendor_url and "base_url" not in self.model_fields_set:
                        self.base_url = vendor_url
                    break
        return self


class RoutingSettings(BaseModel):
    policy: Literal["static", "complexity", "cost", "quality"] = "static"
    default_model: str | None = None
    small_model: str | None = None
    medium_model: str | None = None
    large_model: str | None = None
    fallbacks: dict[str, list[str]] = Field(default_factory=dict)
    # Complexity heuristics (policy="complexity").
    medium_input_tokens: int = 6_000
    large_input_tokens: int = 24_000
    reasoning_keywords: list[str] = Field(
        default_factory=lambda: [
            "一步步",
            "推导",
            "证明",
            "深入分析",
            "对比.*方案",
            "step by step",
            "prove",
            "derive",
        ]
    )


class EmbeddingSettings(BaseModel):
    provider: Literal["auto", "openai", "fastembed"] = "auto"
    model: str = "text-embedding-3-small"
    api_key: str | None = None
    base_url: str | None = None
    batch_size: int = 64
    cache_size: int = 10_000


class VectorStoreSettings(BaseModel):
    backend: Literal["sqlite", "qdrant"] = "sqlite"
    path: str | None = None  # qdrant: :memory: / 本地路径 / http://host:6333


class OCRSettings(BaseModel):
    """扫描版 PDF 的 OCR 回退（PP-OCRv6 small ONNX，无 paddle 运行时）。

    enabled="auto"：pypdf 提取文本少于 min_text_chars 时视为扫描件并走 OCR；
    "off"：完全禁用；"always"：PDF 一律 OCR（不推荐，慢且丢失原生文本层质量）。
    """

    enabled: Literal["auto", "always", "off"] = "auto"
    model_tier: Literal["tiny", "small", "medium"] = "small"
    min_text_chars: int = 30
    dpi: int = 200
    max_pages: int = 50
    deskew: bool = True  # 扫描件倾斜校正（二阶矩主轴估计角度，>15° 不校正）
    model_dir: Path | None = None  # 默认 <data_dir>/models/ppocrv6


class RewriteSettings(BaseModel):
    """查询改写开关（对照 INexusRAG 的 plan_question，框架搬默认值不搬）。

    condense：追问结合对话历史改写成独立问题（指代消解，多轮会话价值最大）；
    decompose：复合问题拆成可独立检索的子问题；step_back：细节问题退一步抽象；
    hyde：生成假想文档片段做纯向量检索。默认全关——参照实现的 LLM 规划通道
    自述"两次消融结果可能全是方差"且无实测数据，本项目用 evals 消融决定开启。
    失败契约：规划调用任何失败（超时/乱输出/无模型）→ 只查原问题，检索不因改写失败。
    """

    condense: bool = False
    decompose: bool = False
    step_back: bool = False
    hyde: bool = False
    max_sub_queries: int = Field(default=3, ge=1, le=5)
    max_history_turns: int = Field(default=3, ge=0, le=10)  # 参与规划的最近对话轮数
    timeout: float = Field(default=8.0, gt=0)  # 规划调用超时；超时回落原查询
    tier: str = "small"  # 规划用模型档位（RouterSettings tier；回答用主模型）
    cache_size: int = Field(default=256, ge=0)  # 规划结果 LRU；0 = 关闭


class RetrievalSettings(BaseModel):
    """混合检索的融合与召回参数（默认值即历史硬编码值，行为不变）。

    fusion="rrf"：Reciprocal Rank Fusion，只看名次不看分差（rrf_k 越大各名次差距越小）；
    fusion="weighted"：逐路最大值归一化的加权求和——信任各路分数的相对大小时用，
    词法/向量分数量纲不同场景下 rrf 更稳。权重全为 0 时融合退化为单纯并集去重。
    """

    fusion: Literal["rrf", "weighted"] = "rrf"
    # rules：编号型查询（含字母+数字的词元、或 ≥6 位连续数字）只走词法腿——这类
    # 查询的语义向量不可靠，等权 RRF 下精确命中的块会被只共享常见词、但两腿都在
    # 场的兄弟块反超；off：恒两路融合（历史行为）。
    router: Literal["rules", "off"] = "rules"
    rrf_k: float = Field(default=60.0, gt=0)
    vector_weight: float = Field(default=1.0, ge=0)
    lexical_weight: float = Field(default=1.0, ge=0)
    candidate_k: int = Field(default=30, ge=1)  # 每路召回进入融合的候选数
    bm25_k1: float = Field(default=1.5, ge=0)
    bm25_b: float = Field(default=0.75, ge=0, le=1)
    # 相关度质量门：0 = 关闭（历史行为）。>0 时按 rerank_score（重排过）否则
    # vector_score 过滤低相关命中；词法路由命中（无向量分）不受过滤。
    min_score: float = Field(default=0.0, ge=0)
    # 查询改写（自动召回多通道检索）：默认全关，见 RewriteSettings
    rewrite: RewriteSettings = Field(default_factory=RewriteSettings)
    # 知识库级 ACL（面试点 #8）：首次入库者成为属主 + 授权名单（租户隔离之上
    # 的收窄，fail-closed——不可见 KB 不进合并检索视图）。False = 租户共享语义
    # （零配置行为不变）。
    acl_enabled: bool = False


class RerankSettings(BaseModel):
    enabled: bool = False
    # llm：清单式重排（走 chat 模型，零额外依赖）；cross_encoder：本地
    # sentence-transformers 交叉编码器（需 pip install -e ".[rerank]"，torch 体积大）
    provider: Literal["llm", "cross_encoder"] = "llm"
    # 进入重排的融合候选上限（检索池 = max(请求 top_k, max_candidates)）；top_n 是
    # 重排后保留数上限（None = 跟随请求 top_k）——两者与请求 top_k 解耦：重排器
    # 要看足够多的候选才有排序价值，原先检索池恒 max(top_k, 8)，top_k=5 时重排器
    # 只见 8 个候选且 top_n 从未生效（死配置）。
    max_candidates: int = Field(default=20, ge=2)
    top_n: int | None = Field(default=None, ge=1)
    # cross_encoder 专用：中英双语、CPU 友好（v2-m3 精度更高、约 2.3GB 权重）
    model: str = "BAAI/bge-reranker-base"
    max_length: int = Field(default=512, ge=32)
    batch_size: int = Field(default=16, ge=1)
    cache_dir: Path | None = None  # 默认 <data_dir>/models/reranker（HF hub 缓存布局）


class MemorySettings(BaseModel):
    enabled: bool = True
    auto_extract: bool = True
    recall_top_k: int = 5
    recall_threshold: float = 0.55
    merge_threshold: float = 0.9
    # 记忆抽取使用的模型档位（全库核对七 中-4：原先零消费方，抽取恒走 small 档）
    extract_tier: Tier = "small"
    extract_min_importance: float = 0.4
    summarize: bool = True


class ContextSettings(BaseModel):
    max_input_tokens: int = 24_000
    keep_last: int = 12
    tool_result_max_tokens: int = 3_000


class AgentSettings(BaseModel):
    # 默认步数预算：未在 agents.yaml / override 里单独指定 max_steps 的 agent 取此值
    # （全库核对七 中-4：原先零消费方，实际生效的恒是 AgentSpec 的字段默认 12）
    max_steps: int = 12
    step_max_iterations: int = 5  # ReAct iterations allowed per plan step
    approval_policy: Literal["never", "dangerous", "write_and_dangerous"] = "dangerous"
    # 审批人与发起人分离（第五轮设计风险 R3）：默认 false——单操作者部署里
    # "自己发起、自己批准"是刻意的 HITL 模型；多租户开启后，审批端点拒绝与
    # run 发起人相同 subject 的审批决策（403），防自批危险操作。
    approval_require_different_subject: bool = False
    max_cost_per_run: float = 2.0
    max_seconds_per_run: float = 300.0
    output_guardrails: bool = True
    # 护栏接线（全库核对五 低-5）：Guardrail 的注入判定模式与自定义规则原先硬编码
    # 在构造默认值里——README 写「warn/block 两种模式」而 warn 不可达，注入正则
    # 固定 5 条（对"讨论注入攻击"的正常提问误伤且无法放宽）。
    guardrail_injection_action: Literal["block", "warn"] = "block"
    guardrail_injection_patterns: list[str] | None = None  # None = 内置默认
    guardrail_blocked_patterns: list[dict[str, str]] = Field(default_factory=list)  # [{"name": ..., "pattern": ...}]


class CacheSettings(BaseModel):
    enabled: bool = True
    ttl_seconds: int = 3600
    max_entries: int = 1000
    semantic_enabled: bool = False
    semantic_threshold: float = 0.93
    redis_url: str | None = None  # 设置后启用 Redis 二级缓存（多副本共享；不可达自动降级内存）


class GroundingSettings(BaseModel):
    """答案级接地检查（防幻觉）：默认 flag 只记录不改写，阈值未经真实语料校准。

    动作：flag=只记元数据/事件/指标；annotate=严格代理剥离越界编号并文末追加
    未依据清单；block=未接地回答替换为固定提示（原答案留在事件供审计，不落缓存）；
    off=仍解析引用但不做结论检查。provider=nli/llm 为可选语义层（失败回落词法）。
    """

    action: Literal["flag", "annotate", "block", "off"] = "flag"
    # 接地度下限（有依据结论占比）；单条结论的词法支撑度下限
    min_score: float = Field(default=0.6, ge=0, le=1)
    min_support: float = Field(default=0.45, ge=0, le=1)
    provider: Literal["lexical", "nli", "llm"] = "lexical"
    # nli：本地 sentence-transformers 交叉编码器（复用 rerank extra；中英双语、
    # 约 430MB、MIT，含中文 XNLI 评测），蕴含列下标从模型 config.label2id 读取
    nli_model: str = "MoritzLaurer/multilingual-MiniLMv2-L6-mnli-xnli"
    nli_threshold: float = Field(default=0.5, ge=0, le=1)
    # 未接地且非弃答时带未支撑结论清单重问一次（多一次模型调用；预算不足不重试）
    regenerate: bool = False
    max_claims: int = Field(default=40, ge=1)  # 单次检查的结论数上限


class ToolsSettings(BaseModel):
    # 内置/业务工具允许清单（全库核对七 中-4 接线）：None/[] = 全部；MCP 工具不受它限制
    enabled: list[str] | None = None
    # 全局禁用名单（含 MCP 后续注册的工具）：注册期跳过 + 调用期拒绝；
    # MYAGENT_TOOLS__ENABLED/DISABLED 里对不上任何内置工具的名字启动时告警
    disabled: list[str] = Field(default_factory=list)
    # 工具调用幂等重放窗口（list.md 面试缺口 #7）：窗口内同工具同参数（或调用
    # 显式传幂等键）调用直接回放上次成功结果——弱模型重复调用不再产生第二次写
    # 操作副作用；0 关闭。仅回放成功结果，失败可自纠错重试不受影响。
    idempotent_replay_window_s: float = 60.0
    sandbox_dir: Path | None = None  # defaults to <data_dir>/sandbox
    # 沙箱网络隔离（审计 P1-2）：unshare -r -n 起独立网络命名空间，沙箱代码
    # 无法外联（SSRF 防护只护 http_request，python_execute 必须靠它兜底）。
    # auto=可用则隔离（unshare 不可用时降级直跑并告警）；on=强制，不可用即报错；
    # off=不隔离（旧行为）。生产强对抗场景仍建议容器级隔离。
    sandbox_isolate_net: Literal["auto", "on", "off"] = "auto"
    # 沙箱文件系统监狱（全库核对一 高-2）：unshare -r -n -m 挂载命名空间 + tmpfs 根 +
    # 只读绑定 /usr /lib /etc + venv/工作区镜像——宿主任意路径（仓库 .env、数据库、
    # 其他目录）对沙箱代码不可见。auto=自检通过则启用，失败降级为仅网络隔离并告警；
    # on=强制，自检失败即报错；off=仅网络隔离。
    sandbox_isolate_fs: Literal["auto", "on", "off"] = "auto"
    # 沙箱降级策略（全库核对七 高-1）：Docker 默认 seccomp/AppArmor、禁用非特权 user namespace
    # 的主机上 unshare 不可用，auto 静默降级为"无隔离直跑"——实测模型代码可读 API 进程环境
    # 变量（含 LLM key）、看到全部数据库并直连外网，而 python_execute 是 WRITE 级默认免审批。
    # production 下隔离不可用即拒绝启动/拒绝执行（fail-closed）；true = 显式接受降级（仅告警）。
    # 非 production 始终允许降级（零配置可离线运行；macOS 本就没有 unshare）。
    sandbox_allow_degraded: bool = False
    # 纵深（全库核对七 高-1）：production 启动时把 API 进程设为 non-dumpable（prctl
    # PR_SET_DUMPABLE=0）——即使沙箱降级直跑，同 uid 的沙箱代码也读不到 /proc/<pid>/environ
    # （含 LLM key）。副作用：同用户调试器/py-spy 无法 attach；需要时置 false。
    sandbox_protect_environ: bool = True
    # 会话工作区总量配额（全库核对四 中-15）：python_execute 每次执行前统计工作区
    # 总字节数，超过配额即拒绝执行（fail-closed，提示清理）。已知残余（如实声明）：
    # RLIMIT_FSIZE 只限单文件，配额检查在运行**前**——单次执行内敌意代码仍可写满
    # 磁盘；强对抗多租户需容器级隔离（配额镜像/overlay 上限）。
    sandbox_workspace_quota_mb: int = 512
    # 会话工作区空闲保留期（全库核对六 中-6）：按空闲时长淘汰而非"最旧 N 个"——
    # 后者可被恶意刷目录挤掉活跃会话的工作区（目录 mtime 只在增删条目时变化，
    # 长期覆盖写文件的活跃会话反而更"旧"）。python_execute 每次执行都会在工作区
    # 创建/删除运行脚本，活跃会话的目录 mtime 天然新鲜。0 = 不清理。
    sandbox_workspace_retention_hours: int = 24
    # 并发 python_execute 上限 = 专用线程池大小（全库核对七 中-6）：原先沙箱的同步等待跑在
    # asyncio 默认线程池里，打满即饿死 calculator/嵌入/向量库等全部同步工具（实测
    # calculator 1.2ms → 4.2s）。None = 默认 max(2, min(8, cpu×2))；超出的沙箱在池内排队。
    sandbox_max_workers: int | None = None
    http_allowed_hosts: list[str] = Field(default_factory=list)  # empty = block private nets only
    http_timeout: float = 20.0
    search_backend: Literal["auto", "none", "tavily", "static"] = "auto"
    tavily_api_key: str | None = None
    static_search_file: Path | None = None
    python_timeout: float = 60.0
    sql_databases: dict[str, str] = Field(default_factory=dict)  # name -> sqlite file


class MCPServerConfig(BaseModel):
    name: str
    transport: Literal["stdio", "http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    timeout: float = 60.0
    required_permission: str | None = "mcp:use"

    @model_validator(mode="after")
    def _transport_fields(self) -> MCPServerConfig:
        if self.transport == "stdio" and not self.command:
            raise ValueError(f"MCP server '{self.name}': stdio transport requires 'command'")
        if self.transport == "http" and not self.url:
            raise ValueError(f"MCP server '{self.name}': http transport requires 'url'")
        return self


class ApiKeySpec(BaseModel):
    key: str
    # sessions.subject 列 String(128)：超长 key 属主在 PG 上建会话即 500（SQLite 不报，
    # 问题只在该库部署显现），配置期直接拒绝（全库核对七 低项）
    subject: str = Field("user", max_length=128)
    roles: list[str] = Field(default_factory=lambda: ["viewer"])
    permissions: list[str] = Field(default_factory=list)  # extra grants beyond the role
    # 检索层租户（多租户隔离）：该 key 发起的 KB 读写只落在该租户内；None = 默认租户
    tenant: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")


class RateLimitSettings(BaseModel):
    """按 subject 的限流：默认进程内令牌桶，配 Redis 后共享固定窗口配额。

    enabled=False 时完全关闭；chat 端点单独走更严格的 burst（LLM 成本高）。
    redis_url 设置后多副本共享每分钟配额（自然分钟固定窗口；Redis 不可达
    自动退避回退进程内令牌桶，限流只是护栏不承担正确性）。
    """

    enabled: bool = True
    requests_per_minute: int = 120
    chat_per_minute: int = 20
    max_runs_per_session: int = 3  # 每会话同时进行的 run 数上限
    redis_url: str | None = None  # 设置后启用 Redis 共享限流（MYAGENT_RATE_LIMIT__REDIS_URL）


class AuthSettings(BaseModel):
    enabled: bool = True
    api_keys: dict[str, ApiKeySpec] = Field(
        default_factory=lambda: {"admin": ApiKeySpec(key=_default_admin_key(), subject="admin", roles=["admin"])}
    )
    jwt_secret: str | None = None
    jwt_algorithm: str = "HS256"
    jwt_ttl_seconds: int = 86_400


class AuditSettings(BaseModel):
    enabled: bool = True
    retention_days: int = 90
    purge_on_startup: bool = False  # true 时启动即清理一次（生产建议配合 cron/系统定时）
    # 设置后由 lifespan 起周期清理任务（小时）。默认 24h（全库核对五 低-12）：
    # 原默认 None = 审计/run_events 无限增长且无任何提醒；显式设 0（或 None）关闭
    purge_interval_hours: int | None = 24
    purge_events: bool = True
    event_retention_days: int = 14


class ObservabilitySettings(BaseModel):
    metrics_enabled: bool = True
    service_name: str = "myagent"
    otlp_endpoint: str | None = None  # enables the OpenTelemetry bridge
    # 输入快照（list.md 面试缺口 #17）：每次模型调用把最终拼装的消息快照发
    # llm.request 事件（SSE/落库/评测三处共用）——线上答非所问时拿快照 +
    # 相同 temperature/seed 即可离线复现。事件含用户消息文本，落库按 message.*
    # 同口径 PII 脱敏；关掉则零开销（流式 delta 事件不受影响）。
    prompt_snapshot: bool = True


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_file_encoding="utf-8",
        env_prefix="MYAGENT_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    app_name: str = "myagent"
    environment: Literal["development", "test", "production"] = "development"
    debug: bool = False
    log_level: str = "INFO"
    log_format: Literal["auto", "json", "text"] = "auto"
    # 默认仅监听回环（README/Makefile 的 127.0.0.1 即此默认）；容器/对外部署
    # 显式传 --host 0.0.0.0（Dockerfile CMD 已如此）（审计 P1-1：原默认 0.0.0.0
    # 叠加源码可读的 dev key = 局域网内任意人是 admin）
    host: str = "127.0.0.1"
    port: int = 8000
    api_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    # /metrics /docs /redoc /openapi.json 默认要求认证；部署在网关/网络隔离的可信
    # 边界内（如 Prometheus 无凭据抓取）时显式置 true 豁免（ops_gate.py）
    ops_public: bool = False
    database_url: str = "sqlite+aiosqlite:///./data/myagent.db"
    data_dir: Path = Path("data")
    # 启动时收口上一进程遗留的非终态 run（全库核对一 高-10）。单副本默认开启；
    # 多 worker/多副本滚动发布会把**其他存活进程**正在跑的 run 误标 failed，
    # 多副本部署必须显式置 false（run_events/SSE/审批恢复本就是单副本设计）。
    reconcile_runs_on_startup: bool = True
    examples_dir: Path | None = None
    default_agent: str = "general"

    llm: LLMSettings = Field(default_factory=LLMSettings)
    models: dict[str, ModelSpec] = Field(default_factory=dict)
    routing: RoutingSettings = Field(default_factory=RoutingSettings)
    embeddings: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    rerank: RerankSettings = Field(default_factory=RerankSettings)
    retrieval: RetrievalSettings = Field(default_factory=RetrievalSettings)
    ocr: OCRSettings = Field(default_factory=OCRSettings)
    vector_store: VectorStoreSettings = Field(default_factory=VectorStoreSettings)
    memory: MemorySettings = Field(default_factory=MemorySettings)
    context: ContextSettings = Field(default_factory=ContextSettings)
    agent: AgentSettings = Field(default_factory=AgentSettings)
    cache: CacheSettings = Field(default_factory=CacheSettings)
    grounding: GroundingSettings = Field(default_factory=GroundingSettings)
    tools: ToolsSettings = Field(default_factory=ToolsSettings)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    rate_limit: RateLimitSettings = Field(default_factory=RateLimitSettings)
    audit: AuditSettings = Field(default_factory=AuditSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)

    @model_validator(mode="after")
    def _validate(self) -> Settings:
        if "database_url" not in self.model_fields_set and "data_dir" in self.model_fields_set:
            # data_dir 与默认 SQLite 库解耦（全库核对二 低-31）：显式迁移 data_dir 时
            # 库文件跟随，而不是固定 CWD 相对 ./data/myagent.db。用户显式配置过
            # database_url（env/代码）时绝不覆盖。
            self.database_url = f"sqlite+aiosqlite:///{self.data_dir / 'myagent.db'}"
        for name, spec in self.models.items():
            if spec.name == "default":
                spec.name = name
            spec.api_key = spec.api_key or self.llm.api_key or None
            spec.base_url = spec.base_url or self.llm.base_url
            if spec.pricing is None:
                spec.pricing = _lookup_pricing(spec.model)
        if self.environment == "production":
            if self.auth.enabled:
                # auth 专属核查：显式、非默认、足够强的 API key
                if "api_keys" not in self.auth.model_fields_set:
                    raise ValueError(
                        "production requires explicit MYAGENT_AUTH__API_KEYS（未配置时的开发 key 随进程随机，不可用于生产）"
                    )
                if not self.auth.api_keys:
                    raise ValueError("production requires at least one API key in MYAGENT_AUTH__API_KEYS")
                for name, spec in self.auth.api_keys.items():
                    if spec.key == _DEV_ADMIN_KEY:
                        raise ValueError(
                            f"refusing to start in production with the default API key '{name}'; set MYAGENT_AUTH__API_KEYS"
                        )
                weak = [
                    name
                    for name, spec in self.auth.api_keys.items()
                    if len(spec.key) < 16 or spec.key.lower().startswith(("test", "change", "dev", "secret"))
                ]
                if weak:
                    raise ValueError(
                        f"production API keys too weak（需 ≥16 字符且不以 test/change/dev/secret 开头）: {', '.join(weak)}"
                    )
            if not self.auth.enabled:
                # 杂项（全库核对四）：与 CORS */审计关/限流关的"一律拒绝"严格度
                # 对齐——production 关闭内置认证只该发生在有网关身份透传的部署，
                # 配置失误即匿名 editor 裸奔。不硬拒（网关后是合法形态）但大声告警。
                logger.warning(
                    "production 已关闭内置认证（MYAGENT_AUTH__ENABLED=false）——所有可达调用者均为匿名 editor；"
                    "请确认网关层有身份校验与透传，否则应启用 MYAGENT_AUTH__API_KEYS"
                )
            # 与认证无关的护栏：auth.enabled=False（如网关后部署）同样必须满足
            # （审计 P1-5：原实现整体被 and self.auth.enabled 短路）
            if self.debug:
                raise ValueError("refusing to start in production with debug=true")
            if "*" in self.cors_origins:
                raise ValueError(
                    "refusing to start in production with CORS allow-all; set MYAGENT_CORS_ORIGINS to an explicit origin list"
                )
            if self.audit.enabled is False:
                raise ValueError("refusing to start in production with audit disabled (compliance requirement)")
            if self.rate_limit.enabled is False:
                raise ValueError("refusing to start in production with rate limiting disabled")
            if self.sandbox_dir == (self.data_dir / "sandbox"):
                # 与派生路径比较（全库核对二 低-23）：sandbox_dir 未显式设置时随
                # data_dir 走，只匹配字面量 "data/sandbox" 会漏掉自定义 data_dir
                # 的生产部署
                raise ValueError(
                    "refusing to start in production with the default sandbox directory; "
                    "set MYAGENT_TOOLS__SANDBOX_DIR to a dedicated volume path"
                )
            if self.auth.jwt_secret is not None and len(self.auth.jwt_secret) < 16:
                raise ValueError("production JWT secret too weak（需 ≥16 字符强随机值）")
        elif weak := self.weak_admin_key_names():
            # 非 production + 开发/默认凭据 + 非回环监听：明确告警（审计 P1-1；
            # --host 命令行覆盖改由 cli.cmd_serve 用生效地址再查一次——Settings.host
            # 不感知 CLI 参数，Dockerfile 的 --host 0.0.0.0 路径曾因此不告警）
            logger.warning(
                "development 模式监听 %s 且使用开发/默认凭据（%s）——仅限本机演示；"
                "对外暴露请显式配置强随机 MYAGENT_AUTH__API_KEYS 与监听地址",
                self.host,
                ", ".join(weak),
            )
        return self

    def weak_admin_key_names(self, host: str | None = None) -> list[str]:
        """绑定到非回环地址时视为"开发凭据"的 API key 名（空列表 = 不告警）。

        host 缺省用 Settings.host；CLI 的 --host 覆盖生效地址后应显式传入，
        否则 Settings.host 仍是回环、告警不触发（全库核对一 高-4）。
        """
        effective = self.host if host is None else host
        if not self.auth.enabled or effective in _LOOPBACK_HOSTS:
            return []
        return [name for name, spec in self.auth.api_keys.items() if _is_dev_key(spec.key)]

    # ───────────────────────── derived values ─────────────────────────
    @property
    def offline(self) -> bool:
        """No LLM key configured: the deterministic demo model is used instead."""
        return not self.llm.api_key and not any(spec.api_key for spec in self.models.values())

    @property
    def sandbox_dir(self) -> Path:
        return self.tools.sandbox_dir or (self.data_dir / "sandbox")

    @property
    def embedding_provider(self) -> str:
        if self.embeddings.provider != "auto":
            return self.embeddings.provider
        # Only use a remote embedding API when it was configured explicitly;
        # chat endpoints (DeepSeek, GLM...) generally do not serve /embeddings.
        configured = bool(self.embeddings.model_fields_set & {"api_key", "base_url"})
        return "openai" if configured and not self.offline else "fastembed"

    def resolve_model_specs(self) -> dict[str, ModelSpec]:
        """Model table used by the router: explicit ``models`` or the single ``llm`` config."""
        if self.models:
            return dict(self.models)
        llm = self.llm
        return {
            "default": ModelSpec(
                name="default",
                model=llm.model,
                api_key=llm.api_key or None,
                base_url=llm.base_url,
                tier=llm.tier,
                max_output_tokens=llm.max_tokens,
                pricing=_lookup_pricing(llm.model),
                params={
                    "temperature": llm.temperature,
                    "max_tokens": llm.max_tokens,
                    **({"extra_body": llm.extra_body} if llm.extra_body else {}),
                },
                timeout=llm.timeout,
                stream_idle_timeout=llm.stream_idle_timeout,
                max_retries=llm.max_retries,
                stream_usage=llm.stream_usage,
            )
        }

    def ensure_dirs(self) -> None:
        """创建数据/沙箱目录，并确认当前用户可写（全库核对七 中-8）。

        只 mkdir 不够：Docker 部署里 ``./data`` 是 bind 挂载，宿主目录在 fresh clone 上不存在
        （``data/`` 在 .gitignore 里），由 Docker 以 ``0:0 755`` 创建——镜像内 ``chown`` 只覆盖
        镜像层，目录已存在所以 mkdir 成功，随后 SQLite 建库才以 ``unable to open database file``
        失败，运维看不出是权限问题。这里提前给出可操作报错。
        """
        for path in (self.data_dir, self.sandbox_dir):
            try:
                path.mkdir(parents=True, exist_ok=True)
            except PermissionError as exc:
                raise PermissionError(self._unwritable_dir_hint(path)) from exc
            if not os.access(path, os.W_OK):
                raise PermissionError(self._unwritable_dir_hint(path))

    @staticmethod
    def _unwritable_dir_hint(path: Path) -> str:
        uid = getattr(os, "getuid", lambda: None)()
        owner = f"（当前进程 uid={uid}）" if uid is not None else ""
        return (
            f"目录不可写：{path}{owner}。Docker 部署时 ./data 由 Docker 以 root 创建、镜像内的 app 用户（uid 1000）"
            "写不进去：启动前先在宿主机执行 `mkdir -p data && sudo chown -R 1000:1000 data`，或把 compose 的 bind 挂载"
            "换成 named volume；直接运行时请确认该目录归当前用户所有"
        )


def _lookup_pricing(model: str) -> Pricing | None:
    from .core.llm.pricing import lookup_pricing

    return lookup_pricing(model)

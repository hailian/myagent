# AGENTS.md — AI 编码代理工作指南

面向在此仓库工作的 AI 编码代理。读完本页即可安全地修改代码；更完整的功能描述见 [README.md](README.md)，进行中的工作见 [todo.md](todo.md)。

## 项目是什么

生产级 LLM Agent 平台：ReAct / Plan-and-Execute / Supervisor 三种循环 + 工具 RBAC/审批门 + RAG（含扫描件 OCR）+ MCP + 评测 + 可观测。核心设计约束：**零配置可离线运行**（不填 API Key 时用内置演示模型完整走通全链路），配 key 后切换真实模型。

## 黄金法则

1. **测试必须离线**：`make test` 不允许任何真实网络调用。代理循环用 `ScriptedLLM`（`tests/test_agent_kernel.py::make_kernel`），Provider 路径用进程内 ASGI 假服务（`tests/mock_openai.py`），嵌入用 `FakeEmbedder`，OCR 模型权重缺失时测试要 `skipif` 跳过（参照 `tests/test_rag.py::_ocr_model_available`）。
2. **改完必跑**：`make lint && make test`。当前基线 771 个用例（本机 769 通过 + 2 条环境性自动跳过：cross-encoder 真实推理缺本地权重、helm CLI 缺失；另有 1 条时序敏感的审批竞态用例 `test_approval_race_keeps_resumed_execution_events` 本机偶发：模拟的竞态窗口取决于 decide_approval 与停车事件落库的相对时机，HEAD 基线上亦偶发；排查回归前先复跑多次确认）；另控制台 150 个 vitest 用例：`make web-test`；前端 lint：`make web-lint`）——新增功能必须带测试，不允许让基线倒退。
3. **core 层不 import fastapi**：`src/myagent/core/` 是纯领域层；HTTP 语义只属于 `server/`。错误用 `errors.py` 的领域异常体系（对外统一序列化为 `{"error": {code, message, details, retryable}}`）。
4. **事件协议是唯一出口**：运行期事件一律通过 `core/events.py` 的 `EventEmitter` 发出，SSE 推送、run_events 持久化、评测回放三处共用；新增事件类型要三处消费者都能处理。
5. **弱模型不信任裸 JSON**：所有解析模型 JSON 输出的地方走 `utils.extract_json`（含修复），并设计好解析失败的降级路径（参照 `SupervisorLoop._decide` 的重试 + 原文兜底）。
6. **引用编号只有一个出处**：给模型看编号的证据一律经 `core/provenance.py::EvidencePool` 登记（检索类工具先登记再渲染），正文 `[n]` 解析与句级归属走 `core/provenance.py`（`find_markers`/`resolve_citations`），评测器与前端共用同一识别口径，不另写正则；接地判定走 `core/grounding.py`。
7. **检索作用域只有一个解析点**：租户只来自已认证 `Principal`（API Key `tenant` 字段 / JWT `tenant` claim），一律经 `security/permissions.py::kb_scope` 解析并下推存储层（SQLite WHERE / Qdrant payload 过滤）；**绝不让租户来自请求体、查询参数或工具参数**——代理的 `kbs` 绑定（`AgentSpec.kbs`/`ToolContext.kbs`）只能让模型收窄，`kb=None` 恒为"调用方可见范围内"；进程内 BM25 索引按 (租户, kb) 分键；回归测试见 `tests/test_kb_isolation.py`。

## 常用命令

```bash
make install        # 创建 .venv 并安装 [dev,rag,data]
make dev            # 安装全部可选依赖（含 postgres/otel）
make test           # 全量离线测试（.venv/bin/python -m pytest tests/ -q）
make lint           # ruff check src tests —— 提交前必须全绿
make format         # ruff 自动修复
make run            # 启动 API + 控制台（127.0.0.1:8000）
make web-build      # 构建控制台前端（tsc -b && vite build，TS 报错即失败）
make web-test       # 控制台前端测试（vitest + jsdom）
make web-lint       # 控制台前端检查（eslint）
make demo           # 离线一键演示
```

前端改动需 `cd web && npm run build && npm test && npm run lint` 验证；依赖已在 `web/node_modules`。Python 版本 ≥3.11，一律用 `.venv/bin/python`。

## 代码布局

```
src/myagent/
├── config.py            # 12-factor 配置（Settings，pydantic-settings）
├── errors.py            # 领域异常体系
├── core/
│   ├── types.py         # Message/ToolCall/Usage/Citation 协议（消息 metadata 会持久化）
│   ├── events.py        # 事件协议（SSE/持久化/评测共用）
│   ├── agents/loops.py  # ReAct/PlanExecute/Supervisor 三种循环
│   ├── agents/spec.py   # AgentSpec + AgentRegistry + PromptAssets（agents.yaml 热加载——手动触发：改文件后调 POST /api/v1/agents/refresh-assets，无文件监听）
│   ├── llm/             # OpenAI 兼容 Provider、重试熔断降级、路由、Embedding
│   ├── runtime/runner.py# 会话/run 生命周期、SSE、审批恢复、增量会话持久化
│   ├── provenance.py    # 证据台账（EvidencePool：run 级统一编号/审批接回）+ 正文 [n] 解析与句级归属
│   ├── grounding.py     # 答案级接地检查（逐结论词法/NLI/LLM、弃答、flag/annotate/block）
│   ├── cache.py         # 精确+语义应答缓存（进程内存态）
│   └── context_engineering.py / memory.py / guardrails.py
├── rag/                 # 解析/分块/混合检索（BM25+向量，RRF/加权和融合、规则路由）/重排（LLM/cross-encoder）/PP-OCRv6 OCR/Qdrant 后端
├── tools/               # 内置工具、业务工具、Python 沙箱、只读 SQL、MCP 双向桥
├── server/              # FastAPI 路由、限流、依赖注入
├── db/                  # SQLAlchemy 异步仓储（SQLite WAL / PostgreSQL）
├── evals/               # 评测集/指标/运行器/趋势对比/质量指标（quality.py：忠实度与召回）
├── observability/       # Prometheus 指标、Trace、OTel 桥
├── security/            # API Key+JWT、RBAC、检索作用域解析（kb_scope）、审计脱敏
└── integrations/        # LangGraph 对照实现
web/                     # React+TS 控制台（Vite）；API 客户端统一在 web/src/api.ts
examples/                # 五个业务场景，离线可跑
datasets/ prompts/       # 评测集、prompt 资产（agents.yaml 可热加载）
data/                    # 运行时状态（数据库/模型权重/上传文件）——不提交
```

## 约定

- **配置**：新功能开关加到 `config.py` 对应 Settings 类，给安全默认值，env 形如 `MYAGENT_OCR__DESKEW=false`（嵌套用 `__`）。跨层透传可选设置时用 `getattr(settings, "field", default)` 保持鸭子类型兼容。
- **样式**：注释/文档字符串中英混用（工程说明用中文，公开 API docstring 可英文）；ruff 行宽 130（`tests/*` 豁免 E501，长中文断言不换行）。
- **pytest**：`asyncio_mode = "auto"`，async 测试**不需要** `@pytest.mark.asyncio`；可选依赖（otel/langgraph/cv2/OCR 权重）缺失时测试必须 skipif 跳过而不是 ImportError（参照 `tests/test_rag.py::_cv2_available`）。
- **CPU 密集活**（OCR、嵌入、重排）不得阻塞事件循环——走 `utils.run_sync`。
- **缓存失效用内容哈希**，不要依赖 mtime/size（文件时间戳粒度粗，同时钟粒度重写检测不到，`spec.py` 踩过坑）。
- **OpenCV 跨版本语义**：`minAreaRect` 角度约定 <4.5 与 ≥4.5 不同，几何估计用二阶矩/PCA 等约定固定的方法（`rag/ocr_ppocrv6.py` 已是范例）。
- **前端状态**：需要刷新后保留的（如评测报告）落 `localStorage`；API 客户端不新建，往 `api.ts` 里加。
- **可选依赖**：重依赖一律进 `pyproject.toml` 的 extras（rag/data/postgres/qdrant/redis/otel/langgraph），代码里 `try: import ... except ImportError` 降级并给可操作的报错。

## 完成事项与提交

- 提交信息：`feat|fix|docs|style: 中文摘要`，按模块拆分提交（一次提交一个关注点）。
- 完成 todo.md 条目时：勾选 `[x]` 并附一行 `—— 已完成：<做法要点>（<短 hash>）`；若属于新能力，同步 README「功能地图」。
- 不主动 push；不添加 AI 署名脚注；`data/`、`web/dist/`、`.venv/` 不入库。

## 已知坑

- `data/models/ppocrv6/` 的 PP-OCRv6 权重只在本地（首次从 hf-mirror.com 下载，或 `pip install -e ".[ocr]"` 后由模块按需下载），CI/新环境上 OCR 测试自动跳过，不是失败。
- SQLite 已配 WAL + busy_timeout，并发写场景仍建议生产用 PostgreSQL（`MYAGENT_DATABASE_URL`）。
- Docker 默认 seccomp/AppArmor 禁 `unshare`：容器内 `python_execute` 退化为无隔离直跑，`MYAGENT_ENVIRONMENT=production` 启动会被拒绝（`MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true` 显式接受降级，或按 docker-compose.yml 注释放行能力）。本机宿主机上完整隔离开箱可用，测试不受影响。

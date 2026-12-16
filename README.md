# myagent — 生产级 LLM Agent 平台

一个覆盖 **任务规划、工具调用、记忆管理、上下文工程、多轮对话、多智能体协作、RAG、MCP、可观测与评测** 的完整 Agent 平台，从工程角度回答"LLM 的不确定性下如何做到可控、可评测、可降级"。

**零配置即可运行**：不填任何 API Key 时使用内置离线演示模型，完整走通工具调用、审批、多智能体与评测链路；配置智谱 GLM / DeepSeek / OpenAI 兼容端点后切换为真实模型。

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev,rag,data]"
cp .env.example .env          # 填入 GLM/DeepSeek key（可留空体验离线模式）

myagent serve                 # API + Web 控制台 http://127.0.0.1:8000
myagent chat --agent customer_service   # 终端 REPL
myagent demo                  # 离线一键演示（4 个场景）
make test                     # 全量测试（离线，无需网络）
```

---

## 项目优点

平台的设计取舍集中在「LLM 不确定性下的可控、可评测、可降级」，以下几点均可在代码中核对：

- **分层与协议纪律**：`core/`、`rag/`、`tools/`、`db/`、`security/`、`evals/`、`observability/` 不依赖 FastAPI/Starlette；运行期事件统一经 `EventEmitter` 产出，SSE 推送、run_events 持久化、评测回放三处共用同一协议与编号口径（`core/events.py`、`core/provenance.py`）。
- **审批与终态的正确性**：危险工具原子认领（并发审批恰好一个生效、不重复执行）；`stage → update_run → flush` 的终态契约让「轮询见终态即事件完整」与「收到终态帧即状态可见」同时成立；停车/取消/拒绝均补闭合消息，避免模型重发被取消的操作。
- **安全纵深**：SSRF 解析后校验 + 逐跳重定向复检 + 连接钉住；Python 沙箱四重命名空间（网络/挂载/pid）+ tmpfs 配额 + 能力清空；密钥按字段名脱敏、PII 按模式脱敏后落库；`production` 启动逐项拒绝弱配置与非降级沙箱。
- **弱模型降级路径**：模型 JSON 输出统一走 `utils.extract_json`（修复常见格式问题）；计划 id 非数字回退序号、Supervisor 纠正后从原文捞子代理名、非法工具参数回传模型自纠错——不依赖模型"听话"。
- **零配置离线可运行**：未配 API Key 时用内置演示模型完整走通工具调用、审批、多智能体与评测链路；配 GLM/DeepSeek/OpenAI 兼容端点即切真实模型，离线与在线同一条 Runner 路径。
- **测试纪律**：全部测试离线（进程内假服务 + 进程级禁网钩子 + 可选依赖缺失自动跳过）；新增修复必须补能在旧代码上失败的回归测试；CI 覆盖率门禁真实生效。
- **文档诚实**：「已知边界」如实声明流式护栏不可撤回、RAG 暴力扫描的规模上限、沙箱为命名空间级而非 hypervisor；CHANGELOG 每条附提交 hash 可追溯。

---

## 功能地图

### Agent 系统设计与迭代

| 能力 | 实现 |
|---|---|
| 任务规划 | Plan-and-Execute：JSON 结构化计划 → 步骤执行 → 失败重规划（`core/agents/loops.py::PlanExecuteLoop`） |
| 工具调用 | Function Calling 全链路：schema 生成、流式参数分片重组、失败回传模型自纠错（`core/tools/`） |
| 记忆管理 | 用户级长期记忆：小模型自动抽取 → 嵌入去重合并 → 相关性×重要性×时新性召回（`core/memory.py`） |
| 上下文工程 | Token 预算分配、工具结果裁剪、历史滑窗（工具对不拆散）、LLM 滚动摘要压缩（`core/context_engineering.py`） |
| 多轮对话 | 会话持久化（SQLite/PostgreSQL）、SSE 流式；事件持久化到 run_events，断线经 `GET /runs/{id}/events?after_seq=N` 重放（直播流不可重连——同副本重发消息即可） |
| 多智能体 | Supervisor 编排 + Handoff：分类转交专家子代理 → 汇总整合（`SupervisorLoop`）；另有 LangGraph 对照实现（`integrations/langgraph_adapter.py`） |
| DAG 编排 | 显式计划执行：PlanExecute `depends_on` 波次调度（同层并行、失败级联跳过）+ 控制台可视化编排画布（拖拽摆位/连线/运行事件实时回涂，`POST /api/v1/workflows/run` 跳过规划 LLM）（`core/agents/loops.py::_run_dag`、`web/src/components/WorkflowView.tsx`） |

### 业务场景落地

五个开箱即用的场景（`examples/`，离线可跑）：**智能客服**（订单/退款审批/工单）、**知识库问答**（严格引用溯源）、**数据分析**（只读 SQL + Python 沙箱，计划式执行）、**自动化办公**（邮件/日程，写操作先确认）、**业务助手**（Supervisor 多智能体协作）。

### 控制台速览

零配置离线起服务（`make run`）后浏览器打开 `http://127.0.0.1:8000`（dev key 见启动日志 stdout）。以下均为真实控制台截图：前三张为**真实模型在线验证**（智谱 GLM glm-5.3-flash），其余由离线演示模型驱动。

**真实模型在线验证——确认后停车审批**：模型先查订单并引用政策，主动复述「退款一经办理即直接执行」要求确认（思考通道为模型真实推理输出），`process_refund` 属危险级操作，run 自动停车等待人工批准（批准/拒绝/断开）；切换会话或刷新页面后，审批卡从 `run.pending_call` 持久化状态恢复，不丢失。

![真实 GLM：确认后停车审批](docs/images/console-glm-approval.png)

**批准后原流恢复执行**：退款完成，回答含引用与快递提示。

![真实 GLM：退款完成](docs/images/console-glm-refund-done.png)

**知识库问答（严格引用）**：来源编号逐条引用、分类作答与相关追问建议，回答内容全部来自检索到的 KB 文档。

![真实 GLM：知识库问答带引用](docs/images/console-glm-kbqa.png)

**智能客服（离线演示模型）——工具调用与人工审批门**：同一套链路在零配置离线模式下运行（演示模型规则引擎驱动，无网络）。

![对话：退款审批停车](docs/images/console-chat-approval.png)

**审批后恢复执行（离线）**：回答汇总工具结果与知识库政策依据。

![对话：审批后完成](docs/images/console-chat-refund-done.png)

**运行与 Trace**：每个 run 的分项耗时（检索/步骤/agent/reasoning/工具/记忆）与完整事件时间线；事件持久化到 run_events，可按 `after_seq` 断线重放。

![运行与 Trace](docs/images/console-runs-trace.png)

**知识库**：多格式入库（PDF 含扫描件 OCR / Markdown / Word / HTML / 粘贴文本）+ 混合检索（BM25+向量 RRF）即时验证。

![知识库](docs/images/console-kb.png)

**评测**：数据集评测报告——通过率/平均延迟/总成本与逐用例断言、工具调用、延迟明细；论点级质量均值（忠实度/答案召回/上下文召回，逐用例可展开未支撑结论与遗漏要点）；历史评测可回看对比。

![评测报告](docs/images/console-evals.png)

**工具与模型（API 调试）**：18 个内置工具按风险分级（safe/read/write/dangerous）与审批策略一目了然；每个工具可直接填 JSON 参数调试（`POST /tools/{name}/invoke`，人工调用即视为审批），右侧为 Agent 注册表。

![工具与模型：API 调试](docs/images/console-tools.png)

### 外部系统集成

- **API**：SSRF 防护的 HTTP 工具（私网/元数据地址拦截、逐跳重定向校验）
- **数据库**：只读 SQL 工具——单语句 SELECT 白名单 + SQLite authorizer 双保险
- **搜索**：Tavily / 静态语料后端可插拔
- **RAG 知识库**：文档解析（MD/PDF/DOCX/HTML，含扫描件 OCR 回退）→ 结构感知分块 → 混合检索（BM25+向量，RRF / 逐路归一化加权和两档融合可调）→ 规则查询路由（编号型查询只走词法腿）→ 查询改写（可选 LLM 规划一次调用：对话历史指代消解 / 子问题拆解 / 步退问题 / HyDE，多通道并发检索 RRF 融合去重、原问题恒为第一路，改写任何失败回落只查原问题，规划结果 LRU 缓存）→ 重排（LLM 清单式 / 本地 cross-encoder 二选一，多通道时以改写后的独立问题为锚只重排一次）→ 相关度质量门（`min_score` 过滤，各腿分数随命中返回）→ 引用溯源（run 级证据台账统一编号 + 正文 `[n]` 解析与句级归属 + 答案级接地检查与弃答路径，`core/provenance.py`、`core/grounding.py`）
- **MCP**：客户端桥接 stdio/Streamable HTTP 远端服务器（含重连与注解→风险级映射），服务端把平台工具反向暴露为 MCP server（`core/tools/mcp_client.py`、`mcp_server.py`）
- **扫描版 PDF OCR**：无文本层的扫描件自动回退到 OCR——官方 PP-OCRv6 small ONNX 权重（纯 CPU、无 paddle 运行时，`rag/ocr_ppocrv6.py`），pymupdf 栅格化 + DB 检测 + CTC 识别，`MYAGENT_OCR__ENABLED=auto` 默认在文本层少于 30 字符时触发（装 `myagent[ocr]` extra 启用）；rec 整页批量推理、det 短边按文字密度自适应（736→1280，密集小字页提检出率）、扫描件倾斜自动校正（`MYAGENT_OCR__DESKEW=false` 可关）
- **企业内部系统**：订单/工单等业务工具（`tools/business.py`）演示内部系统集成模式

### 后端工程化

- **接口设计**：REST + SSE（`POST /api/v1/chat`），审批暂停恢复在同一条流上完成（单副本、连接不断时；跨副本/断线经持久化事件重放恢复）
- **异步任务**：每会话并发运行、协作式取消、预算（步数/成本/墙钟）硬约束
- **流式输出**：token 级 delta 事件 → SSE，含推理通道（`reasoning_content`/`<think>` 解析）
- **会话管理**：属主隔离（viewer 不能读他人会话）、归档、消息级存储
- **权限控制**：API Key + JWT 认证；RBAC（admin/editor/viewer + 通配符权限）；工具风险分级授权；`/metrics` `/docs` `/openapi.json` 运维端点默认同样需认证（可信网络边界可用 `MYAGENT_OPS_PUBLIC=true` 豁免）
- **多租户检索隔离**：租户只来自已认证身份（API Key 的 `tenant` 字段 / JWT 的 `tenant` claim），在存储层强制（SQLite WHERE / Qdrant payload 过滤），所有检索入口共用一个解析点（`core.security.kb_scope`）；fail-closed——`kb=None` 恒为"调用方可见范围内"而非全库，跨租户文档 id 视为不存在；代理经 agents.yaml 的 `kbs` 绑定知识库后模型只能收窄不能扩权；进程内 BM25 索引按 (租户, kb) 分键，同名知识库分属不同租户互不串扰；admin（`*` 通配）跨租户，与会话属主规则同口径。不配租户的部署全部落默认租户，行为与单租户时期完全一致
- **日志审计**：结构化 JSON 日志（trace/run/session 关联）+ 审计表（敏感参数自动脱敏）
- **异常处理**：全错误体系统一 `{"error": {code, message, details, retryable}}`；工具失败转模型可见结果

### 评测与可观测

- **评测**：JSON 评测集（内容断言/工具召回/引用义务与实际引用/弃答义务/接地度下限/延迟成本预算）+ 论点级质量指标（faithfulness 忠实度复用运行期接地检查逐结论判定且不含提问词；answer/context_recall 按标准答案 `expected_answer` 拆要点分生成侧/检索侧；source/citation_recall 按黄金来源 `expected_sources` 分检索到/被引用；默认只报分，设 `min_*` 阈值才成断言；开 LLM 评审时逐结论双向复核可下调）+ LLM 评审员（带被引来源片段核依据）；运行器走与生产同一条 Runner 路径；报告持久化 + 控制台可视化（`evals/`、`datasets/`）
- **指标**：Prometheus 文本端点 `/metrics`（LLM 延迟/Token/成本、工具成功率、检索延迟与零召回率、缓存命中、接地检查与接地度分布）
- **追踪**：run/tool span 经 OTLP 桥接导出 OpenTelemetry（可配 endpoint）；控制台时间线为运行事件时间轴（LLM/工具分项耗时；trace_json 持久化未启用）

### 效果/稳定性/成本优化

- **Prompt/Context 优化**：系统提示按 agent 分离；摘要作为稳定前缀提升 prompt cache 命中
- **缓存**：精确 + 语义两级应答缓存（阈值可配），可选 Redis 共享层支持多副本（不可达自动降级内存），命中事件流可见；工具调用过的回答不落缓存（避免把"工单已创建"类副作用陈述回放成事实）
- **限流**：按 subject 令牌桶（general/chat 双预算）+ 每会话并发 run 上限；可选 Redis 共享配额（多副本固定窗口，不可达 30s 退避回退进程内）
- **重试**：错误分类感知（429/超时/连接错误退避重试，流式仅首块前可重试防重复输出）
- **降级**：模型 fallback 链 + 熔断器（closed/open/half-open）；流中断标记 `mid_stream` 上抛由调用方决定降级
- **模型路由**：static / complexity / cost / quality 四种策略 + 能力过滤（tools/vision/reasoning）
- **工具编排**：并行工具调用、每工具超时、风险分级审批门（HITL）

---

## 架构

```
src/myagent/
├── config.py              # 12-factor 配置（MYAGENT_ 前缀，嵌套 __）
├── core/
│   ├── types.py           # Message/ToolCall/Usage/Citation 协议
│   ├── events.py          # 事件协议（SSE/持久化/评测共用）
│   ├── llm/               # Provider：OpenAI 兼容流式 + 重试/熔断/降级 + 路由 + Embedding
│   ├── agents/            # AgentSpec + ReAct / Plan-Execute / Supervisor 循环
│   ├── tools/             # 注册表（权限/审批/审计）+ MCP 双向桥
│   ├── context_engineering.py / memory.py / guardrails.py / cache.py
│   └── runtime/           # AgentRunner：会话/运行/审批/取消/预算
├── rag/                   # 分块/解析/向量库/混合检索/重排/知识服务
├── db/                    # SQLAlchemy 异步模型 + 仓储（审计/反馈/评测持久化）
├── evals/                 # 评测集/指标/运行器/LLM 评审
├── observability/         # 指标/追踪/OTel 桥
├── security/              # 认证/RBAC/脱敏
├── server/                # FastAPI 组装 + 路由（SSE chat）
├── tools/                 # 内置工具（HTTP/文件/沙箱/SQL）+ 业务工具
├── integrations/          # LangGraph 适配层
└── cli.py                 # chat/serve/ingest/eval/eval-compare/audit-purge/kb-reembed/memory-reembed/mcp/demo
```

**请求路径**（一次对话）：
`POST /chat` → 订阅事件队列 → Runner 启动 run → 护栏检查 → 缓存查询 → 循环（路由选模型 → 流式调用 → 工具权限/审批门 → 结果回传）→ 输出护栏/脱敏 → 引用解析与答案级接地检查（`grounding.checked` 事件；默认 flag 不改写）→ 事件扇出（SSE）→ 会话/事件/审计持久化 → 记忆抽取 → 缓存写入。

## 安全设计（LLM 写代码 = 敌意输入）

- 输出护栏的流式边界：token delta 是实时通道——`check_output`（block 规则 + PII 脱敏）在流结束后才跑，只能改写 `run.output` 与会话历史，**无法撤回已流出的 delta**；run_events 持久化层对 `message.*` 事件按审计同口径做 PII 脱敏（`tool.call` 参数同口径），重放/控制台历史以 `run.output` 为权威口径（全库核对三 中-7 如实声明）
- Python 沙箱：独立进程 + `resource` 限额（CPU/内存/文件）+ 墙钟击杀 + `unshare -r -n -m -p -f` 四重命名空间——独立网络（外联回环/元数据全部阻断）+ **文件系统监狱**（tmpfs 根 + 只读绑定 /usr /lib /etc，venv 与工作区按原路径镜像；仓库 `.env`、数据库、宿主任意其他路径不可见）+ 独立 pidns（宿主进程列表不可见）+ 会话隔离工作区 + 环境变量清洗（`MYAGENT_TOOLS__SANDBOX_ISOLATE_FS` 可 auto/on/off，自检失败降级仅网络隔离并告警；强对抗多租户仍建议容器/gVisor）
  - **隔离依赖 `unshare`（非特权 user namespace）**：Docker 默认 seccomp/AppArmor 下不可用，`auto` 会退化为无隔离直跑——`production` 环境此时**拒绝启动**（`MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true` 可显式接受降级），并把 API 进程设为 non-dumpable 使 `/proc/<pid>/environ` 对沙箱不可读；详见「Docker 部署」
- SQL：只读连接 + `PRAGMA query_only` + authorizer 拒绝非读操作 + 关键字黑名单
- HTTP 工具：私网/链路本地/元数据地址拦截（防 SSRF），重定向逐跳复检
- 文件工具：路径规范化 + 越界拒绝（防穿越）
- 提示注入护栏：正则规则 + warn/block 两种模式
- 日志/审计：密钥按字段名与密钥前缀脱敏；PII 正则脱敏用于模型输出护栏

## 测试

```bash
make test        # 或 .venv/bin/python -m pytest tests/ -q
make coverage    # 测试 + 覆盖率报告（门槛 78%；本机禁网口径约 91.4%（`make coverage`），CI 口径随可选依赖跳过略有漂移）
```

37 个测试文件、771 用例（本机 769 通过 + 2 条环境性自动跳过：cross-encoder 权重缺失 / helm CLI 缺失；另有 1 条时序敏感的审批竞态用例本机偶发、与基线 HEAD 无关），全部离线：进程内 mock OpenAI 服务器覆盖真实流式解析；stdio + 真实 uvicorn 的 MCP 双传输端到端；SSE 审批暂停/恢复；DB 仓储往返；RAG 检索质量（融合公式、查询路由、查询改写规划与失败回落、多通道 RRF 融合、重排鲁棒性、质量门、cross-encoder 降级）；多租户检索隔离（作用域解析、身份来源、存储迁移、跨租户不泄露、BM25 分键、代理绑定收窄、HTTP 双租户端到端）；证据台账/引用解析/接地检查（词法、NLI/LLM 语义层假模型、弃答、flag/annotate/block）；评测通过率与论点级质量指标（忠实度/召回、LLM 复核降级）；显式 DAG 编排（校验/波次执行/HTTP 端点）。控制台前端另有 150 个 vitest 用例（markdown 安全过滤、错误边界、API 客户端/key 存储、SSE 断线续播、主题解析、可访问性、审批恢复、多智能体流分段、检索各腿分数展示、引用角标与接地度、评测质量展示、查询改写事件展示、JSON Schema 动态表单、DAG 编排画布）+ eslint。

```bash
cd web && npm test && npm run lint   # 或 make web-test / make web-lint
```

## Docker 部署

```bash
mkdir -p data && sudo chown -R 1000:1000 data   # fresh clone 必做：data/ 不在 git 里，缺省会被 Docker 以 root 建出来，容器内 app 用户（uid 1000）写不进去
docker compose up -d --build    # http://127.0.0.1:8000（零配置离线演示模式）
```

- `./data` 是 bind 挂载，镜像里的 `chown` 只覆盖镜像层：宿主目录归 root 时容器启动会被 `ensure_dirs` 的可写检查拦下并打印上面这条命令（退出码 2），而不是 SQLite 的 `unable to open database file`（全库核对七 中-8）。不想管宿主权限可把 compose 的 bind 挂载换成 named volume（Docker 会用镜像内 `app:app` 的目录初始化）。
- 多阶段构建：Node 构建 `web/dist` → Python 3.11-slim 运行时，可编辑安装保持 `src/ + prompts/ + web/dist/` 布局（控制台资源按此解析），非 root 运行、仅 `data/` 可写，`/health` 健康检查。`prompts/agents.yaml` 与评测数据集随 wheel/sdist 分发（落在 `myagent/assets/`，`utils.resolve_asset` 按 CWD 相对优先 → 包内副本兜底；wheel 直装、非仓库根启动均可找到）
- 注入配置：`MYAGENT_*` 写入 `.env` 后启用 compose 里 `app.env_file`（或 `--env-file .env`）。
- 可选组件按 profile 拉起：`--profile redis`（共享限流/应答缓存）、`--profile postgres`（生产库），接法见 docker-compose.yml 注释。
- 需要扫描件 OCR 时把构建参数 `INSTALL_EXTRAS` 改为 `rag,data,ocr`（OCR 权重首次使用按需下载）。
- **沙箱隔离在容器内默认不成立**（全库核对七 高-1，实测 Docker 28.1.1 / Ubuntu 宿主）：`unshare -r -n -m -p -f` 被 Docker 默认 seccomp 禁止，`python_execute` 退化为"无隔离直跑"——模型代码可读 API 进程环境变量里的 LLM key、看到 `data/` 下全部数据库、直连外网。默认 compose 是零配置离线**演示**模式（无真实 key、dev key 每次启动随机），可以接受；配了真实 key 的 `MYAGENT_ENVIRONMENT=production` 部署会**拒绝启动**并打印出路，三选一：
  1. **外层隔离（推荐）**：用 gVisor（`runsc`）/ Firecracker 等运行时承载容器，并设 `MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true` 显式接受进程级降级；
  2. **给容器放行能力**：取消 compose 里 `app.cap_add` / `app.security_opt` 的注释（`cap_add: [SYS_ADMIN]` + `security_opt: [apparmor=unconfined, systempaths=unconfined]`，或 `privileged: true`）——实测这是让完整隔离在容器内成立的最低组合，但它**等于放弃容器自身的大部分隔离**（SYS_ADMIN / 无 AppArmor / 不屏蔽系统路径），只应在外层另有隔离时使用；
  3. **摘除工具**：`MYAGENT_TOOLS__DISABLED=["python_execute"]`，放弃代码执行能力。

  production 下 API 进程会设为 non-dumpable（`prctl(PR_SET_DUMPABLE, 0)`）作为纵深：即使接受降级，沙箱也读不到 `/proc/<pid>/environ` 里的 key（文件与网络仍无隔离）；需要同用户调试器 / py-spy attach 时用 `MYAGENT_TOOLS__SANDBOX_PROTECT_ENVIRON=false` 关闭。宿主机直接运行（非容器）在启用了非特权 user namespace 的 Linux 上完整隔离开箱可用。

## 配置速查

| 变量 | 说明 |
|---|---|
| `MYAGENT_LLM__API_KEY` / `BASE_URL` / `MODEL` | 主模型（默认智谱 GLM glm-4-flash） |
| `MYAGENT_LLM__STREAM_IDLE_TIMEOUT` | 流式相邻 chunk 的最大等待（默认 120s，`None` 关闭）——provider 首包后挂起按 mid_stream 失败收口，不再无限悬挂 run |
| `MYAGENT_MODELS` | 多模型表（tier/capabilities/fallbacks/价格），供路由 |
| `MYAGENT_ROUTING__POLICY` | static / complexity / cost / quality |
| `MYAGENT_AUTH__API_KEYS` | API Key → 角色/权限；每把 key 可带 `tenant` 字段（短 slug，`[A-Za-z0-9_.-]{1,64}`）声明其租户归属——该 key 的一切知识检索/入库/删除都限定在租户内（多租户检索隔离） |
| `MYAGENT_AUTH__JWT_SECRET` | 启用 JWT **校验**（接受外部签发的 Bearer token；平台不提供签发端点——签发方是你们的身份服务）；token 可选 `tenant` claim 声明租户（非字符串或不合法 slug 拒绝令牌） |
| `MYAGENT_MCP_SERVERS` | MCP 服务器清单（stdio/http） |
| `MYAGENT_TOOLS__TAVILY_API_KEY` | 启用联网搜索 |
| `MYAGENT_DATABASE_URL` | SQLite（默认）/ PostgreSQL |
| `MYAGENT_MEMORY__*` / `CONTEXT__*` / `CACHE__*` / `AGENT__*` | 记忆/上下文预算/缓存/预算与审批策略 |
| `MYAGENT_RETRIEVAL__*` | 混合检索：`FUSION`（rrf/weighted）、`RRF_K`、`VECTOR_WEIGHT`/`LEXICAL_WEIGHT`、`CANDIDATE_K`（每路召回数）、`BM25_K1`/`BM25_B`、`ROUTER`（rules=编号型查询只走词法腿，默认；off）、`MIN_SCORE`（相关度下限，0=关闭）；`REWRITE__*` 查询改写（LLM 规划一次调用产出多通道检索：`CONDENSE` 结合对话历史消解追问指代 / `DECOMPOSE` 拆子问题 / `STEP_BACK` 退一步抽象 / `HYDE` 假想文档仅向量腿，默认全关；`MAX_SUB_QUERIES`、`MAX_HISTORY_TURNS`、`TIMEOUT`（超时回落只查原问题）、`TIER`（规划模型档位，默认 small）、`CACHE_SIZE`（规划 LRU））——可按代理经 agents.yaml 的 `query_rewrite` 字段覆盖（dict 只认四个开关键，缺席跟随全局） |
| `MYAGENT_RERANK__*` | 重排：`ENABLED`（默认 false）、`PROVIDER`（llm=清单式 / cross_encoder=本地交叉编码器，后者需 `pip install -e ".[rerank]"`）、`MODEL`、`MAX_CANDIDATES`（进入重排的融合候选上限，默认 20）、`TOP_N`（重排后保留上限，缺省跟随请求 top_k）、`BATCH_SIZE`、`CACHE_DIR` |
| `MYAGENT_GROUNDING__*` | 答案级接地检查（防幻觉，默认 flag 只记录不改写）：`ACTION`（flag/annotate/block/off）、`MIN_SCORE`（接地度下限 0.6）、`MIN_SUPPORT`（单条结论词法支撑下限 0.45）、`PROVIDER`（lexical/nli/llm）、`NLI_MODEL`、`NLI_THRESHOLD`（0.5）、`REGENERATE`（未接地时带未支撑结论重问一次，默认 false）、`MAX_CLAIMS`（40）。代理分档经 agents.yaml 的 `grounding` 字段覆盖（strict/advisory/off，缺省 use_knowledge→strict） |
| `MYAGENT_RATE_LIMIT__*` / `MYAGENT_CACHE__REDIS_URL` | 限流（每分钟 general/chat 配额、每会话并发 run 上限）与应答缓存的 Redis 共享层（多副本；不可达自动回退进程内） |
| `MYAGENT_OPS_PUBLIC` | `true` 时豁免 `/metrics` `/docs` `/redoc` `/openapi.json` 的认证（仅限网关/网络隔离的可信边界，如 Prometheus 无凭据抓取）；默认 false 一律需认证 |
| `MYAGENT_ENVIRONMENT` | `development`（默认）/ `test` / `production`——production 启动时逐项拒绝不安全配置（弱 key、debug、CORS `*`、审计/限流关闭、默认沙箱目录、弱 JWT secret），**生产部署必须显式设置** |
| `MYAGENT_RECONCILE_RUNS_ON_STARTUP` | 启动时把上一进程遗留的 running run 收口为 failed（默认 true）；多 worker/多副本滚动发布**必须置 false**，否则会把其他存活进程正在跑的 run 误标失败 |

## 已知边界

- 引用溯源与接地检查（`MYAGENT_GROUNDING__*`）：词法层对强改写（同义换句且低词面重叠）会误报"支撑不足"——需要更准的判定时启用 `PROVIDER=nli`（本地 NLI，数字核对照常）或 `llm`（chat 模型评审）；默认阈值 `MIN_SUPPORT`/`MIN_SCORE` 未经真实语料校准，接入业务前先用自带评测集验证；NLI 默认模型的中文准确率以模型卡 XNLI 数字为准，短句蕴含判断需业务语料复核
- 语义缓存命中的回答直接回放（不重新接地）——KB 更新依赖既有失效机制（KB 变更清缓存）兜底；跨轮（多轮会话）来源编号不保证稳定——每轮重新编号，映射随每条消息的 citations 自带
- `annotate`/`block` 对正文的改写发生在 `message.completed` 之后：已流出的 delta 无法撤回，控制台以 `grounding.checked` 的最终正文整段替换（与输出护栏同一边界，见「安全设计」）
- 评测的 `must_abstain` 断言前提是知识库确为空——有历史数据的环境会命中旧文档作答，按部署环境显式启用
- 评测质量指标（`evals/quality.py`）沿用运行期词法口径：忠实度不含用户提问词（提问算依据会垫高词面召回），无数字的结论词面召回 ≥ `MIN_SUPPORT` 即判有支撑——强改写仍需开 `use_judge` 拿逐结论双向复核；缓存命中 run 无证据台账（命中不重接地的既有边界）、审批停车未收尾的 run 不产出忠实度；`expected_answer`/`expected_sources` 与 `min_*` 阈值全可选，阈值未经真实语料校准
- RAG 检索为进程内暴力扫描：每次查询把 KB 全部块（文本+向量）读入内存做 NumPy 余弦 + BM25 融合，无 ANN 索引、无 top-k 下推——千块级 KB 适用。Qdrant 后端（`vector_store.backend=qdrant`）只把向量**存储**外置，检索路径仍是全量拉取后本地打分（无服务端检索下推），不改变该规模上限；更大规模需自行加召回下推或接带 ANN 的检索服务
- 查询改写四开关默认关：自带 `kb_multiturn` 语料上 off/+condense/+decompose 召回指标均为 1.0（天花板效应，无增益信号），condense 平均多约 7.6s/用例（真实 sensenova 端点、超时调到 30s；8s 默认超时会偶发降级）——开启前用自己的追问语料消融，并计入规划调用时延
- 多租户隔离是租户级（租户内知识库仍共享）：知识库级 ACL（属主 + 授权名单、私有知识库）尚未实现；租户轴只落在检索层——会话、记忆、缓存、限流仍按 subject，**subject 需跨租户全局唯一**（建议 `租户/用户` 命名）；Qdrant 仍是共享集合 + payload 过滤，不是每租户一集合；更换某把 key 的租户归属后建议清一次应答缓存（缓存按 subject 做键，隔离无泄露，但失效是全局的）
- 扫描版 PDF 的 OCR 依赖官方 PP-OCRv6 small ONNX 权重（首次使用自动从 hf-mirror 下载到 `data/models/ppocrv6/`，约 30MB）；纯图片型手写字/艺术字识别精度有限
- 本地 cross-encoder 重排（`MYAGENT_RERANK__PROVIDER=cross_encoder`）依赖 sentence-transformers（`pip install -e ".[rerank]"`，拉起 torch——CPU 部署建议先装 CPU 版 torch 再装本 extra）；`bge-reranker-base` 权重约 1.1GB，首次重排自动从 hf-mirror 下载到 `data/models/reranker/`，加载/推理失败自动回落融合序（60s 冷却后重试），不阻断检索

- token 计数优先 tiktoken o200k_base 精确 BPE（首次加载需联网下载编码文件，失败自动回退启发式估算——偏高约 25-45%，保守方向对上下文裁剪安全）；接真实模型时以 usage 字段为准
- 语义缓存阈值针对真实 embedding 调优（0.93）；fastembed 本地 BGE 下同样建议先离线验证命中质量
- 定价表为快照，可用 `MYAGENT_MODELS` 覆盖
- 沙箱是命名空间级隔离（user/mount/pid/net），不是 hypervisor：世界可读的系统配置（/etc 下）、只读绑定的系统目录仍在沙箱可见范围内；多租户强对抗场景需容器级隔离

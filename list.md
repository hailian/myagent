# list.md — 全库核对第七轮：优点与缺点（2026-12-02）

> 方法：先读文档（README / AGENTS.md / todo.md 六轮核对史 / list.md 五六轮 / pyproject / Makefile / Dockerfile / docker-compose / ci.yml / .env.example / prompts / datasets / examples）→ 实际执行基线 → **全库逐行读码**（`src/myagent` 全部 `.py`、`web/src` 全部源码、基础设施文件）→ 对每条候选用脚本亲手复现（`.venv/bin/python -I`，脚本在 `/tmp/audit7/exp*.py`，仓库零改动，仅新增本节）→ 真实 uvicorn 黑盒 → **真实 Docker 镜像黑盒**（`docker build` 项目 Dockerfile，默认运行时选项起容器，经 `POST /api/v1/tools/python_execute/invoke` 探测）。
> 标注：**【实测】**=亲手运行复现；**【读码】**=逐行读码确认机理、未运行复现。读码后经实测**不成立**的候选一律剔除并如实记录（见第四节），未复核的推测不写入本文件。
> 如实声明：本轮未使用并行审查代理，所有条目均由主审亲自读码 + 复现。Docker 相关结论基于本机 Docker 28.1.1 的默认 seccomp 配置（未改 `--security-opt`/`--cap-add`），不同运行时的默认配置可能不同；PostgreSQL 相关条目因 venv 未装 asyncpg **只做读码**。
> **修复状态（2026-12-02/03）**：以上全部条目（高 1 / 中 10 / 低 11 含死代码）已修复并逐项提交（22 笔：清单 1 笔 + 修复 21 笔，每条标题后附修复 hash）；全部新回归测试先放到修复前源码上复跑确认失败，其中 3 处初版测试在复查中返工（中-1 会话锁内收口即死锁、中-3 UploadFile 桩迁移 FastAPI 子类、中-6 沙箱 1.5s 窗口在旧码上也通过改为放行文件门控）。修复后基线：**505 用例全绿**（21 个测试文件，禁网口径）、ruff 全绿、前端 vitest **84 用例** + eslint + build 全绿、`make coverage` 禁网 **91.4% ≥ 78**。编号为本轮独立，与前两轮无引用关系。

# 能力缺口清单：对照面试题十二问（2026-12-15）

> 方法：三路并行只读探查（架构/工具体系、RAG/评测/可观测、前端/路由/部署），逐条核实代码证据（文件:行号），结论按「已实现 / 部分实现 / 未实现」三档标注。与 12 问**已完整体现**的不在本节展开（状态机式 run 生命周期与条件迁移、HITL 审批门含原子认领与停车点续跑、Supervisor fan-out 并发调度、聊天爆炸防护（轮次上限+摘要传递）、长期记忆分层、Hybrid 检索 BM25+向量 RRF/加权和、LLM+cross-encoder 双路重排、权限 Pre-filtering 下推存储层、Pydantic→JSON Schema 双轨转换、模型路由四策略+降级链+熔断、精确+语义双缓存、评测体系、多租户隔离、双后端接口抽象、离线零配置 DemoLLM）。以下为**未体现或有硬缺口**项。
> **修复状态（2026-12-15/16）**：以下 #1–#19 已全部修复，每项一笔提交（代码 + 回归测试 + CHANGELOG 条目同笔；「2026-12-15/16 list.md 面试缺口修复批（#N …）」条目末尾附修复 hash）。#12 编排画布顺带修复注入计划的语义缺陷：显式计划复用续跑快照入口被误判成审批恢复（无依赖步骤收到"已获批准并执行完毕"恢复话术、不发 plan.created）（e507f41）。修复后基线：**771 Python 用例**（769 通过 + 2 条环境性跳过）+ 前端 vitest **150 用例**全绿，ruff / eslint / build 全绿。

## 模块一：架构

1. **DAG 工作流编排——未体现**：PlanExecute 是纯顺序线性计划（`core/agents/loops.py::_parse_plan` 返回无 `depends_on` 的步骤数组，PLAN_PROMPT 明确"依赖用顺序表达"）；Supervisor fan-out 只是同层无依赖并发，无跨层依赖图。唯一的图在可选集成 `integrations/langgraph_adapter.py`（固定 ReAct 双节点拓扑），不构成平台内 DAG 能力。
2. **多智能体目标冲突仲裁——未体现**：资料冲突时只有 kb_qa persona 一句自然语言规则，无投票/优先级/冲突检测机制。
3. **职责边界机制化 + 上限可配置——部分**：子代理可达范围仅 supervisor prompt 一行 roster（截断 60 字符）；`max_handoffs=3`、`max_parallel=4` 硬编码不可配。
4. **Agent 间共享黑板（读写型全局状态）——部分**：子代理只共享只读 EvidencePool 与 LoopBudget，会话各自独立副本互不可见（docstring 明确）；`ToolContext.scratchpad` 是工具层 working memory。
5. **每步工具调用的 CheckPoint / 任意点断点续跑——未体现（关键缺口）**：恢复能力精确锚定"审批停车点"（scratchpad 快照 + 会话历史 + 预算续算）；非审批态崩溃只能由 `reconcile_orphan_runs` 整 run 置 failed。工具结果已全量落 `run_events` 表（TOOL_CALL/RESULT+seq），基于事件流重建执行状态成本最低。

## 模块二：工具体系

6. **前端 JSON Schema 动态表单渲染——未体现**：`GET /api/v1/tools` 的 `describe()` 已返回完整 `parameters`，但前端 `web/src/api.ts` 的 `ToolInfo` 类型不带 parameters 字段，ToolsView 用裸 JSON textarea 调试。
7. **工具调用幂等机制——未体现（关键缺口）**：仅 ReAct system prompt 一句自然语言约束（"同一工具同样参数不要重复调用"），靠模型自觉；`idempotent_hint` 注解无人消费；`core/cache.py` 是**答案**缓存且明确排除工具路径（仅 budget.tool_calls==0 纯对话才写）。可重试/不可重试错误的区分已具备（`llm/resilient.py::is_retryable`），缺的是会话级 ToolCall 重放窗口与写操作 idempotency_key 强制。

## 模块三：RAG

8. **检索后/重排后再精细化权限过滤 + 知识库级 ACL——未体现**：权限完全依赖存储层下推（SQLite WHERE / Qdrant payload / BM25 分桶，单一强制点），无"检索后生成前二次校验"层；知识库级 ACL（属主+授权名单）README 自认为已知边界，隔离仅到租户级。
9. **chunk 级增量同步（hash/版本对比 + 局部 upsert）——未体现（关键缺口）**：文档修改实为文档级"删旧重插"（`replace_existing=True` 先 `_delete_same_title` 再全量重分块/重嵌入）；chunks 表无 hash/version 列，无内容 diff；upsert 通道与 BM25 索引增量维护已具备，加版本列 + 段落 diff 即可升级。

## 模块四：全栈前端

10. **单步 Prompt 调试视图——未体现**：RunsView 时间线展示事件 data（tool args/result、message 正文、检索命中），但**发送给模型的完整 messages/system prompt 不展示**（前端无消费该数据的组件）。
11. **引用"原文高亮"联动——部分**：`[n]` 角标、悬停 tooltip、点击滚动到来源条目完整；后端句级 spans（`provenance.resolve_citations` 回填）前端未消费——无基于原文偏移量的高亮联动。
12. **DAG 可视化拖拽编排界面——未体现**：无独立编排配置 UI（Agent 注册表只读展示）；配置走 agents.yaml 热加载 + admin 刷新端点。与缺口 1 联动。

## 模块五：模型接入

13. **KV 缓存 / 前缀缓存主动实现——未体现**：仅被动计费（`Usage.cached_tokens` + `pricing.py` cached_input 折扣价）；`openai_compat.py` 无 prompt_cache/cache_control 主动标记。
14. **chat 批量推理聚合——未体现（低优先级）**：仅嵌入层有 batch_size 分批。

## 模块六：私有化/SaaS

15. **Helm chart / K8s manifests——未体现**：Docker + compose（可选 postgres/redis profile）已有；全仓无 helm/chart/values.yaml/k8s 目录。配置已全 env 化（`MYAGENT_*`，嵌套 `__`），Helm values 可直接映射。
16. **离线打包脚本——未体现**：OCR/重排权重仅文字指引预下载；无镜像导出/离线 bundle 脚本。

## 模块七：评测与可观测

17. **完整 Prompt 输入快照——未体现（关键缺口）**：用户输入、检索原文（RETRIEVAL 事件含 citations 全文）、模型输出均有事件级落库，可近似重组，但无原始拼装快照。补法：事件协议加 `llm.request` 事件（最终 messages），走 EventEmitter 三消费者（SSE/持久化/评测回放）自然贯通。
18. **OTel 全链路 LLM span——部分**：OTel 桥可工作，但只导出 run 总 span + tool.\* 子 span，无 LLM 子 span（docstring 声称有、代码无分支）；`runs.trace_json` 列存在但从不写入（README 已知边界）。
19. **seed 固定 + 指标完善——部分**：temperature 可配（judge/接地复核固定 0.0）；seed 仅能经 model spec extra_body 透传，ChatParams 无字段。Prometheus 为自研计数器（非 prometheus_client 库）；"工具调用失败率、RAG 引用命中率"事件级数据已有，可提成一等指标接告警。

## 补缺优先级建议

| 优先级 | 缺口 | 理由 |
|---|---|---|
| P0 | #7 工具幂等、#5 任意点 Checkpoint、#9 chunk 级增量、#17 Prompt 输入快照 | 面试高频痛点，改动面可控（事件流/注册表/版本列均已就绪） |
| P1 | #1 DAG 编排、#6 前端 JSON Schema 表单、#8 知识库级 ACL | 架构选型与可视化的显性展示点 |
| P2 | #13 原文高亮、#2 冲突仲裁、#3 职责边界、#4 黑板、#15 Helm、#16 离线包 | 增强项，persona/打包现有基础可复用 |
| P3 | #14 chat 批推理、#19 seed 与指标 | 锦上添花 |

---

## 基线复核（全部属实）

- `make lint` 全绿；`pytest` **445 用例全绿**（禁网口径 `MYAGENT_TEST_NET_BLOCK=1`）；`make coverage` 禁网 **90.56% ≥ 78**；前端 vitest **78 用例** + eslint + `tsc -b && vite build` 全绿——与 README / AGENTS.md / todo.md / list.md 的数字一致，无漂移。

---

## 一、优点（均经代码或实测核对属实）

1. **分层与协议纪律属实**：fastapi/starlette 的 import 只出现在 `server/{app,deps,routers}.py`，`core/ rag/ tools/ db/ security/ evals/ observability/ integrations/ runtime/` 命中 0 处；`AgentEvent(` 在 `core/events.py`、`db/repository.py` 之外零构造；对模型输出取 JSON 的 6 处全部走 `utils.extract_json`，无裸 `json.loads(模型内容)`。
2. **审批原子认领属实**【实测】：停车 run 上并发 5 个 approve → 恰好 1 个成功、4 个冲突，`process_refund` 实际执行 1 次（`exp7_cancel_strengths.py`）。
3. **SSRF 私网/元数据地址拦截属实**【实测】：`127.0.0.1 / 10.0.0.1 / 169.254.169.254 / ::1 / ::ffff:127.0.0.1 / 100.64.0.1 / 0.0.0.0 / fd00::1` 解析后全部 PermissionError。
4. **宿主机（unshare 可用）文件监狱生效**【实测】：`run_python` 内仓库 `.env` 不可见、回环连接 OSError（独立 netns），可写的 `/tmp` 是带配额的 tmpfs（`sandbox.py:281-286`）。
5. **production 配置护栏属实**【实测】：`Settings(environment="production")` 未显式配置 API keys 即拒绝启动。
6. **前两轮修复抽查落地**：422 明细不再回显超长输入【实测：24001 字符 content → 响应 861 字节】；`_open_verified` fd 复核、`_read_bounded` 读侧 4MB 上限、OCR `RLock`、`is_deterministic_failure`、`_safe_workspace_name`、KB 变更失效缓存、取消 emitter `keep` 覆盖全历史，均真实在码。
7. **测试纪律有机制保障**：`tests/conftest.py` autouse 清空全部 `_KEY_FALLBACKS` 变量 + `MYAGENT_TEST_NET_BLOCK` 进程级禁网钩子；CI 跑 `make coverage`，`fail_under` 真正生效。
8. **文档基线诚实**：全部数字（445 / 78 / 90.5%）与实现一致；「已知边界」对流式护栏不可撤回、RAG 暴力扫描的声明属实。

---

## 二、缺点

### 🔴 高（安全 / 生产可用性）

**高-1 README 推荐的 Docker 部署路径上，Python 沙箱完全无隔离：模型代码可读 API 进程环境变量（含 LLM key）、看全库数据库、直连外网**【实测·真实镜像黑盒】 —— 已修复（2e8e278）
`python_execute` 的网络命名空间与文件系统监狱都依赖 `unshare`（`tools/sandbox.py:391-404`）。默认 Docker 的 seccomp 配置禁止该系统调用：在项目自己的基础镜像 `python:3.11-slim` 里，root 与 uid 1000 执行 `unshare -r -n true` 均为 `Operation not permitted`。`sandbox_isolate_*=auto` 于是静默降级（仅两行 WARNING 日志）为"直跑 + 仅进程级 rlimit"。用项目 Dockerfile 构建镜像、按 `docker-compose.yml` 的等价参数（无 `security_opt`/`cap_add`）起容器后实测：① `python_execute` 内 `open('/proc/1/environ')` 读到 `MYAGENT_LLM__API_KEY=sk-…`（API 进程与沙箱同为 `app` 用户，环境变量清洗形同虚设）；② `/app/data/myagent.db`（全部会话/run/审计）、`knowledge.db`、`memory.db` 可见；③ 无 netns——沙箱内 `urlopen('https://example.com')` → 200、`https://open.bigmodel.cn/api/paas/v4/` → 401（可达，泄露的 key 可直接使用）。README「安全设计」（`README.md:144`）声称的"四重命名空间 + 文件系统监狱"在「Docker 部署」（`README.md:164-173`）路径上不成立，且文档对此只字未提。`python_execute` 为 WRITE 级默认免审批，上述读取与外联不需要审批即可发生；同理任何持 `kb:write` 的 editor 入库一篇带指令的文档就构成让模型自发调用的注入面（这一步依赖模型是否就范，本轮未做真实模型验证，读码推断）。同样降级也发生在所有禁用非特权 user namespace 的容器/主机上。修复方向：① production 环境下 `unshare` 不可用时拒绝启动或强制摘除 `python_execute`（fail-closed，而非告警后放行）；② README「Docker 部署」写明该限制及所需运行时选项（并说明开启 userns 本身会削弱容器隔离，生产应选 gVisor/Firecracker）；③ `/proc` 挂载加 `hidepid=2` 作为纵深。

### 🟡 中

**中-1 `start_run` 后台任务抛错时 `/chat` 静默挂到 600s 空闲超时，且留下孤儿会话**【实测·真实 uvicorn】 —— 已修复（4e52673）
第五轮 高-3、第六轮 高-2 用"预检 + `build_loop` 前置"堵住了两类配置错误，但 `server/routers.py:244-248` 的后台任务仍无异常出口（`add_done_callback` 只做 `_background_tasks.discard`），而 `runner.py:435-437` 的 `create_run`/`save_session` 在预检之后照样可以失败。实测：令 `store.create_run` 抛 `RuntimeError`（模拟 `database is locked`）→ `POST /chat` 返回 200 `text/event-stream`，**4 秒内 0 帧**（连 keepalive 都没有），`GET /runs` 为空，`create_session` 已先期落库留下空会话。两轮都列过的修复方向——"把后台任务异常作为 `run.failed` 帧下发"——仍未实现。修复：`add_done_callback` 里取 `task.exception()`，向 `queue` 推一帧合成的 `run.failed` 后结束流；失败时回滚新建会话。

**中-2 应答缓存键不含会话/历史：依赖上下文的追问在全新会话被原样回放旧答案**【实测】 —— 已修复（da3979e）
`core/cache.py:253-256` 的 key 只有 `subject + agent + 规范化文本`；`runner.py:623-625` 在循环前查缓存，模型零调用。实测（`exp1_cache_context.py`）：会话 1 中「退货要多久」→「那换货呢」得到上下文相关回答；同用户**全新会话**首条直接发「那换货呢」→ `cache.hit`，旧回答原样回放并写入新会话历史，LLM 新增调用 0 次。凡"继续 / 详细说说 / 那第二个呢 / 是的，确认"类追问都会命中（同用户在别的会话里对别的话题说过同一句话即可）。缓存默认开启（`cache.enabled=True`），影响全部无工具调用的多轮回答。修复：key 加入会话历史哈希，或仅在会话无历史（首条消息）时读写缓存。

**中-3 `/kb/ingest/file` 先把整个上传读进内存、再比较 20MB 上限**【实测·真实服务进程】 —— 已修复（219c2ca）
`server/routers.py:523-525`：`data = await file.read()` 在 `len(data) > 20_000_000` 之前，服务端无请求体上限。实测以 256KB 分块流式上传 120MB：返回 413，但服务进程 `VmHWM` **105MB → 228MB（+123MB）**——拒绝发生在物化之后。持 `kb:write` 的请求体多大，内存就涨多大。修复：先读 `UploadFile.size`（Starlette 在落盘阶段已知）再 `read()`，或 multipart `max_part_size`。

**中-4 `MYAGENT_TOOLS__ENABLED/DISABLED` 是死配置：运维关不掉任何工具**【实测】 —— 已修复（730cbc3）
`config.py:211-212` 的 `ToolsSettings.enabled/disabled` 全仓零消费方（`build_tool_registry` 不读）。实测设 `MYAGENT_TOOLS__DISABLED=["python_execute","http_request"]`、`MYAGENT_TOOLS__ENABLED=["calculator"]` → 仍注册 18 个工具，`python_execute` 直调照常执行。同批死配置：`MYAGENT_AGENT__MAX_STEPS`（`config.py:183`，实际生效的是 spec 的 12）、`MYAGENT_MEMORY__EXTRACT_TIER`（`:171`，`_small_llm` 写死 small）。运维按配置名以为已关闭沙箱/外联工具，是安全预期落空。修复：`build_tool_registry` 接线 enabled/disabled，或在校验期对无消费方的配置报错。

**中-5 supervisor 路径停车后被取消：闭合消息在父会话里是孤儿，模型下一轮看不到"已取消"**【实测】（第三轮补遗-22 修复对该路径无效） —— 已修复（bf4663d）
`_cancel_parked` 把闭合 `tool` 消息追加到父会话（`runner.py:1296-1309`），但顺序转交的子代理转写只活在 `sub_state.messages`（`loops.py:776-779`），父会话里从没有对应的 `assistant(tool_calls)` 请求。实测（`exp2_plan_supervisor.py`）：停车→取消后父会话消息为 `[user, tool(process_refund)]`；下一轮经 `sanitize_for_provider`（`core/llm/base.py:263-264`）孤儿被整条丢弃，模型看到的序列是 `system, user(退款请求), user(新问题)`——"该操作已被用户取消"对模型不可见。补遗-22 用真实模型实证过的"被取消的危险操作被重新发起"在 supervisor 路径原样成立。修复：顺序转交时像 `_execute_step` 一样把子代理协议消息镜像进 `state.messages`，或取消时把闭合消息并回 scratchpad 转写。

**中-6 `python_execute` 在默认线程池里同步轮询等待：并发沙箱饿死全部同步工具**【实测】 —— 已修复（e633e99）
`run_python` 的等待循环（`tools/sandbox.py:582-596`，`time.sleep(0.05)` 轮询）跑在调用线程，而 `FunctionTool.execute`（`core/tools/base.py:212`）用的是 asyncio 默认线程池 `min(32, cpu+4)`。本机 4 核 → 8 个线程：8 个会话各跑一个 6 秒沙箱时，`calculator("1+1")` 延迟 **1.2ms → 4.2s**（`exp5_loop_executor.py`）。2 vCPU 的容器只有 6 个线程，`calculator`/业务工具/嵌入/向量库/记忆的 `to_thread` 全部排队，单个会话 3 个并发 run × 数个会话即可触发。修复：`run_python` 改 `asyncio.create_subprocess_exec` + 异步读管道，或给沙箱单独的有界执行器。

**中-7 取消 run（或工具超时）不终止在途沙箱：模型代码继续跑到自然结束，照常写工作区**【实测】 —— 已修复（012de0d）
`asyncio.timeout` / `task.cancel()` 只取消 `await to_thread(...)`，线程与子进程不受影响；`run_python` 的循环只看溢出与自己的墙钟（`sandbox.py:582-596`），没有取消钩子。实测（`exp7b_cancel.py`）：沙箱启动 0.5s 后取消，run 状态随即 `cancelled`，但心跳文件 3s 后仍在推进，12 秒循环跑完并写出 `finished` 标记。上限是 `python_timeout + 5`（默认 65s），期间占用 CPU/内存与一个线程池槽位（与中-6 叠加），"协作式取消"对沙箱内代码不成立。修复：`run_python` 接受 `threading.Event`/`loop.call_soon_threadsafe` 通知，取消即 `_kill_tree`。

**中-8 全新 clone 跑 `docker compose up` 必失败：`./data` 被 Docker 以 root 创建，`app` 用户不可写**【实测】 —— 已修复（fd7bf57）
`docker-compose.yml:29` 短语法 bind 挂载 `./data:/app/data`，宿主目录缺失时由 Docker 以 `0:0 755` 创建；镜像内 `chown`（`Dockerfile:30`）只覆盖镜像层。`data/` 在 `.gitignore` 里，fresh clone 必然缺失。实测：`docker run -v <不存在的>/data:/app/data …` → `touch /app/data/x: Permission denied`。README「Docker 部署」的 `docker compose up -d --build`（`README.md:167`）在 fresh clone 上起不来（本机可跑只因仓库里已有 uid 1000 的 `data/`）。修复：README 加 `mkdir -p data && sudo chown 1000:1000 data` 前置步骤，或 compose 用 named volume。

**中-9 滚动摘要等辅助 LLM 调用不计入 run 预算：成本约束对它们不生效**【实测】（第一轮中-14 遗留的另一半） —— 已修复（48c9919）
`LoopBudget.add` 只在 `call_model`（`loops.py:193-206`）里调用；`LLMSummarizer`（`context_engineering.py:310-323`，`state.py:150` 接 `router.llm()`）、记忆抽取（`runner.py:906-909`）、LLM 重排（`retriever.py:302`）都直接 `llm.chat`，Token/成本不进 `run.usage`，`max_cost_per_run` 看不见。实测（`exp4b_budget.py`）：摘要 51,000 tokens + 回答 320 tokens，预算 $0.5 → 实际花费 $5.13，run `completed`，记账 $0.032。README「预算（步数/成本/墙钟）硬约束」对长会话的实际开销不成立；`/runs` 面板与评测成本断言同样低报。修复：这些调用传入 `budget` 并 `budget.add(usage)`（或在 `ResilientLLM._record` 处按 contextvar 归集到 run）。

**中-10 用户输入类错误仍落 HTTP 500（第四轮低-23"修复无效"）**【实测·真实 uvicorn】 —— 已修复（2673302）
第四轮把损坏 DOCX 的裸异常换成了 `RetrievalError`，但 `RetrievalError` 没有声明 `status_code`（`errors.py:178-180`，继承 500）。实测上传 `.exe`、损坏 `.docx`、空 `.pdf` → **全部 500 `retrieval_error`**。用户选错文件被记成服务端故障：污染 5xx 告警与 SLO，客户端无法据状态码提示用户。修复：解析/入库阶段的输入错误抛 `InvalidInputError`（或给 `RetrievalError` 加 `status_code=422`）。

### 🟢 低

- **plan_execute 步骤达到迭代上限时，"步骤结果"是最后一条工具原始输出**【实测】：`loops.py:612-639` 的循环耗尽后返回 `messages[-1].content`——那是 `tool` 消息（`"(达到步骤内迭代上限)"` 分支实际不可达）。实测 `step_max_iterations=1`：步骤结果 = `"已发货，顺丰 SF123，预计明天到达"`，run `completed`，综合阶段拿到的是裸工具输出且无人知道该步骤被截断。 —— 已修复（5b9e991）
- **`llm_judge` 条目在 CLI 与控制台被计为"失败指标"**【实测·服务端 + 读码】：后端 `aggregate` 已修（a68b488，实测 `metric_failures={}`），但 `cli.py:243` 与 `EvalsView.tsx:269-271` 的同款表达式 `!v.get("pass")` 没跟上——开启 LLM 评审后，通过的用例也显示"失败项: llm_judge"。 —— 已修复（e08be7b）
- **记忆库在切换 embedding 模型后 `recall`/`remember` 直接 `ValueError`**【实测】：`memory.py:283-287` 对不同维度的向量做 `np.dot`。知识库有 `kb-reembed` 迁移，记忆库没有对应工具；生产路径外层 `suppress` 后表现为"记忆永久失效、无报错"。 —— 已修复（1bc64a8）
- **租户式 subject 的嵌套工作区按父目录 mtime 判空闲，活跃工作区被清**【实测】：`_safe_workspace_name` 放行 `acme/bob`（`services.py:38-44`），而 `clean_workspace` 只看顶层目录 `acme` 的 mtime（`sandbox.py:739-746`）——子目录内的活动不更新父目录 mtime，2 天后任一 `python_execute` 即删掉正在使用的 `acme/bob`。 —— 已修复（13749dc）
- **`ingest_text` 的分块在事件循环上直跑**【实测】：`service.py:173` 同步调用 `chunk_with_metadata`（`ingest_file` 在 `:226-230` 已离载，两路径不一致）。2M 字符实测 131ms，心跳测得最大停顿 101ms——单次停顿不大，但与 AGENTS「CPU 密集活走 `run_sync`」的约定不符。 —— 已修复（fcd8686）
- **CLI `eval` 不落库、不打印 `eval_id`，`eval-compare` 对它永远"评测 ID 不存在"**【实测】：`cmd_eval` 走 `_build_state(with_db=False)`（`cli.py:29-32`），`save_eval_results` 不存在；报告里有 `eval_id` 但 stdout 不打印，API `/evals` 也看不到。README 列出的"CLI eval-compare"只对 API 发起的评测成立。 —— 已修复（bcd9255）
- **版本字符串漂移**【grep 实测】：控制台页脚 `myagent v0.2.0`（`App.tsx:168`）、HTTP 工具 `User-Agent: myagent/0.1`（`builtin.py:259`）vs 包版本 0.3.0——发版提交声称"版本号全量更新"漏了两处。 —— 已修复（c3bb49f）
- **PostgreSQL 列长度会在合法输入上 500**【读码】：`SessionRow.title String(200)`（`models.py:38`）而 `SessionCreate.title` 无上限（实测 5000 字符标题被接受）；`subject String(128)`（`:36`）而 JWT `sub` 无长度校验；`MessageRow.tool_call_id String(64)`（`:56`）对部分 provider 的 id 偏紧。SQLite 不强制长度，问题只在 PG 显现（venv 无 asyncpg，未实测）。 —— 已修复（41d49bd）
- **启动收口不写终态事件**【读码】：`reconcile_orphan_runs`（`repository.py:292-300`）只改 `status`，被收口的 run 在 `GET /runs/{id}/events` 里永远没有 `run.failed` 帧，按重放判断结束的消费方会一直等。 —— 已修复（8e45dae）
- **前端低项**【读码】：`KBView.tsx` 文档表格渲染全部知识库（`:200`）而标题按选中 kb 计数（`:34,184`）；评测页数据集下拉写死两项（`EvalsView.tsx:165-166`），自定义数据集无法在控制台选；历史报告的工具列恒空（`:117`，`GET /evals/{id}` 不返回 `tool_calls`）。 —— 已修复（7299f94）
- **死代码**【grep 实测，零生产调用方】：`TraceRecorder`/`Span`（`trace_json` 从未写入，README 已声明）、`NullMetrics`、`utils.safe_json_loads`/`clamp`、`redact.looks_secret`、`repository.feedback_stats`、`auth.issue_jwt`、`KnowledgeService.list_chunks`、`VectorStore.rename_document`，以及 `errors.py` 中从未 raise 的 `GraphInterrupted`/`WorkflowError`/`PlanError`/`EvalError`/`MemoryStoreError`。 —— 已修复（8848fcd）

---

## 三、设计层面的观察（非已复现缺陷，供决策）

- **`python_execute` 是 WRITE 级默认免审批**：在沙箱降级的环境里（高-1）它等价于"模型/注入方可直接执行任意 Python"，风险级定级与实际隔离强度不匹配——隔离不可用时它应是 DANGEROUS。
- **`GET /tools`、`GET /models` 对任意已认证主体开放**：零权限 key 可枚举全部工具 schema/权限名与模型定价。属平台目录信息，但与 `hide_unauthorized` 的意图相左，值得在文档里明示。
- **`POST /evals/run` 在请求内同步跑完整评测**（分钟级 HTTP 请求），无任务 id、客户端断开不取消。
- 第六轮的设计观察（fanout 停车丢兄弟报告、召回块与摘要消息的 `user → system` 交错未经真实端点回归、JWT 声明原样采信、KB 属主 ACL）本轮复核状态未变。

---

## 四、覆盖范围声明

**主审逐行读码**：`config.py`、`errors.py`、`utils.py`、`context.py`、`logging.py`、`cli.py`、`core/`（`runtime/runner.py`、`agents/loops.py`、`agents/spec.py`、`tools/base.py`、`tools/mcp_client.py`、`tools/mcp_server.py`、`events.py`、`types.py`、`context_engineering.py`、`memory.py`、`cache.py`、`guardrails.py`、`llm/{base,resilient,openai_compat,router,pricing,embeddings,fake}.py`）、`tools/`（`sandbox.py`、`builtin.py`、`sql.py`、`business.py`）、`server/`（`routers.py`、`app.py`、`state.py`、`rate_limit.py`、`ops_gate.py`、`deps.py`）、`db/`（`repository.py`、`models.py`）、`security/`（`permissions.py`、`auth.py`、`redact.py`）、`rag/`（`service.py`、`retriever.py`、`chunking.py`、`parsers.py`、`store.py`、`qdrant_store.py`、`ocr_ppocrv6.py`）、`evals/`（`runner.py`、`metrics.py`、`dataset.py`）、`observability/`（`metrics.py`、`tracing.py`）、`runtime/services.py`、`integrations/langgraph_adapter.py`；web：`api.ts`、`App.tsx`、`components/{ChatView,KBView,RunsView,ToolsView,EvalsView}.tsx`、`lib/*.ts`；`prompts/agents.yaml`、`datasets/*.json`、`examples/{data_analysis,supervisor,office}.py`、`Dockerfile`、`docker-compose.yml`、`ci.yml`、`.env.example`、`.gitignore`、`pyproject.toml`、`Makefile`。

**未覆盖（本轮未审查，不表示无问题）**：`web/src/styles.css`、`main.tsx`、`components/ErrorBoundary.tsx`、`web/src/test/*`（只运行未审读）；`examples/customer_service.py`、`examples/kb_qa.py`、`examples/mcp/*`；`tests/*`（只运行 + 读 `conftest.py`/夹具，未审读各用例）；各 `__init__.py`；CHANGELOG 正文（142KB，仅经 todo.md / list.md 的转述核对，未逐条通读）；PostgreSQL 与远程 Qdrant 的真实服务行为；OCR 模块只读码未单独运行。

**读码后经实测不成立、已剔除的候选**（留档以免下轮重复怀疑）：① 422 对嵌套/请求体级校验错误回显完整 input——实测 861 字节，第五轮低-6 修复有效；② `calculator` 幂运算先求值后判上限可被 `9**9**9**9` 拖死——内层运算先于外层检查，实际有界；③ 沙箱降级路径对回环/外联的阻断依赖 netns——本机宿主机上监狱生效，仅容器内降级（即高-1）。

> 复现脚本：`/tmp/audit7/exp1_cache_context.py`（中-2）、`exp2_plan_supervisor.py`（低"plan 步骤结果"、中-5）、`exp3_server.py`（中-1、中-10、低"judge 指标"）、`exp4_misc.py`/`exp4b_budget.py`（中-4、低"记忆维度"、"嵌套工作区"、中-9）、`exp5_loop_executor.py`（低"分块未离载"、中-6）、`exp6_upload_cli.py`（中-3、低"CLI eval"）、`exp7b_cancel.py`（中-7）、`exp7_cancel_strengths.py`（优点 2-5）；高-1 与中-8 为 `docker build` + `docker run` 手工黑盒。`/tmp` 目录随机器重启清理，脚本未入库。

---

# 附：全库核对第六轮清单（原文存档，2026-12-01 已全部修复；修复质量复查见其第五节）

> 方法：先读文档（README / AGENTS.md / todo.md 五轮核对史 / list.md 第五轮 / CHANGELOG[Unreleased] / pyproject / Makefile / ci.yml / Dockerfile / docker-compose / .env.example）→ 实际执行基线 → 核心链路由主审逐行读码 → 对每条指控用脚本亲手复现（`.venv/bin/python -I`，脚本在 `/tmp/audit6/{core,tools,rag,llm,server,web}/`，仓库零改动，仅新增本节）→ 真实 uvicorn 黑盒验证。
> 标注：**【实测】**=亲手运行复现；**【读码】**=逐行读码确认机理。未复核的推测不写入本文件。
> **如实声明**：本轮原计划 5 路并行只读审查（RAG / LLM 层 / 工具安全 / server-db / web），其中 4 路因模型账户用量上限中途失败、无文字报告；它们留在 `/tmp/audit6/` 的复现脚本由主审**逐个审读后亲自运行**并回到源码确认机理，确认成立者才写入（脚本结论与代码不符的一律剔除）。因此本轮对外围模块的覆盖是「脚本探针 + 定点读码」，不是逐行通读——**未逐行覆盖的范围见文末「覆盖范围声明」**。
> **修复状态（2026-12-01 当日）**：以下全部条目（高 2 / 中 18 / 低 16 项含合并簇）已修复并逐项提交，每条末尾附修复 hash（同簇相邻项合并提交：中-12/13/14 一笔、NaN 与工具名泄露一笔、流式解析两处一笔、LLM 杂项五小处一笔、前端低项批一笔）。两处钉住旧实现的测试随契约迁移更新（round2 监狱 mktemp → 父进程 mkdtemp、round5 fallback metrics → 外层统一记录）。修复后基线：**436 用例全绿**（20 个测试文件，禁网口径）、ruff 全绿、前端 vitest **62 用例** + eslint + build 全绿、`make coverage` 禁网端到端 **90.5% ≥ 78**。
> **修复质量复查（2026-12-02）**：对上述修复做了变异复核（全部回归测试逐条放回修复前源码）、手工端到端复跑与逐笔 diff 重读，发现并返工 6 笔（修复自身引入的回归 4 组、前端低项批三处补全、5 条空转测试修正）——方法、结果与未闭合点见**第五节**。复查后基线：**445 用例全绿**、前端 vitest **78 用例**。
> 编号说明：本节为**第六轮**独立编号（高 1-2 / 中 1-18 / 低项不编号），与下方第五轮存档无引用关系；条目中的「五 中-4」等指第五轮条目。

## 基线复核（全部属实）

- `make lint` 全绿；`pytest` **395 用例全绿**（禁网口径 `MYAGENT_TEST_NET_BLOCK=1`，19 个测试文件）；前端 vitest **54 用例** + eslint 全绿——与 README / AGENTS.md / todo.md / CHANGELOG 的数字一致，无漂移。
- 第五轮之后的 4 笔未审计提交（6a69ff7 召回块降信任位 / 6b2194b 审批人分离 / 06ae34d must_cite 收紧 / c9652e5 update_run 条件 UPDATE）逐笔核对，实现与 CHANGELOG 描述一致；其中 c9652e5 的「已删 run 不复活」在 中-1 的复现里顺带验证成立。

---

## 一、优点（均经代码或实测核对属实）

1. **分层约束真实**：`grep` 证实 `core/ rag/ tools/ db/ security/ evals/ observability/ integrations/` 下零 fastapi/starlette import（含 `mcp_server.py`）；server/ 与 evals/ 中无绕过 `EventEmitter` 自行构造 `AgentEvent` 的代码。
2. **弱模型降级路径属实**：全仓对模型 JSON 输出的解析点均走 `utils.extract_json`（裸 `json.loads` 只出现在文件/配置读取）；计划 id 非数字回退序号、Supervisor 两次纠正后从原文捞子代理名，均与文档一致。
3. **第五轮修复抽查落地**：审批恢复只放行本次批准的调用（`runner.py` 恢复路径不再预填 `ctx.approved`）；工具参数非法 JSON 回传模型自纠错（`base.py:385-395`）；`MemoryStore` 写锁 + WAL（`memory.py:156-168`）；审计按属主收窄（`repository.list_audit(actor=…)`）；停车/取消窗口全量兜底（`runner.py:646-657, 1131-1142`）；`update_run` 条件 UPDATE（中-1 复现中已删 run 行确实未复活）；空标题唯一化；`extra_body` 走 SDK 参数；均真实在码。
4. **SSRF 防护完整**【实测】：十进制 `2130706433`、十六进制 `0x7f000001`、`127.1`、`[::1]`、`[::ffff:127.0.0.1]`、`0.0.0.0`、`localhost` 全部在解析后拦截；重定向逐跳复检；钉住分支不信任 `HTTP_PROXY`；响应体有 5MB 硬上限（流式读取）。
5. **沙箱降权有效**【实测】：监狱内 `mount -t tmpfs`、`chroot`、`umount /etc`、写 `/etc`、读 `/etc/shadow`、`/proc/kcore`、写 `core_pattern`/`sysrq-trigger` 全部 EPERM/EROFS；忽略 SIGXCPU 的死循环被硬上限 SIGKILL；pidns 下 `os._exit` 绕过 atexit 也不留孤儿。
6. **终态契约主路径成立**：`stage → update_run → flush` 在首轮/恢复/失败/护栏/缓存五条路径上一致；`_persist_terminal_guarded` 对二次取消的兜底在 C1 场景下实测生效（日志 `cancel arrived during terminal write; persisting anyway`）。
7. **前端基础加固到位**【实测】：`javascript:`/`data:`/`vbscript:` 链接、iframe/object/embed/meta refresh/base/form 全部被剔除；tsc strict + `react-hooks/exhaustive-deps` 零告警；ErrorBoundary 生效。
8. **文档诚实度高**：「已知边界」如实声明流式护栏不可撤回、RAG 暴力扫描、沙箱非 hypervisor、工作区配额为前置检查；本轮所有基线数字与文档一致。

---

## 二、缺点

### 🔴 高（安全 / 生产可用性）

**高-1 沙箱工作区路径取自 `subject`：路径别名可读他会话文件，引号可注入监狱引导脚本在宿主执行命令**【实测】 —— 已修复（7c26342）
直调 `POST /tools/{name}/invoke` 不带 session_id 时，工作区名取 `f"subject-{ctx.principal.subject}"`（`tools/builtin.py:424-425`），`AppServices.workspace_for` 只做「解析后仍在沙箱根下」的包含检查（`runtime/services.py:43-50`），而 `subject` 来自 JWT `sub`（`security/auth.py:56`，原样 `str()`，无字符校验）。两个后果：① `sub="x/.."` 解析后**就是沙箱根**（包含检查对 `workspace == root` 放行），`read_file("session_<他人>/…")` 直接读到其他会话的文件；② `python_execute` 的工作区路径以字符串替换塞进 `sh -c` 引导脚本的双引号里（`tools/sandbox.py:218-220,239` ← `:339 bootstrap.replace("@WORKSPACE@", str(workspace))`），`sub` 含 `"` 即闭合引号——注入的命令在 **pivot_root 之前**执行，此时宿主全盘可见、capability 尚未降权。实测（`/tmp/audit6/tools/sbx_wsinject.py`）：`sub='x/../session_deadbeef'` → `read_file` 返回他人文件内容；`sub='q"; cat <宿主文件> > <宿主文件>; echo "'` → `run_python` 退出码 32（后续挂载失败）但 **`host marker leaked: True`**，宿主文件内容已被复制出来。**前提**：攻击者能控制自己凭据的 `sub`（外部 IdP 签发的 JWT，或管理员配置的 API key subject）——条件不常见，但一旦成立即完全绕过沙箱的文件系统隔离。修复方向：`workspace_for` 对名字做字符白名单（不合法则落到哈希目录名）；引导脚本经位置参数/环境变量传工作区（exec 行已是 `$1` 写法，可同样处理）。

**高-2 supervisor 配 `subagents: []` → 每次 /chat 留下永久 running 的孤儿 run + SSE 静默挂起**【实测（runner 级 + 真实服务）】 —— 已修复（789ec97）
第五轮 高-3 的修复只覆盖「子代理名不存在」：`apply_assets` 的校验对空列表放行（`spec.py:169-177`，`unknown=[]`），`/chat` 预检同样只查未知名字（`routers.py:196-203`）。而 `start_run` 在 `create_run` + 用户消息落库**之后**才调 `build_loop`（`runner.py:420-423`），`SupervisorLoop.__init__` 对空子代理抛 `ValueError("supervisor mode needs at least one sub-agent")`（`loops.py:705-706`）。结果与 高-3 修复前完全相同：DB 里留下 `status=running` 的 run 行，`request_cancel` 返回 False（无任务可取消、状态又不是 waiting_approval），SSE 订阅者 0 事件——`/chat` 后台任务的异常从不被下发（`routers.py:227-243` 只在队列上等，600s 内只有 keepalive）。实测：`build_registry(assets_path=<临时 yaml: supervisor.subagents: []>)`（生产装配路径）→ `/chat` HTTP 200 `text/event-stream`，4 秒内 0 事件帧；`GET /runs?session_id=` 显示 `status=['running']`；`cancel` → `{'requested': False}`；日志仅一条 asyncio 的 `Task exception was never retrieved`。连发 3 条即占满会话并发槽、此后 429，需重启（靠 `reconcile_orphan_runs` 收口）。修复方向：`/chat` 与 `start_run` 预检「supervisor 至少一个子代理」并把 `build_loop` 提到任何持久化之前；`event_stream` 用 `task.add_done_callback` 把后台异常作为 `run.failed` 帧下发（第五轮 高-3 列出的修复方向，本轮仍未实现）。

### 🟡 中

**中-1 审批端点内联执行工具期间删除会话：恢复 run 继续在已删会话上运行，并留下孤儿消息行**【实测（SQLite 仓储）】 —— 已修复（e67ae49）
`decide_approval` 的 approve 路径在 HTTP 请求内同步执行被批准的工具（`runner.py:1013-1020`），这段时间 run 状态是 `running` 但**没有任何任务登记在 `_tasks`**。此时 `DELETE /sessions/{id}`：`delete_session` 对 running run 调 `request_cancel`（`runner.py:365-367`）→ `_cancel_parked` 的条件迁移不匹配 → 返回 False → 删除照常进行。工具执行完后 `_persist_session` 发现 `get_session` 为 None，退回「`session.messages = state.messages` 后 `save_session`」（`runner.py:536-539`），而 `save_session` 对不存在的会话 UPDATE 0 行、却把全部消息行 INSERT 回去（`repository.py:121-152`；`messages.session_id` 无外键约束，`models.py:48-50`）。随后 `_execute_resumed` 任务照常创建。实测（`/tmp/audit6/core/exp_c_delete_during_approve.py`，危险工具耗时 1s）：删除后会话/run/事件行均为 0；恢复 run 结束后 **messages 孤儿行 = 6，模型在删除之后又被调用 2 次并执行了后续工具**（`get_order`）。run 行未复活（c9652e5 生效），但「删会话即停 run」的语义在审批路径上不成立。修复方向：approve 执行放进可登记的任务（`_tasks`）而非请求协程；`_persist_session` 在会话已删时直接跳过。

**中-2 OCR 权重缺失时的「按需下载」路径自我死锁**【实测】 —— 已修复（43cc644）
`PPocrv6OCR._ensure_loaded` 持有不可重入的 `threading.Lock`（`ocr_ppocrv6.py:100,163`）期间调用 `_ensure_file`（`:165-166,144`），而 `_ensure_file` 的「文件不存在 → 下载」分支再次 `with self._lock`（`:122`，第四轮 低-27 为并发首下载加的锁）→ 同一线程自我等待，永久挂起、锁不再释放。这是 README / AGENTS.md 写明的首次使用路径（「首次从 hf-mirror.com 下载」）。实测（`/tmp/audit6/rag/s01_ocr_deadlock.py`，假下载、不联网）：det/rec 缺失与「仅缺 preprocessor_config.json」两种形态下线程均 `finished=False, lock_still_held=True`；换成 `RLock` 对照组即正常。修复方向：锁改 `RLock`，或把下载互斥拆成独立的锁。

**中-3 `replace_existing=True` 先删旧文档、后嵌入：嵌入失败则旧文档永久丢失**【实测】 —— 已修复（6ce026d）
`ingest_text` / `ingest_file` 都在 `embedder.embed` **之前**执行 `_delete_same_title`（`service.py:164-171, 217-225`）。实测（`s04_replace_dataloss.py`）：库中仅有「保修政策」一篇 → 以同标题入库且嵌入端点瞬时不可用（`LLMError`）→ 请求 503，`list_documents` 为空、`stats {'documents': 0}`；`ingest_file` 路径同样。`replace_existing` 是默认值，控制台/CLI 的常规更新操作都走这条路。修复方向：先嵌入成功再删旧写新（或写入临时文档 id 后原子替换）。

**中-4 沙箱输出无读取上限：父进程把 stdout/stderr 全量物化后才截断**【实测】 —— 已修复（daa6e05）
`run_python` 用 `process.communicate()` 收集全部输出（`sandbox.py:447-457`），`python_execute` 之后才 `truncate_text(…, _MAX_OUTPUT_CHARS)`（`:570-572`）。实测（`sbx_output.py 300`）：子进程 1.9s 写出 300MB stdout，**API 进程峰值内存 40MB → 899MB**，最终返回 20035 字符。默认 `python_timeout=60` 下模型代码一行 `while True: sys.stdout.write(...)` 即可把 API 进程 OOM。与第三轮 中-12（http_request 同类问题）同族。修复方向：`communicate` 前对管道做字节上限（读侧截断并杀进程），或 `RLIMIT_FSIZE` 之外限制输出量。

**中-5 只读 SQL 单行巨值先物化进内存再截断**【实测】 —— 已修复（4b4f5ce）
`fetchmany` 把整行取回（`sql.py:86-87`），`_jsonable` 的 4096 字符截断发生在其后（`:92,111-117`），连接未设置 `SQLITE_LIMIT_LENGTH`（默认 1e9）。实测（`/tmp/audit6/tools/sql_mem.py`）：`SELECT hex(zeroblob(150000000))` 一行 → **峰值 RSS 32MB → 1034MB**，返回时单元格已被截到 4131 字符。editor 或被提示注入的 data_analyst 一条查询即可 OOM。修复方向：连接级 `setlimit(SQLITE_LIMIT_LENGTH, …)` + `progress_handler` 字节预算。

**中-6 `clean_workspace` 按目录 mtime 淘汰，会删掉存活会话的产物；viewer 即可触发**【实测】 —— 已修复（ce5d214）
`clean_workspace` 只按目录 mtime 保留最新 50 个（`sandbox.py:590-599`），不看会话是否存活；每次 `python_execute` 前无条件执行（`:541-544`）。目录 mtime 只在增删条目时变化——长期只在覆盖写文件的活跃会话反而是「最旧」的。实测（`sbx_clean.py`）：受害会话工作区有 `report.pdf`（目录 mtime 1 小时前）→ viewer 以 51 个会话名调 `list_dir`（只需 `tool:invoke:read`，`workspace_for` 的 `mkdir` 即建目录）→ 任意一次 `python_execute` 后 `report.pdf` 被删除、受害会话随后读文件报 FileNotFoundError。修复方向：只清理已不存在会话对应的目录（查会话表），或按目录内最新文件 mtime 排序。

**中-7 `root_path` 子路径部署下，运维端点门卫与限流中间件整体失效**【实测（进程内 ASGI）】 —— 已修复（6e68ba2（低：/docs/oauth2-redirect 同笔））
`OpsAuthGateMiddleware` 用 `scope["path"] not in GATED_PATHS` 精确匹配（`ops_gate.py:28`），`RateLimitASGIMiddleware` 用 `scope["path"].startswith(self.api_prefix)`（`rate_limit.py:178,211`），都不剥 `root_path`；而 Starlette 路由层会剥。实测（`/tmp/audit6/server/mw_probe.py` I 节，`TestClient(app, root_path="/pfx")`，auth 开启）：未认证 `GET /pfx/metrics` → **200**（45B 指标正文）、`/pfx/openapi.json` → 200（21KB schema）、`/pfx/docs` → 200；带 key 的 `/pfx/api/v1/agents` 请求前后限流桶快照不变（未计入任何桶）。CLI 未暴露 `--root-path`，但 `uvicorn --root-path` + 不剥前缀的反代是常见子路径部署方式。修复方向：两个中间件改用 `get_route_path(scope)`（或同时匹配带/不带前缀）。

**中-8 停车 run 被取消时，终态事件只推流、不落 `run_events`**【实测（SQLite 仓储 + 真实服务）】 —— 已修复（dfb3b46）
`_cancel_parked` 新建 emitter、`stage(RUN_CANCELLED)` 后直接 `update_run(run)`（此时 `run.events` 未包含该事件）再 `flush`（`runner.py:1229-1239`）——其他所有终态路径都先 `run.events = self._collect_events(run, loop)` 再落库，唯独这里漏了。实测：取消停车 run 后 `GET /runs/{id}/events` 返回 `status=cancelled` 但事件末尾是 `approval.required`，**无 `run.cancelled`**；README 声明的断线重放通道对这条终态永远缺最后一帧（控制台靠 status 收场，API/审计/评测消费方看不到）。另外该路径的 `update_run` 无 `_persist_terminal_guarded` 兜底：DB 写失败时状态已由条件迁移置为 cancelled，但 `finished_at`/`pending_call` 不更新且终态帧不投递，SSE 订阅者要等到 600s 空闲超时。修复方向：与 `_write_cancelled_terminal` 同款（collect 后经 guarded 持久化）。

**中-9 知识库文档更新/删除后应答缓存不失效；缓存命中路径 citations 恒为空**【实测】 —— 已修复（323d448）
应答缓存键只含 `subject+agent+query`（`cache.py:253-256`），全仓只有 `refresh-assets` 与手动端点调用 `invalidate`；`/kb/ingest/*`、`/kb/documents/{id}` DELETE、`/kb/reembed` 都不失效缓存。对知识以「召回块」注入（非工具调用）的 `kb_qa`/`customer_service`，run 的 `tool_calls == 0` → 回答落缓存（`runner.py:859-870`）。实测（`/tmp/audit6/core/exp_f_cache_kb_stale.py`）：同一问题第 1 次返回「7 天内申请」并带 1 条引用；更新知识库文档后第 2 次仍返回旧答案、`citations=0`、知识库检索次数停在 1（事件只有 `cache.hit/message.completed/run.completed`）。缓存命中路径硬编码 `"citations": []`（`runner.py:604`）——严格引用代理的命中回答只剩正文里的 `[n]` 标记、没有来源列表。修复方向：KB 变更（入库/删除/重嵌入）后失效相关 agent 的缓存；命中时回放缓存的 citations。

**中-10 上下文溢出被当作可重试错误：同一超长请求原样重试 + 走 fallback + 计入熔断**【实测】 —— 已修复（e67ae49）
`LLMContextLengthError.retryable = True`（`errors.py:119-124`，语义是「压缩后可重试」），`is_retryable` 对所有 `LLMError` 直接读该标志（`resilient.py:74-81`）→ 400 上下文溢出这种**确定性**失败被当成瞬时故障。实测（`/tmp/audit6/llm/r1_context_overflow.py`）：一次超长请求 = 主模型 3 次 + fallback 1 次；**两次超长请求后主模型熔断器 open**，后续正常请求被跳过主模型直接走 fallback（60s）。单个用户发两条长消息即可让全站流量切到备用模型。修复方向：`is_retryable` 对 `LLMContextLengthError`/`LLMUnsupportedParamError` 显式返回 False，且不计入熔断。

**中-11 跨源重定向仍转发 `X-Api-Key` / `X-Auth-Token` 等自定义认证头**【实测】（五 中-4 的残余） —— 已修复（e67ae49）
跨源剥离清单固定为 `authorization, cookie, proxy-authorization`（`builtin.py:283-286`）。实测（`/tmp/audit6/tools/http_ssrf.py` 3 节，回环双端口靶机）：A → 302 → B，B 收到完整 `X-Api-Key: SECRET-APIKEY` 与 `X-Auth-Token: SECRET-XAUTH`。`X-Api-Key` 是最常见的 API 认证头之一。修复方向：跨源时改为「白名单保留」（Accept/Content-Type/User-Agent 等之外一律剥）或按键名 `/key|token|auth|secret|sign/i` 剥。

**中-12 前端：切换会话后 `runIdRef` 不清，「停止」取消的是旧 run**【实测】 —— 已修复（e67ae49）
`runIdRef` 只在为空时写入（`ChatView.tsx:171`），只在「本流仍持有流槽位」时清空（`:242-251`）；`openSession`（`:89-92`）与「断开」（`:339-340`）把 `abortRef` 置空后旧流的 finally 跳过清理，`send` 起始也不重置 → 下一次 run 的 id 写不进 ref。实测（`/tmp/audit6/web/chatview.test.tsx`）：A 流式中切到 B → B 发送 → 点「停止」→ 请求打到 `/api/v1/runs/run_A/cancel`，B 的 run 服务端继续跑而 UI 已显示停止。修复方向：`send` 起始与两处置空处同步 `runIdRef.current = ""`。

**中-13 审批卡会被同一条流的后续事件复活；deny 决策还会渲染出一张「执行 None」的卡**【实测（服务端事件 + 前端用例）】 —— 已修复（e67ae49）
服务端：deny 用 `approval.required` 事件类型携带 `{"tool_call_id", "decision": "denied"}`（`runner.py:1063`，`tool`/`arguments` 缺省）。前端：`pending` 是流级闭包变量，命中 `approval.required` 即赋值且**从不清空**（`ChatView.tsx:151, 198-202`），之后每帧 `if (pending) setApproval(pending)`（`:218`）。组合效果：① 批准后 800ms 定时器清掉的卡，在同一条流的下一帧（`tool.result`/`message.delta`）立即重现，直到流结束；再点批准/拒绝必 409。② 拒绝后事件回传，卡片以 `tool='None' args='null'` 的形态挂到流结束。实测：服务端 `approval.required` 事件数 = 2，第二条 `{'tool': None, 'decision': 'denied'}`；前端用例「批准 1s 后卡消失 → 推一帧 tool.result → `.approval` 重现：true ⚠ 需要人工审批：执行 process_refund」。修复方向：deny 改用独立事件类型（或前端按 `decision` 分支）；前端 decide 成功后 `pending = null`，`approval.required` 只对无 `decision` 的事件建卡。

**中-14 输入法组合态的 Enter 把拼音半成品直接发送**【实测（jsdom）+读码】 —— 已修复（e67ae49）
`ChatView.tsx:508-513` 与 `KBView.tsx:155` 的 onKeyDown 只判 `event.key === "Enter" && !shiftKey`，不看 `isComposing`/`keyCode 229`。Firefox、Safari 选词确认的回车冒泡为 `key === "Enter"`（Chrome 发的是 `Process`，不受影响）。实测：`keyDown{Enter, isComposing:true}` → `/api/v1/chat` POST 1 次、textarea 被清空。对中文用户这是高频路径。修复方向：`nativeEvent.isComposing || keyCode === 229` 直接 return。

**中-15 Qdrant 后端：全新部署与「重启后换嵌入模型」的错误路径是裸异常 → 500**【实测】 —— 已修复（e67ae49）
实测（`/tmp/audit6/rag/s06_qdrant.py`，qdrant local 模式）：chunks 集合尚不存在的全新部署上，`store.all_chunks()/stats()/dim_histogram()`、`POST /kb/search kb=default`、`stats`、`/kb/reembed` 全部抛裸 `ValueError: 'Collection myagent_chunks not found'`（`kb=None` 检索与 `list_documents` 正常）；进程重启后换嵌入模型入库，抛裸 `ValueError: Vector dimension error`——而「同进程内换模型」走的是可操作的 `RetrievalError`（含 kb-reembed 指引）。对照 AGENTS.md「可选依赖/后端要给可操作报错」。修复方向：集合不存在视为空库（惰性创建），维度守卫在 `add_chunks` 层统一映射为 `RetrievalError`。

**中-16 全库合并 BM25 索引首建与并发入库的竞态：新文档在跨库检索里永久缺席**【实测】 —— 已修复（e67ae49）
`_index_new_chunks` 对全库视图的判断 `if self._all_indexed and self._all_index is not None` 在**全库锁之外**（`service.py:136-138`）；若此刻 `_ensure_all_index` 正在首建（已读完 store 快照、仍在 `_build_all`，`:86-102`），判断为 False → 新块不入全库索引；首建完成后 `_all_indexed=True`，新块再也进不来。第五轮 中-2 的 per-KB 锁只覆盖了单 KB 视图。实测（`/tmp/audit6/rag/s03_all_index_race.py`）：store 31 块 / 单 KB 索引 31 / 全库索引 30；`search(kb=None)` 命中不到新文档，重复检索不自愈。触发条件是启动后首次跨库检索与入库并发。修复方向：全库分支整体移入 `_ALL_INDEX_KEY` 锁内判断。

**中-17 文件工具的 `resolve()` 与 `open()` 之间有 TOCTOU：并发换成符号链接即可读宿主文件**【实测（概率性复现）】 —— 已修复（e67ae49）
`resolve_in_sandbox` 先 `resolve()` 做包含检查（`builtin.py:408-415`），`read_file` 随后才 `is_file()`/`read_text()`（`:429-436`）——两步之间路径分量可被替换。工作区对沙箱是 rw bind 挂载，`python_execute` 里的代码可以创建指向宿主的符号链接；文件工具本身在 API 进程里解析。实测（`/tmp/audit6/core/exp_j_symlink_race.py`，线程模拟翻转方：`flip` 在「目录」与「→ /etc 的符号链接」间切换，同时直调 `read_file("flip/hostname")`）：4000 次中 **20 次返回 `/etc/hostname` 的内容**（854 次被越界拒绝、3126 次其他错误）。editor 同时直调 `python_execute` 与 `read_file` 即可读到服务用户可读的任意宿主文件（仓库 `.env`、数据库）。修复方向：`os.open` 后对 fd 做 `fstat`/`readlink("/proc/self/fd")` 复核，或逐分量 `O_NOFOLLOW` 打开。

**中-18 知识库上传的 20MB 上限按压缩后字节计：高压缩比 DOCX 解压放大后 OOM**【实测】 —— 已修复（e67ae49）
`/kb/ingest/file` 只检查上传字节数（`routers.py:501-503`），`_parse_docx` 把整个 `document.xml` 交给 python-docx 物化（`parsers.py` DOCX 段），`_clean(…)[:MAX_DOCUMENT_CHARS]` 的截断发生在全量解析之后。实测（`/tmp/audit6/core/exp_k_docx_bomb.py`）：压缩后 **0.28MB** 的合法最小 docx（document.xml 解压 ~240MB）→ 解析成功但耗时 17.5s、峰值内存 +211MB；按同样压缩比，20MB 上限内可造出 ~17GB 的 XML。持 `kb:write`（默认 editor）一次上传即可打爆 API 进程。修复方向：解压时按未压缩字节设上限（zip 条目 `file_size` 预检 / 流式读取 + 字节预算）。

### 🟢 低

- **沙箱每执行一次在宿主 `/tmp` 留下一个 `.myagent-jail-*` 目录**【实测】：引导脚本的 `trap cleanup EXIT`（`sandbox.py:190`）因末尾 `exec`（`:239`）永不执行。探针：执行前 1847 个、执行后 1848 个，目录为空但不再回收（`/tmp/audit6/tools/sbx_probe.py`）。
- **OCR 加载失败后进入半初始化坏态**【实测】：`_det` 已置、`_rec`/`_table` 为 None（`ocr_ppocrv6.py:164-171`），下次 `_ensure_loaded` 因 `self._det is not None` 直接返回，`recognize_image` 抛 `AttributeError: 'NoneType' object has no attribute 'run'`，直到重启（`s02_ocr_partial_init.py`）。 —— 已修复（8433ae3）
- **工具参数 JSON 接受 `NaN`/`Infinity`，退款金额守卫被绕过**【实测】：`parse_tool_arguments` 用非严格 `json.loads`（`utils.py:204`）；`process_refund` 的 `amount <= 0 or amount > 上限` 对 NaN 全为 False（`business.py:123`）→ `订单 … 已退款 nan 元`，订单被标记已退款（`/tmp/audit6/tools/sec_probe.py`）。演示工具，但根因在平台层。 —— 已修复（b3dd459）
- **未知工具的报错把全量工具名回给低权限主体**【实测】：`"Available tools: {', '.join(self.names())}"`（`base.py:368`）不按 `hide_unauthorized` 过滤——viewer 的 schema 里只有 `get_order`，模型幻觉一个工具名后收到的错误文本却列出 `process_refund` 等全部工具（`exp_d_unknown_tool_leak.py`）。 —— 已修复（b3dd459（与 NaN 同笔））
- **护栏 `warn` 模式在 runner 层完全静默**【实测】：`Guardrail` 对象层返回 `rule=prompt_injection`，但 `_execute` 只看 `verdict.allowed`（`runner.py:559-560`）——无事件、无日志、无 run 标注（`exp_e_guardrail_warn.py`：相关日志 0 条）。五 低-5 的「warn 放行并标注规则」只停在对象层。 —— 已修复（8a50a2c）
- **`/memory` 端点不校验 `memory:*` 权限**【实测（真实服务）】：`routers.py:451-466` 无 `require`；零权限 key `GET /memory` → 200（对照 `/audit` → 403），无 `memory:*` 的 viewer `DELETE /memory/x` 通过授权门、仅在查找时 404。`memory:*` 在 `permissions.py:29` 定义后全仓无检查点（三 低-13 的同类残余）。 —— 已修复（1242e8e）
- **评测 run 以 `eval:<id>` 为主体抽取长期记忆且从不清理；`_session_locks` 只增不减**【实测】：`EvalRunner` 用一次性 subject（`evals/runner.py:49`），`_finalize_success` 照常抽取记忆（`runner.py:855-857`），`delete_session` 不触及 memory.db → 每次评测留下 `subject=eval:…` 的记忆行（实测 `delete_session` 后仍有 1 条）。`_session_locks` 全部是 `setdefault`、无删除点（`runner.py:341-488,1216`），会话删光后锁仍留着。 —— 已修复（1415d46）
- **fallback 模型仍带自己的重试层，「单次尝试」约定不成立 + 双层熔断**【实测】：`build_llm` 递归构造的 fallback 是又一个 `ResilientLLM`——503 时主 3 次 + fallback **3 次**（docstring：*Each fallback model gets a single attempt*）；两层熔断叠加后真实错误被 `no model available (circuit open)` 掩盖（`/tmp/audit6/llm/r2_fallback_recursion.py`）。 —— 已修复（a2587d7）
- **流式解析两处兼容性缺口**【实测】：① 首帧是 role-only 空 chunk 的兼容层（常见）会在用户尚未见到任何 token 时就关闭「首块前可重试」窗口——首帧后断连只请求 1 次（对照首帧前断连 3 次，`r3_empty_first_chunk.py`）；② 末帧 `"delta": null` 的兼容层触发 `AttributeError: 'NoneType' object has no attribute 'content'`（`openai_compat.py:232-233`），已收完的流被判失败。 —— 已修复（0b604d0）
- **LLM 层杂项**【实测，`/tmp/audit6/llm/r6_misc.py`】：`ModelSpec.capabilities=set()` 经 `BaseLLM.__init__` 的 `set(capabilities or {"tools"})` 变成 `{"tools"}`（`base.py:302`）；complexity 策略想要的 tier 无模型时回退到配置序第一个而 reason 仍写 `large`；`routing.{tier}_model` 绕过能力过滤（`needs_vision=True` 选到无视觉模型）；定价为 0 的模型 `known=False` → cost 策略按档位参考价、把免费模型判贵；流式 metrics 取 accumulator 的首帧 usage（逐帧累计 usage 的兼容层只记到首帧）；`OTelBridge(endpoint=…)` 在未装 OTLP exporter 时 `available=True` 但无 processor，span 静默丢弃、无告警。 —— 已修复（9c2ccc3）
- **`/docs/oauth2-redirect` 未进运维门卫**【实测】：`GATED_PATHS` 只含四个精确路径（`ops_gate.py:15`），Swagger 的重定向页匿名 200（无敏感内容，覆盖面缺口）。 —— 已修复（6e68ba2（随中-7 同笔））
- **降级模式（仅网络隔离）下 `setsid` 孤儿进程存活**【实测】：`isolate_fs=off`（或监狱自检失败的 auto 降级）下 `os._exit(0)` 绕过 atexit，`time.sleep(40)` 的孙进程在执行结束后仍存活；监狱模式（pidns）下无此问题（`sbx_escape.py`）。 —— 已修复（2691309）
- **LangGraph 适配器与原生循环行为不一致**【实测，`r4_langgraph_adapter.py`】：`run(approved=…)` 参数无效（`_tools_node` 新建 ctx，需审批工具直接击穿整图，无停车/恢复）；usage 逐 chunk 累加（原生 `call_model` 已改「只取最后一次」）；fanout 单专家异常整批失败；步数耗尽静默返回空 output 而非 `LLMBudgetExceededError`。 —— 已修复（d7fb020）
- **业务演示工具全局共享、无属主维度；JWT claims 类型错误落 500**【实测】：`_TICKETS/_REFUNDED/_ORDERS` 进程级（`business.py:19-60`），任何主体 `list_tickets` 看到全部工单；`frozenset(permissions)` 对非列表 claims 抛裸 `TypeError`（`auth.py:52-58`，需合法签名）。 —— 已修复（36697ad）
- **utils 边界**【实测，`r12_utils.py`】：`extract_json('[1] see {"a": 1}')` 返回 `[1]`（以编号列表开头的弱模型输出会丢掉真正的 JSON）；`split_history` 逐条丢弃时对整个 kept 窗口反复 `count_tokens`（每次全量 tiktoken，长历史下在事件循环上 O(n²)）。 —— 已修复（1ffac87）
- **MCP 桥两处**【读码】：`POST /mcp/{name}/reload` 先 `unregister` 全部工具再 `refresh`（`mcp_client.py:291-297`），重连失败时异常直接落 500 且该服务器的工具在重连成功前全部消失；`mcp_http_app` 挂载点自身无认证（`mcp_server.py` docstring 写明由操作者选 principal），默认 viewer 主体、挂载方不加鉴权即匿名可调只读工具。 —— 已修复（d49c640）
- **前端低项**【实测，`/tmp/audit6/web/*.test.ts(x)`】：`EvalsView.tsx:30` 的 `Array.isArray(parsed.results ?? [])` 对缺失/null 也通过，元素形状不校验 → TypeError 进 ErrorBoundary；`RunsView.tsx:36-45` await 后不比对 `activeIdRef` 即 `setActive`（慢响应回跳旧选中）；`api.ts:268-297` SSE 解析只按 `\n\n` 分帧、只认带空格的 `data: `、缺 `event:` 行时 type 回退读已解包的 payload 得 `undefined`（服务端当前帧形态下潜伏）；`api.ts:137-138` 只取 message，422 恒显 "request validation failed"；`App.tsx:84-85`/`api.ts:126` storage 读写无 try/catch（禁存储时首帧即崩）；`markdown.ts` 只禁 `img/form/style`，`<video src|poster>`/`<audio>`/`<source>`/`<track>`/`<picture>`/`<input type=image>`/`<svg><image href>`/`<table background>` 原样放行（生产靠 CSP 兜底，Vite dev/无 CSP 托管无纵深）；外链 noopener 靠 `click` 事件（`ChatView.tsx:29-34`），中键 `auxclick` 且攻击者自带 `rel="opener"` 时不生效；缓存命中/护栏拒绝的回答只在 `message.completed.content`，直播期不显示（流结束后回读才有）；`mailto:`/`tel:` 因 host 为空被当外链开新标签。 —— 已修复（dce17ab）

---

## 三、设计层面的观察（非已复现缺陷，供决策）

- **审批端点同步内联执行被批准的工具**：`POST /runs/{id}/approval` 的响应时长 = 危险工具执行时长，期间 run 不在 `_tasks`、不可取消（中-1 的根因）；前端 `api.approve` 无超时。
- **fanout + 审批恢复丢弃兄弟报告**：并行派发中一个专家停车，恢复后其余专家的报告被写成「因审批停车中断，未完成」的占位（`loops.py:731-737`），整合在缺失输入下作答且不告知用户。
- **召回块降为 USER 位后位于滚动摘要（SYSTEM）之前**：存在摘要时消息序列为 `system → user(召回) → system(摘要) → 历史`（`context_engineering.py:248-258`）。6a69ff7 晚于 CHANGELOG 记载的真实模型在线验证，**该交错形态未经真实端点回归**（首轮曾实测 GLM 拒收单条 system 数组）；离线无法验证，建议下次在线回归覆盖「长会话 + 知识库命中」。
- **JWT 的 `roles`/`permissions` 声明原样采信**：`permissions=['*']` 的合法签名 token 即 admin（`auth.py:52-58`）——IdP 即授权边界，与 README「签发方是你们的身份服务」一致，但值得在部署文档里明示。
- 第五轮「仍是建议项」的设计风险（KB 属主 ACL、记忆投毒防护、检索相关性阈值、`expected_contains` 全量命中语义、评测 dry-run）本轮复核仍为建议项，状态未变。

---

## 四、覆盖范围声明

**主审逐行读码**：`core/runtime/runner.py`、`core/events.py`、`core/agents/loops.py`、`core/agents/spec.py`、`core/tools/base.py`、`core/types.py`、`core/context_engineering.py`、`core/guardrails.py`、`core/cache.py`、`core/llm/base.py`（120-340）、`core/memory.py`（150-360）、`security/permissions.py`、`security/auth.py`、`db/repository.py`、`db/models.py`（1-253）、`server/routers.py`、`server/app.py`（40-232）、`server/state.py`（60-255）、`server/ops_gate.py`、`server/rate_limit.py`（150-216）、`runtime/services.py`、`tools/sandbox.py`（60-602）、`tools/builtin.py`（120-470）、`core/tools/mcp_client.py`（20-303）、`core/tools/mcp_server.py`、`rag/service.py`（40-290）、`rag/ocr_ppocrv6.py`（96-180）、`rag/parsers.py`（40-203）、`evals/runner.py`、`evals/metrics.py`（20-170）、`prompts/agents.yaml`；web：`ChatView.tsx`（24-345, 500-516）、`api.ts`（120-140, 225-300）、`lib/markdown.ts`、`lib/approval.ts`、`lib/sseRecovery.ts`、`EvalsView.tsx`（15-35）、`RunsView.tsx`（28-50）。

**脚本探针覆盖 + 定点读码（非逐行）**：`tools/sql.py`、`tools/business.py`（守卫与状态段）、`rag/qdrant_store.py`、`rag/store.py`、`rag/retriever.py`（BM25Index）、`core/llm/resilient.py`、`core/llm/openai_compat.py`、`core/llm/router.py`、`core/llm/pricing.py`、`observability/tracing.py`、`integrations/langgraph_adapter.py`、`config.py`（Agent/RateLimit/Auth/Tools Settings）。

**未覆盖（本轮未审查，不表示无问题）**：`rag/chunking.py`、`tools/builtin.py` 其余工具（web_search/knowledge/memory 工具段 335-395、470-532）、`core/llm/embeddings.py`、`core/llm/fake.py`、`observability/metrics.py`、`logging.py`、`errors.py`（除 LLMContextLengthError 外）、`utils.py`（除 `parse_tool_arguments` 外）、`context.py`、`evals/dataset.py`、`cli.py`、`examples/*`、`datasets/*`、web 的 `KBView`/`ToolsView`/`App`/`styles.css`、Dockerfile/compose/ci.yml 的逐行核对（仅读了中-7 相关的中间件）。

> **证据说明（2026-12-02 更新）**：本轮原始复现脚本曾位于 `/tmp/audit6/{core,tools,rag,llm,server,web}/`（`.venv/bin/python -I` 运行的探针 + 前端 vitest 用例），**已随机器重启清理、不再存在**。持久化的复现证据是随修复一并提交的回归测试——下面按条目给出映射；每条测试在修复前源码（`1ea7293`）上运行的结果见第五节"修复质量复查"。
>
> | 条目 | 持久化回归测试（除注明外均在 `tests/test_round6_fixes.py`） |
> |---|---|
> | 高-1 工作区目录名 | `test_workspace_name_sanitized`、`test_python_execute_with_malicious_subject` |
> | 高-2 supervisor 空子代理 | `test_start_run_supervisor_without_subagents_leaves_no_rows`、`test_chat_rejects_supervisor_without_subagents`、`test_apply_assets_rejects_empty_supervisor_subagents` |
> | 中-1 批准执行可取消 / 已删会话不复活 | `test_delete_session_during_approval_execution` |
> | 中-2 OCR 按需下载死锁 | `test_ocr_ensure_loaded_download_path_does_not_deadlock` |
> | 中-3 replace_existing 嵌入失败保旧文档 | `test_replace_existing_keeps_old_document_when_embed_fails` |
> | 中-4 沙箱输出读侧上限 | `test_sandbox_output_bounded_before_materialization` |
> | 中-5 只读 SQL 单值上限 | `test_sql_single_huge_cell_rejected_at_sqlite_layer` |
> | 中-6 工作区清理 | `test_clean_workspace_evicts_by_idle_time_not_rank`、`test_python_execute_cleanup_keeps_active_workspaces` |
> | 中-7 root_path 下中间件 | `test_middlewares_honor_root_path` |
> | 中-8 停车取消终态落库 | `test_cancel_parked_persists_terminal_event`、`test_cancel_parked_keeps_full_event_history` |
> | 中-9 缓存引用 / KB 变更失效 | `test_cache_hit_carries_citations_and_kb_change_invalidates` |
> | 中-10 上下文超长不重试不熔断 | `test_context_overflow_no_retry_no_breaker` |
> | 中-11 跨源重定向剥离鉴权头 | `test_http_request_strips_api_key_headers_on_cross_origin_redirect` |
> | 中-12/13/14 前端 ChatView | `web/src/test/chatViewFlow.test.tsx` |
> | 中-15 Qdrant 空库 / 维度不符 | `test_qdrant_fresh_deployment_reads_empty_not_500`、`test_qdrant_dim_mismatch_after_restart_is_actionable` |
> | 中-16 全库索引首建并发 | `test_all_index_incremental_add_during_first_build` |
> | 中-17 文件工具 TOCTOU | `test_read_file_toctou_race_closed`、`test_open_verified_rejects_symlink_escape`、`test_write_file_no_follow_on_raced_symlink`、`test_file_tools_fall_back_when_proc_unavailable`、`test_list_dir_matches_legacy_ordering` |
> | 中-18 DOCX 解压炸弹 | `test_docx_decompression_bomb_rejected` |
> | 低项：流式解析 / LLM 杂项 | `test_null_delta_frame_is_skipped`、`test_empty_first_chunk_keeps_retry_window_open`、`test_empty_first_frame_model_name_is_preserved`、`test_null_delta_frame_keeps_finish_reason`、`test_usage_last_frame_wins_in_accumulator`、`test_capabilities_empty_set_respected`、`test_otel_bridge_without_exporter_stays_unavailable`、`test_extract_json_prefers_dict_over_leading_list`、`test_split_history_equivalent_and_bounded` |
> | 低项：fallback 单次尝试 | `test_fallback_gets_single_attempt`（另 `tests/test_round5_fixes.py::test_fallback_models_receive_metrics` 随契约迁移） |
> | 低项：沙箱孤儿补杀 / 监狱目录残留 | `test_net_only_mode_kills_setsid_orphans`、`test_sandbox_jail_dir_cleaned_up`（另 `tests/test_round2_core.py::test_jail_bootstrap_uses_unique_temp_dir` 随契约迁移） |
> | 低项：OCR 加载失败半初始化 | `test_ocr_failed_load_resets_partial_state` |
> | 低项：NaN 金额 / 未授权工具名泄露 | `test_nan_amount_rejected`、`test_unknown_tool_error_hides_unauthorized_names` |
> | 低项：护栏 warn 模式静默 | `test_guardrail_warn_mode_emits_event_and_log` |
> | 低项：memory 权限 / eval 记忆残留 / 锁回收 | `test_memory_endpoints_require_memory_permission`、`test_eval_runs_skip_memory_extraction_and_locks_recycled`、`test_eval_runner_leaves_no_memory_behind` |
> | 低项：JWT claims 类型 / 工单属主 / MCP reload / LangGraph | `test_jwt_claims_type_errors_are_auth_errors`、`test_tickets_filtered_by_owner_when_ctx_present`、`test_mcp_reload_failure_keeps_old_tools_registered`、`test_langgraph_adapter_matches_native_semantics` |
> | 低项：前端低项批 | `web/src/test/viewsLowBatch.test.tsx`、`web/src/test/apiLowBatch.test.tsx`、`web/src/test/chatStream.test.ts`、`web/src/test/markdown.test.ts` |

## 五、修复质量复查（2026-12-02）

> 方法：对当日全部修复做三项独立核验。①**变异复核**——每条新回归测试逐个放到**修复前**的源码（`1ea7293`，git worktree + `PYTHONPATH`）上运行，确认测试钉住的是缺陷行为，而不是"新函数/新参数不存在"这类新 API 报错，也不是在旧码上照样通过的空转断言；②手工端到端复跑沙箱 / 文件工具 / 流式等高风险路径；③逐笔重读修复 diff，找修复自身引入的回归与没修到位的地方。CHANGELOG 对应条目带"（质量复查）"标注。

**变异复核结果**：
- 后端 `tests/test_round6_fixes.py` 50 条 → 修复前源码上 **44 失败 / 2 挂死 / 4 通过**。2 条挂死即 OCR 死锁缺陷本身；4 条通过均为设计上的等价守卫（无 `/proc` 平台回退、`list_dir` 口径、`split_history` 等价性），以及"空首帧保留 model"——它针对的是修复阶段自己引入的回归，旧码本无此缺陷，对中间提交 `11a474a` 运行则失败。
- 前端：修复阶段新增 8 条（ChatView 三项 + markdown/chatStream）在修复前源码上全部失败；复查补的低项批 16 条 → **13 失败**（全为行为差异：CRLF 流被判"提前关闭"、422 缺明细、禁存储 `SecurityError`、选中回跳、渲染期 TypeError），3 条为等价守卫。

**复查发现并返工的问题**（修复自身引入的回归 / 修复不完整，共 6 笔）：
1. **沙箱返工**（d55b133，修 低项"孤儿补杀"与 高-1）：孤儿补杀的 `/proc` 轮询（本机 242 进程实测 ≈10% 单核/次）与把 API 进程设成全局 child subreaper 的副作用 → 改为仅降级模式套一层独立收割包装器；监狱 bootstrap 的宿主路径不再字符串替换进 `sh -c` 源码而是经环境变量传入；管道读取改原始 fd + 增量 UTF-8 解码（跨块多字节字符不再变替换符，fd 不再二次关闭）。
2. **高-1 兼容回归**（460534d）：初版字符白名单把邮箱式 / 租户式 subject 也哈希，升级后既有直调工作区文件"消失" → 收窄为路径段校验（空段 / `.` / `..` / 控制字符 / 超长才落哈希目录）。
3. **文件工具 fd 复核返工**（11a474a，修 中-17）：无 `/proc` 平台被误判越界而全部失效（读码结论，本机 Linux 无法真机复现 macOS）；`os.fdopen` 接管后异常处理器二次关闭 fd；写路径竞态下 `O_CREAT` 先在链接目标处创建空文件 → 补 `O_NOFOLLOW`；`list_dir` 先截断后排序与原实现集合不同 → 先排序再截断。
4. **流式两处 + 停车取消**（dc8a634，修 低项"流式解析两处"与 中-8）：被跳过的空首帧连带丢了只出现在首帧的 `model` 名；`"delta": null` 末帧连带丢了 `finish_reason="length"`（截断输出被当成正常结束）；停车取消的新建 emitter 用默认 `keep=1000` 重放，超长 run 的历史被截断后覆盖。
5. **前端低项批三处补全**（7ea8c88）：`RunsView` 选中守卫只加在点击路径，5 秒轮询里 `await` 后仍直接 `setActive`；`EvalsView` 元素形状校验注释声称拦 `scores`/`tool_calls`，实际没查；`saveLastReport` 的 `localStorage.setItem` 无防御，禁存储时评测成功的 `SecurityError` 被当成评测失败弹错误条。
6. **回归测试补强**（39a1022，只动测试）：修正 5 条空转 / 伪失败测试——EvalRunner 记忆测试从存活会话推导主体而 eval 会话跑完即删（旧码上也通过）；"空首帧保留 model"夹具第二帧也带 `model`；DOCX 炸弹改真实 64MB 阈值；沙箱输出上限与工作区测试在旧码上的失败从 `AttributeError`/`ImportError` 变为行为差异。新增 3 条真实路径测试（`python_execute` 清理保留活跃工作区、EvalRunner 零记忆残留、`/chat` 空子代理 422 走真实 ASGI 服务）与 LangGraph 适配器行为断言。

**复查后仍未闭合 / 属读码结论的点**：
- 文件工具在无 `/proc/self/fd` 平台（macOS）的行为只有"跳过复核、resolve 阶段越界检查仍生效"的读码结论与 mock 测试，未在真机验证。
- `tests/test_round6_fixes.py` 中 3 条针对新函数 / 新参数的单元测试（`_open_verified`、`clean_workspace(max_age_hours=)`、`start_run(extract_memory=)`）在旧码上以新 API 报错失败；它们的行为面由对应的黑盒测试兜底（TOCTOU 109 次读到宿主文件、活跃工作区被清、`eval:<id>` 记忆残留）。
- 第四节"未覆盖"清单不变：本轮复查只覆盖已修复项，不是新一轮审计。

---

# 附：全库核对第五轮清单（原文存档，当日已全部修复）

> **修复状态（2026-12-01 当日）**：以下全部条目已修复并逐项提交（每项一笔提交：代码 + 回归测试 + CHANGELOG 条目同笔，共 30 笔），每条末尾附修复提交 hash。设计层面风险一节为建议项，未随本批改动。

> 方法：先读文档（README / AGENTS.md / todo.md 四轮核对史 / CHANGELOG[Unreleased] / pyproject / Makefile / ci.yml / Dockerfile / docker-compose / .env.example）→ 实际执行基线 → 核心链路逐行读码 → 对每条指控用脚本亲手复现（`.venv/bin/python -I`，脚本在 `/tmp/audit5_core/`、`/tmp/audit5_bb/`，仓库零改动）→ 真实 uvicorn 离线起服务黑盒验证。
> 标注：**【实测】**=亲手运行复现；**【读码】**=逐行读码确认机理。未复核的推测不写入本文件。
> 本轮原计划另有 4 路并行审查（RAG / 前端 / LLM-评测 / DB-安全-工具），全部因模型用量上限中途失败、无产出；外围模块改由主审自己读码，**未逐行覆盖的范围见文末「覆盖范围声明」**。

## 基线复核（全部属实）

- `make lint` 全绿；`pytest` **361 用例全绿**（与 README/AGENTS 一致）；ruff 全绿。
- 前端 vitest 实际 **49** 用例全绿（README:158 / AGENTS.md / todo.md 仍写 48；CHANGELOG:21 已写 48→49——文档滞后一轮）；eslint、`tsc -b` 全绿。
- 离线真实起服务（临时 CWD、无 .env）：`/health`、SSE 对话、交接场景、热加载、审批并发槽均按文档工作；前四轮修复中我抽查的项（审批原子认领、run 访问 fail-closed、CORS 不反射凭据、CSP/nosniff、持久化脱敏、增量事件写）确认真实落地。

---

## 一、优点（均经代码或实测核对属实）

1. **基线纪律真实**：361 个离线测试 + 49 个前端用例全绿，lint/type-check 零告警；四轮共 107 项修复基本都能在代码里找到对应实现，不是"文档修复"。
2. **分层约束到位**：`grep` 证实 `core/`、`rag/`、`tools/`、`db/`、`security/` 下零 fastapi/starlette import；错误统一信封；事件协议是唯一出口（SSE/持久化/评测三处共用同一 emitter）。
3. **终态与审批的正确性设计扎实**：`stage → update_run → flush` 让"轮询见终态即事件完整"与"收到终态帧即状态可见"同时成立；审批原子认领（条件 UPDATE）、停车取消与批准互斥、deny/cancel 补闭合消息——这一簇是全项目最用心的部分。
4. **安全纵深确实存在**：SSRF 一次解析+校验+钉住连接；沙箱四重命名空间 + pivot_root + capability 清空 + tmpfs 配额；run_events 落库按审计口径脱敏（凭证按键名、PII 按模式）；CSP/nosniff；限流含匿名 IP 桶；运维端点默认需认证；production 启动逐项拒绝弱配置。
5. **弱模型降级路径多处兑现**：`extract_json` 修复解析、Supervisor 两次纠正后从原文捞子代理名、计划 id 非数字回退序号——但工具参数这一环没兜住（见 高-2）。
6. **文档诚实度高**：README「已知边界」如实写了流式护栏不可撤回、RAG 暴力扫描、沙箱非 hypervisor；CHANGELOG 每条带提交 hash 可追溯。

---

## 二、缺点

### 🔴 高（安全 / 生产可用性）

**高-1 审批门可被 tool_call id 复用绕过**【实测】 —— 已修复（ef1e234）
`core/runtime/runner.py:1035` 在审批恢复时把**历史全部** tool_call id 放进 `ctx.approved`，而 `core/tools/base.py:382` 的审批判定只看 `call.id not in ctx.approved`。工具调用 id 由兼容层/解析器生成的部署（本地推理、弱模型；本项目自己的 DemoLLM 修复前就是每步从 `call_0_0` 重新起号）在停车→批准后，模型下一轮若复用旧 id，新的**危险调用免审批直接执行**。实测（`exp_b_id_reuse.py`）：id 每轮复用的 LLM 桩下，1 次审批、`process_refund` 执行 2 次、run completed；唯一 id 的桩则正确二次停车。修复方向：只放行本次 pending 的 id，或对历史里已存在的 id 直接拒绝。

**高-2 工具参数 JSON 被截断 → 整个 run 失败，模型零自纠错**【实测】 —— 已修复（c7fd044）
`StreamAccumulator.tool_calls()`（`core/llm/base.py:141-154`）对解析失败的参数给 `arguments={}` 但保留 `raw_arguments`；`registry.invoke`（`core/tools/base.py:385-389`）却用 `raw_arguments` 重新解析，失败即 `raise ValueError`，而 `:396` 的 except 元组不含 `ValueError`——异常穿透 `run_tools` 的 `raise outcome`（`loops.py:258-259`）让 run 直接 failed。实测（`exp_g6.py`）：参数被 `max_tokens` 截断（`finish_reason=length`）的 turn 之后模型只被调用 1 次、0 条 tool.result，error=`ValueError: tool arguments are not a valid JSON object`。README「失败回传模型自纠错」与 `invoke` docstring 对此分支不成立，也违反黄金法则 5 的精神。修复：该分支改为 `ToolResult.failed("arguments are not valid JSON…")`。

**高-3 agents.yaml 配错子代理名 → /chat 静默挂起 + 孤儿 running run → 会话永久 429**【实测（真实服务）】 —— 已修复（f0f0260）
`runner.start_run` 先 `create_run` + 追加用户消息（`runner.py:403-405`）再 `build_loop`/解析子代理（`:406-409`）；子代理名不存在时 `self.agents.get(name)` 抛 KeyError，任务在后台死亡（"Task exception was never retrieved"）。黑盒（`blackbox2.py`）：热加载写入 `supervisor: subagents: [ghost_agent]` 后，`/chat` 返回 200 但 6 秒内只有 keepalive；run 停在 `running`、`cancel` 返回 `requested:false`；连发 3 条后第 4 条 429「该会话已有 3 个运行在进行，请先处理或取消」——而取消接口对此无效，前端也无任何错误提示（要等 600s 空闲超时）。热加载接口 `POST /agents/refresh-assets` 不校验 subagents 是否存在（`spec.py:159-183`）。修复：`create_run` 之前完成全部校验；`refresh_assets` 校验子代理名；chat 路由把后台任务的异常作为 `run.failed` 事件下发。

### 🟡 中

**中-1 停车写入窗口的普通异常与二次取消无兜底 → run 永久 running**【实测（SQLite 仓储）】 —— 已修复（af47352）
两处停车窗口（`runner.py:592-641`、`:1039-1086`）只接 `CancelledError`；`_persist_session`/`update_run` 抛普通异常（database is locked、磁盘满、PG 断连）会穿出 `_execute`，DB 里 run 停在 `running`、无任务、`request_cancel` 恒 False（`exp_a_db.py`）。同理，取消处理器（`:642-663`、`:1087-1108`、`_fail_run`）内的 await 没有二次取消兜底：连发两次取消（第二次命中第一次的慢 `update_run`）后 DB 仍 `running`、`finished_at=None`。两次实测均为并发槽泄漏、需重启才能解开。修复：停车/取消窗口整体 `except Exception → _fail_run`；取消处理器里屏蔽再次取消。

**中-2 BM25 索引并发首建重复 add → 词法腿归零，重启前不自愈**【实测】 —— 已修复（e8207e4）
`rag/service.py:59-71` 的 `_ensure_index` 对同一 KB 无互斥：重启后首批检索并发到达时，N 个协程各自全量 `idx.add` 同一批块，`BM25Index.add`（`retriever.py:90-101`）对已存在 id 仍累加 df。实测（`exp_k_rag.py`，6 篇文档 3 并发）：df 6→18，26 个词项里 20 个 IDF 转负，查询「XX3000 退货 运费」词法腿命中 0（单建为 6）。第四轮中-12 的锁只防了 RuntimeError，没防重复构建。修复：per-KB `asyncio.Lock` + 构建完成后再标记 `_indexed`；`add` 对重复 id 幂等。

**中-3 审计日志跨属主可见**【实测（真实服务）】 —— 已修复（2973191）
`repository.list_audit`（`db/repository.py:332-355`）无 actor/subject 过滤，`GET /audit` 只要求 `audit:read`（默认 editor 持有）。实测：bob（editor）读到 alice 的全部 9 条审计（含 run_id/session_id/工具与参数），而同一 bob 访问 alice 的 run/session 分别是 404/403——会话隔离做了，审计没做。修复：非 admin 按 actor 过滤。

**中-4 http_request 跟随重定向时把 Authorization/Cookie/X-Api-Key 原样转发给跳转目标**【实测】 —— 已修复（2a6512a）
`tools/builtin.py:269-309` 手工逐跳重定向，`request_headers` 每跳复用，跨源也不剥离敏感头（httpx 原生行为会剥离 Authorization）。实测（`exp_h_redirect.py`）：A 源 302 → B 源，B 收到完整 `Authorization: Bearer sk-live-…`。用户让 agent 带着 token 调用的上游一旦被劫持/误配 302，凭据就外泄。修复：跨源跳转时剥离 `Authorization`/`Cookie`/`Proxy-Authorization`。

**中-5 run 收尾用启动时的陈旧会话快照回写，回滚期间的改名/归档**【实测（SQLite 仓储）】 —— 已修复（91cd0c4）
`_persist_session`（`runner.py:462-517`）合并了消息与 scratchpad，但 `save_session`（`repository.py:103-117`）同时写回 `title/archived/agent`——取自 run 启动时的快照。实测（`exp_cdfg.py` [D]）：run 进行中 rename + archive 成功后，run 结束时标题回到 `''`、`archived=False`。修复：这些元数据列只由 rename/archive 写，或合并时以库内现行为准。

**中-6 supervisor fanout 把预算超限吞成"错误报告"，超限后仍完成整合调用并 completed**【实测】 —— 已修复（6b892a2）
`loops.py:930-931` 的 `except Exception` 把 `LLMBudgetExceededError` 当作单专家失败，`_integrate`（`:1051-1085`）不检查预算直接再调一次模型。实测（`exp_cdfg.py` [F]，`max_steps=1`）：steps=2（已超 1 步预算）、模型被调 3 次、status=completed、error=None。README「预算硬约束」对 supervisor 路径是软的；墙钟超限同理。修复：预算类异常不降级、直接上抛；整合前 `budget.check()`。

**中-7 控制台"粘贴文本"不填标题 → 第二次入库静默替换第一次**【实测】 —— 已修复（6b84374）
`KBView.tsx:62` 默认标题 `"未命名文档"`，`ingest_text` 的 `replace_existing` 默认 True（`routers.py:55`），`_delete_same_title`（`service.py:260-272`）按"同库同标题"删旧文档。实测（`exp_k_rag.py`）：两段不同内容先后以空标题入库，库里只剩 1 篇「未命名文档」。默认操作路径下的静默数据丢失。修复：空标题时生成唯一标题（如时间戳/内容前缀），或替换前要求显式确认。

**中-8 MemoryStore 无写锁、无 WAL：并发写同一连接报错且丢数据**【实测】 —— 已修复（157c2cd）
`core/memory.py:82-152` 共享 `sqlite3` 连接、`check_same_thread=False`，`upsert/delete/bump_hits` 经 `to_thread` 并发进入，无 `VectorStore` 那样的 `_write_lock`（第二轮中-14 修过 knowledge.db，memory.db 没同步），journal_mode 仍为 `delete`。实测（`exp_m_mem.py`，8 线程一轮）：17 次 `cannot commit - no transaction is active` / `cannot start a transaction within a transaction`，入库 2358/2400（丢 42 行）；生产路径外层是 `contextlib.suppress(Exception)`，失败完全静默。修复：与 `VectorStore` 同款写锁 + WAL + busy_timeout。

**中-9 测试离线保证有缺口：shell 导出厂商 key 即联网**【实测】 —— 已修复（35913dc）
`config.py:29-36` 的 `_KEY_FALLBACKS` 会捡 `OPENAI_API_KEY/DASHSCOPE_API_KEY…` 环境变量；`tests/conftest.py:70-71` 的 fixture 只删其中 5 个（漏 `DASHSCOPE_API_KEY`），且 test_platform/test_evals_adapter/test_api 等自行构造 `Settings(_env_file=None)` 时一个都不删。实测：导出这两个变量（假值）并设 `MYAGENT_TEST_NET_BLOCK=1` 后运行 `pytest tests/test_platform.py -x`，首个相关用例即 `LLMError: Connection error.`——即测试真的发起了外联；`make test`（无禁网）在常见开发机上会真调厂商端点，key 有效时还会花额度，违反黄金法则 1。修复：conftest autouse fixture 清空全部 `_KEY_FALLBACKS` 变量；`make test` 默认启用 `MYAGENT_TEST_NET_BLOCK=1`。

**中-10 `extra_body` 厂商参数透传对非 SDK 参数不可用**【实测】 —— 已修复（2f70202）
`router.build_llm`（`router.py:50`）把 `extra_body` 合入 `ChatParams.extra_body`，`openai_compat._request_kwargs`（`:187`）却 `kwargs.update(merged.extra_body)` 把它摊到 `create()` 顶层；openai SDK 的 `create()` 不接受未知关键字（已核：签名无 VAR_KEYWORD）。实测（`exp_o_extra.py`）：`extra_body={"thinking": {...}}` → `LLMError: AsyncCompletions.create() got an unexpected keyword argument 'thinking'`——GLM/DeepSeek 的厂商专属参数一个都配不进去。修复：`kwargs["extra_body"] = merged.extra_body`。

**中-11 删除会话不取消在途 run，收尾时把 run/事件行重新写回库**【实测（SQLite 仓储）+读码】 —— 已修复（9266fb3）
`delete_session` 路由（`routers.py:134-143`）直接删行，不取消运行中的 run：run 继续调模型、执行工具（含副作用），收尾 `update_run` 的 `session.merge`（`repository.py:173`）又把已删的 run 行连同事件重新 INSERT（实测 `exp_cdfg.py` [D2]：删除后 run 照常 completed，库里留 1 条悬挂 run 行）。修复：删会话先 `request_cancel` 并等待终态；`update_run` 对不存在的 run 不再 merge。

### 🟢 低

- **`POST /sessions` 未知 agent 仍 500**【实测】：`routers.py:93-97` 的 KeyError 未映射（第三轮高-5 只修了 /chat）；用户输入错误落成 `internal_error`。 —— 已修复（638392c）
- **被拒的手动直调不落审计**【实测】：`registry.invoke` strict 模式在权限拒绝/超时/未知工具时先抛错（`base.py:399-401`），路由的 `audit(...)` 在其后（`routers.py:372-378`）不会执行——安全上最该留痕的失败尝试恰恰没有记录。 —— 已修复（16194a4）
- **PII 脱敏漏 +86/0086 前缀手机号**【实测】：`redact.py:23` 的 `(?<!\d)` 前视使 `+86138xxxx` 整串不匹配，仅个别的 13 位串碰巧过 Luhn 被当卡号遮蔽；8/8 样本明文落库（审计、run_events、输出护栏同口径）。 —— 已修复（3f8ea1a）
- **多智能体/计划模式直播流把中间输出与最终答案拼进同一气泡**【实测（事件序列）+读码】：子代理与整合共用 emitter（`loops.py:769/913`），`message.delta` 带 `agent` 字段但 `ChatView.tsx:175-178` 不区分，黑盒实测事件序列为 `message.delta(customer_service)→message.completed→message.delta(supervisor)→message.completed`；流结束后回读历史才恢复，期间出现两份 message.completed。 —— 已修复（9266985）
- **护栏规则与 warn/block 模式不可配置**【读码】：`state.py:109` 固定 `Guardrail()`，README 写「warn/block 两种模式」但只有 block 可达，5 条注入正则硬编码且对"讨论注入攻击"的正常提问误伤。 —— 已修复（48245e3）
- **422 原样回显完整 input**【实测】：`app.py:150-162` 的 `details: exc.errors()` 未截断，24001 字符的非法 content 被完整回显（第四轮只在 `EvalDataset.load` 截了 200 字）。 —— 已修复（3140ed8）
- **复杂度路由的 `reasoning_keywords` 在循环路径永不生效**【读码】：`loops.py:139-151` 构造 `RouteHint` 时不传 `text`，`router.complexity_tier:205` 的关键词匹配恒空——该策略实际只看长度/轮数。 —— 已修复（8c2c446）
- **CI 覆盖率门禁不生效**【读码】：ci.yml 的 test 作业名为「Offline tests + coverage」但只跑 `make test-offline`（无 `--cov`），`pyproject` 的 `fail_under=78` 从未在 CI 执行；CI 只测 Python 3.11（`requires-python >=3.11`）。 —— 已修复（2b58ebf + 追加见 CHANGELOG 低-8：test_api 换 FakeEmbedder 使禁网门禁离线通过）
- **上下文溢出误判**【读码】：`openai_compat.py:43-52` 的标记含 `"max_tokens"`，OpenAI 推理模型「Use max_completion_tokens instead」的 400 会被归为上下文溢出。 —— 已修复（e58cb85）
- **fallback 模型不接线 metrics/on_event**【读码】：`router.py:78` 递归 `build_llm(fallback)` 不传 metrics，降级链的调用在 `/metrics` 不可见。 —— 已修复（d841d0a）
- **热加载 persona 后应答缓存不失效**【读码】：缓存键只含 subject+agent+query（`cache.py:253-256`），`refresh-assets` 不清缓存，TTL 1h 内继续回放旧 persona 的回答。 —— 已修复（be39491）
- **默认无自动清理**【读码】：审计/run_events 的周期清理需显式设 `purge_interval_hours`（默认 None），sessions/runs/messages 永不清理。 —— 已修复（bcc071b）
- **重试提示不带上一轮输出**【读码】：`_make_plan`/`_decide` 的纠正轮只追加 user 消息、不附 assistant 上一轮非法输出，模型看到的「上面的输出」并不存在。 —— 已修复（7261aea）
- **KnowledgeService 无 `aclose`**【读码】：`shutdown` 调 `getattr(knowledge, "aclose")` 拿到 None，`VectorStore.close()` 永不调用。 —— 已修复（80055ec）

### 死代码 / 死配置（读码 + grep 确认零调用方）—— 已全部清理（a4a3296）

- `builtin.check_host`（`builtin.py:184-188`）：生产代码零调用，仅测试在调（`_resolve_pinned` 已取代）。
- `AppServices.context_builder()`（`runtime/services.py:56-66`）：零调用。
- `ToolRegistry.listener` / `ToolCallListener`（`base.py:246,430-433`）：全仓无 `listener=` 传参。
- `EmbeddingSettings.dim`（`config.py:134`）：注释自认"预留"，零消费。
- `_demo_llm`（`state.py:231-235`）仍用 `spec.model`（glm-4-flash）命名离线 LLM——与两轮修过的"离线谎报模型名"同源，只是这条路径不进事件流。

### 文档与实现漂移（实测/读码）—— 已全部对齐（7825eed）

- README:158、AGENTS.md、todo.md:18 写 vitest 48，实际 49（CHANGELOG:21 自己已写 48→49）。
- `pyproject.toml` 覆盖率注释写「本机含权重约 84%」，README:155 写 89.0%。
- `context_engineering.py` 模块 docstring 仍说用"cheap heuristic"估算 token，实际 `estimate_tokens` 已是 tiktoken BPE。
- README「18 个内置工具」属实（启动日志 tools=18）；README「agents.yaml 热加载」实为需手动调 API 触发（无文件监听），文档未明示。

### 设计层面的风险（读码推导，非已复现缺陷）—— 部分已落地（2026-12-01）

> 已落地：召回块降信任位（6a69ff7，R1/R2 的核心通道）、审批人与发起人分离 opt-in（6b2194b）、must_cite 收紧（06ae34d）、GLM-5.3-Flash 定价入库（6a69ff7）、**租户级检索隔离**（2026-12-08：租户来自已认证身份、存储层强制、fail-closed，身份 c3d0ca8 / 存储 b82afd9 / 服务 ee6c35f / 代理 f66b0b4 / HTTP ea253a0 / 回归 e150933）。
> **仍是建议项**：知识库级 ACL——租户内按属主/授权名单控制单个知识库的可见性（租户级隔离已落地，但租户内 KB 仍共享；写入侧由 `kb:write` 把守）、记忆抽取的投毒防护（降信任位只削弱权威，未加校验）、检索相关性阈值、`expected_contains` 的全量命中语义、评测 dry-run 模式。

- **检索内容以 system 角色注入 + 知识库全局共享**：`context_engineering.py:168-170` 把知识库/记忆块放 SYSTEM 消息，而知识库对所有主体共用、任何 `kb:write` 都能入库——一篇带指令的文档等于对所有 `use_knowledge` 代理做高信任位提示注入；审批门能挡 dangerous 工具，但 `http_request`/`write_file`/`memory_save` 等 WRITE 级工具默认免审批，存在外泄通道。建议放 user/tool 位并加围栏，或提供 KB 级访问控制。
- **长期记忆无投毒防护**：`memory.py:304-307` 抽取提示直接拼接原始对话，用户一句话即可种入"事实"，随后以高信任位注入该用户的每一次对话。
- **知识库检索无相关性阈值**：向量腿无最低相似度、RRF 分无量纲，任意查询都返回 top-k，「知识库中未找到」完全依赖模型判断。
- **评测断言偏弱**：`must_cite` 只查有 `[n]` 标记且有引用（`metrics.py:76-80`），`expected_contains` 任一片段命中即过（`:56-58`）；评测运行真实工具、无 dry-run。
- **审批人与发起人同一人**：editor 同时持 `approval:decide` 与 `tool:invoke:dangerous`，可直调绕过审批（README 已声明「人工调用即视为审批」，属已知边界）。

---

## 三、覆盖范围声明

**已逐行读码**：config.py、core/runtime/runner.py、core/agents/loops.py、core/agents/spec.py、core/tools/base.py、core/events.py、core/types.py、server/*（routers/app/state/rate_limit/ops_gate/deps）、security/（permissions/auth/redact）、db/repository.py（主体）、tools/builtin.py、tools/sql.py、rag/（service/retriever/chunking/store）、core/cache.py、core/memory.py、core/context_engineering.py、core/guardrails.py、evals/（runner/metrics）、core/llm/（router/openai_compat）、cli.py（serve/ingest 部分）、utils.py（部分）、web（api.ts 的 SSE 部分、ChatView.tsx 事件处理、KBView 标题逻辑）。

**未逐行覆盖（本轮未审查，不表示无问题）**：rag/parsers.py、rag/ocr_ppocrv6.py、rag/qdrant_store.py、tools/sandbox.py（仅 grep 结构）、tools/business.py、core/tools/mcp_client.py、mcp_server.py、core/llm/（resilient/embeddings/fake/pricing/base 的剩余部分）、observability/*、integrations/langgraph_adapter.py、logging.py、errors.py、db/models.py、evals/dataset.py、web 其余组件。

> 复现脚本：`/tmp/audit5_core/exp_*.py`（`.venv/bin/python -I` 运行）与 `/tmp/audit5_bb/blackbox*.py`；本轮对仓库零改动，仅新增本文件。

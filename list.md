# list.md — 全库核对第五轮：优点与缺点（2026-12-01）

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

> 已落地：召回块降信任位（6a69ff7，R1/R2 的核心通道）、审批人与发起人分离 opt-in（6b2194b）、must_cite 收紧（06ae34d）、GLM-5.3-Flash 定价入库（6a69ff7）。
> **仍是建议项**：知识库按属主/租户的访问控制（KB 仍全局共享，写入侧由 `kb:write` 把守）、记忆抽取的投毒防护（降信任位只削弱权威，未加校验）、检索相关性阈值、`expected_contains` 的全量命中语义、评测 dry-run 模式。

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

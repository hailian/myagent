# myagent 待办清单

> 更新日期：2026-12-08。已完成的核心能力见 README「功能地图」，本文件只记录待办与已知边界。
> 优先级：P1 = 影响生产可用性，P2 = 明显提升质量/体验，P3 = 锦上添花。
> 2026-11-29 全库代码审计补充：新增条目标**（审计）**，证据为 文件:行/符号；标【实测】=已复现验证，【读码】=静态阅读确认。
> 2026-11-30：第一轮全库核对缺点清单（070a76d–1c568a9，32 项，已全部修复并逐条附 hash）成为本文件末尾「全库核对」节；CHANGELOG 历史条目中的「高/中/低-N」编号引用即该节条目号。
> 2026-11-30（晚）：第二轮全库核对发现 32 项新缺陷（含 3 项"上轮修复未生效"），当日全部修复——见本文件末尾「全库核对第二轮」节（编号独立于第一批，引用以该节为准）。
> 2026-11-30（夜）：第三轮全库核对发现 21 项新缺陷，真实 API 回归另补遗 2 项，当日全部修复——见本文件末尾「全库核对第三轮」节（编号独立于前两批）。第三轮清单原为独立文件，随本节并入移除，全库不再引用。
> 2026-11-30（深夜）：第四轮全库核对发现 33 项新缺陷（高 4 / 中 14 / 低 15）+ 杂项一批，当日全部修复——见本文件末尾「全库核对第四轮」节（含每条修复 hash 与基线复核）；CHANGELOG「2026-11-30 全库核对批次·第四轮」编号即其条目。
> 2026-12-01（发版后）：真实模型在线验证（GLM glm-5.3-flash）五项全过——工具链路 / 退款审批停车→批准→恰好执行一次 / Supervisor 两轮交接 / KB 引用问答 / 数据集评测 4/5（唯一失败为模型"先请确认"波动 + judge 单次未出分，重放实证非缺陷）；顺带发现并修复 metric_failures 误计 judge 条目、修正数据集两用例健壮性；**定价快照未收录 glm-5.3-flash 实证**（cost 恒 0、成本预算对该型号不触发——技术债备忘"定价快照会过期"条目的在线证据，可用 MYAGENT_MODELS.pricing 覆盖）。详见 CHANGELOG [Unreleased]「真实模型在线验证」。
> 2026-12-01：第五轮全库核对（清单独立成 **list.md**，优点 + 高 3 / 中 11 / 低 14 + 死代码 + 文档漂移 + 设计层面风险）当日全部修复（高/中/低/死代码/文档共 30 笔提交，每条附修复 hash 见 list.md 各项末尾）；另发现并修复"禁网覆盖率门禁暴露 test_api 依赖联网下载"（低-8 追加）。修复后基线：**390 用例全绿**、ruff 全绿、前端 vitest **54 用例** + eslint + build 全绿、`make coverage` 禁网端到端通过（89.5% ≥ 78）。设计层面风险一节为建议项，未随本批改动；发版 tag v0.3.0（CHANGELOG [Unreleased] 含 11-30 四批一并转正）。
> 2026-12-01（晚）：第六轮全库核对（清单在 **list.md** 第六节：高 2 / 中 18 / 低 16 项含合并簇 + 设计观察）当日全部修复（30+ 笔提交，逐项 hash 见 list.md 各条末尾）。修复后基线：**436 用例全绿**（20 个测试文件，禁网口径）、ruff 全绿、前端 vitest **62 用例** + eslint + build 全绿、`make coverage` 禁网 **90.5% ≥ 78**。设计观察（LangGraph 恢复语义、JWT=IdP 授权边界等）仍为建议项。
> 2026-12-02/03：第七轮全库核对（清单在 **list.md** 第七轮节：优点 8 / 高 1 / 中 10 / 低 11 含死代码 + 设计观察 + 覆盖范围声明）当日全部修复（22 笔提交，逐项 hash 见 list.md 各条末尾；全部新测试先放到修复前源码上复跑确认失败，3 处初版测试返工）。设计观察一节仍为建议项。
> 2026-12-03：**真实模型在线验证**（GLM glm-5.3-flash coding 端点，七场景：工具链路流式 / 退款审批停车→批准 / 停车→取消→追问 ×2 / 缓存跨会话 / KB 引用问答 / CLI eval→eval-compare）——第七轮修复全部生效；顺带抓出两个**预先存在**的停车/审批竞态缺陷（停车写入窗口取消丢闭合消息、approve 与停车事件落库并发丢恢复段执行证据），当轮修复并回归（见 CHANGELOG「第七轮在线验证补充修复」）。最终基线：**507 用例全绿**、前端 vitest **84 用例**、`make coverage` 禁网 **91.4% ≥ 78**。
> 2026-12-02：第六轮**修复质量复查**完成（方法、变异复核结果、返工 6 笔与未闭合点见 **list.md** 第五节）：修复自身引入的回归 4 组返工（沙箱 d55b133 / 高-1 兼容 460534d / 文件工具 11a474a / 流式与停车取消 dc8a634）、前端低项批三处补全（7ea8c88）、回归测试补强——修正 5 条空转测试（39a1022）。复查后基线：**445 用例全绿**、前端 vitest **78 用例**。
> 2026-12-08：**多租户检索隔离批**（取"作用域是检索契约必带参数、降级不扩权"，避"客户端自报作用域、不传即全量、缓存不分租户"三个 fail-open 硬伤）——身份层（`Principal.tenant` + `kb_scope` 唯一解析点）、存储层（SQLite 租户列 + 轻量迁移 / Qdrant payload 过滤）、服务层（单一出口、BM25 按 (租户, kb) 分键）、代理侧（`AgentSpec.kbs` 绑定、模型只能收窄）、HTTP/CLI（按租户过滤、`/kb/search` 权限把门、`kb ingest --tenant`）、隔离回归 24 条。基线：**638 用例全绿**、前端 vitest **104 用例**。不配租户的部署行为完全不变（全部落默认租户）。发版 tag v0.4.0（CHANGELOG [Unreleased] 随本批一并转正）。
> 2026-12-08（晚）：**查询改写改进批**（规划三件套无实测数据、规则改写 ΔMRR 为负未采纳；补上对话历史改写与规划 LRU 缓存）：`MYAGENT_RETRIEVAL__REWRITE__*` 四开关默认全关、按代理 agents.yaml `query_rewrite` 可覆盖、离线不装配；`search_with_rewrite` 多通道并发检索 RRF 融合去重、原问题恒为第一路、重排以 anchor 只做一次、改写任何失败回落只查原问题；`EvalCase.history` 预置历史 + `datasets/kb_multiturn.json` 6 条追问型用例（消融入口）；回归 42 条 + 前端 3 条。基线：**686 用例全绿**、前端 vitest **107 用例**。顺带修复 v0.4.0 发版漏改的 test_round7 两处钉版本断言。在线验证（sensenova key）又修两处：开关未真正门控 plan 字段（只开 condense 却误带 HyDE）；EvalRunner history 预置未落库（DB 后端消融全假阴性）。消融已完成：off/+condense/+condense+decompose 均 6/6，召回全 1.0（天花板效应无增益信号），延迟 4562→12148/11015ms，eval ID 与结论见 CHANGELOG；四开关维持默认关。
> 2026-12-15/16：**面试缺口批**（list.md「能力缺口清单：对照面试题十二问」#1–#19 全部修复，每项一笔提交，逐项修复 hash 见 CHANGELOG 对应条目）：#1 PlanExecute depends_on DAG 波次调度 + #12 可视化编排画布（`POST /workflows/run` 显式计划 + 控制台拖拽连线，跳过规划 LLM）；#5 任意点 Checkpoint 续跑（failed run 从会话历史/事件流恢复 + 预算续算）；#7 工具调用幂等（注册表会话级重放窗口 + 业务幂等键）；#9 chunk 级 content_hash 增量同步（段落级 diff 复用旧向量）；#17 llm.request Prompt 输入快照（PII 脱敏落库）；#10/#11/#6 前端 Prompt 调试视图 / 引用原文高亮 / JSON Schema 动态表单；#2/#3/#4 supervisor 冲突仲裁 / 职责边界可配 / 共享黑板；#8 KB 级 ACL（属主 + 授权名单）；#13 前缀缓存主动标记；#14 chat 批量推理聚合；#15 Helm chart；#16 离线交付包脚本；#18 OTel LLM 子 span；#19 seed + 一等指标（工具失败率/引用命中率）。#12 顺带修复显式计划复用续跑快照被误判成审批恢复的语义混淆（e507f41）。修复后基线：**771 用例**全绿（769 通过 + 2 条环境性跳过）、前端 vitest **150 用例**。

## 已完成概览

- LLM 层：OpenAI 兼容流式 Provider、重试/熔断/降级链、模型路由、Embedding（fastembed 本地 BGE / openai 可切换，hash 方案已移除）
- Agent 内核：ReAct / Plan-and-Execute / Supervisor(Handoff) 三种循环，Runner 支持 SSE 事件流、人工审批暂停恢复、预算硬约束、协作取消
- 工具层：RBAC + 风险分级审批门（含逐工具审批覆盖，办公写操作先确认为真）、SSRF 防护 HTTP（对端 IP 复检）、沙箱内文件工具、四重命名空间 Python 沙箱（网络隔离 + 文件系统监狱 + pidns）、只读 SQL、业务工具、MCP 双向桥（无注解远端工具默认 DANGEROUS）
- RAG：多格式解析（含扫描版 PDF 自动 OCR，权重下载原子落盘 + TOFU 哈希固定）、结构感知分块、混合检索（BM25 真实接线 + 向量 RRF，异维块经词法腿降级；融合参数可调 + 逐路归一化加加权和技术 + 编号型查询规则路由）、重排（LLM 清单式 / 本地 cross-encoder 二选一，候选池与 top_k 解耦 + 部分排列合并 + 纠正重试）、相关度质量门（各腿分数保留 + min_score 过滤）、引用溯源（含页码；run 级证据台账统一编号 + 正文 [n] 解析与句级归属 + 答案级接地检查/弃答路径/flag-annotate-block，2026-12-07 批，de7c569..f9bd2c4）
- 平台：FastAPI（SSE 对话/审批同流，终态事件与状态原子落库）、审批原子认领（并发双审批不再双执行危险工具）、SQLAlchemy 异步仓储（轻量列迁移）、审计脱敏、评测框架、Prometheus 指标、Trace、TS/React 控制台（API key 默认 sessionStorage）、CLI
- 测试：686 用例（本机 685 通过 + 1 条 cross-encoder 真实推理缺权重自动跳过 + 1 条时序敏感的审批竞态用例，本机与 HEAD 基线上均偶发、与本批无关）lint 全绿（覆盖率门槛 78；本机禁网口径 91.4%）；控制台另有 107 个 vitest 用例 + eslint；2026-11-29 真实 GLM 回归通过（见 P2 评测扩展子项）；2026-11-30 全库核对四批共 107 项缺陷全部修复（四批分别见末尾「全库核对」四节，每条附修复 hash）

## P1 生产可用性

- [x] **embedding 维度迁移**：检索已按维度过滤异构历史块（降级 BM25），需要提供"一键 re-ingest 受影响文档"的迁移命令，避免模型切换后向量召回静默缺失 —— 已完成：reembed_mismatched + CLI kb-reembed + POST /kb/reembed（ee72151）
- [x] **SQLite 并发锁**：入库（写）与列表/检索（读）并发时可能出现瞬时 500，需要配置 busy_timeout + WAL 模式，或文档明确生产用 PostgreSQL —— 已完成：WAL + busy_timeout=5000 + synchronous=OFF（fc5d06a）
- [x] **会话历史治理**：runner 的 save_session 目前整段重写消息行，长会话下应改为增量 append/裁剪 —— 已完成：save_session 增量写（前缀比对，仅追加尾部新行）（3d43190）
- [x] **限流与配额**：API 层无速率限制，需按 subject 加令牌桶（内存/Redis 两档）与每会话并发 run 上限 —— 已完成：令牌桶中间件 + 每会话并发 run 上限（按非终态 run 数）（acaa358）
- [x] **审计保留期**：audit_log / run_events 只有写入没有清理，需要按 `audit.retention_days` 定期清理任务 —— 已完成：purge_expired + audit-purge CLI + POST /admin/audit/purge + 启动清理开关（bd3c22e）
- [x] **生产配置核查**：production 环境强制非默认 API Key 已有，补：CORS 白名单提醒、DEBUG 禁用、Trace 采样率配置 —— 已完成：production 构造时逐项拒绝不安全配置（弱 key/debug/CORS */审计关/限流关/默认沙箱）（3a0ca96）

- [x] **（审计）默认 dev admin key + 0.0.0.0 监听构成远程代码执行链**【实测】：`_DEV_ADMIN_KEY="change-me-admin-key"` 硬编码（config.py，与 .env.example 示例同值——读源码或示例文件即得 admin）；host 默认 0.0.0.0（config.py Settings.host，make run 实测监听全网卡，README/Makefile 注释却写 127.0.0.1）；实测该 key 可访问全部管理端点，并经 `POST /api/v1/tools/{name}/invoke` 直接执行任意 Python（strict 模式把 API 直调视为审批，core/tools/base.py ToolRegistry._execute）—— 修复方向：development 下对"默认 key + 非回环监听"组合告警或拒绝；dev key 启动时随机生成并打印 stdout；文档与实际监听地址对齐 —— 已完成：dev key 每进程随机（serve 启动打印 stdout）、host 默认收紧为 127.0.0.1（Dockerfile 已显式 0.0.0.0）、production 强制显式 MYAGENT_AUTH__API_KEYS、非回环+dev key 组合启动告警（bddf35d）
- [x] **（审计）沙箱无网络与文件系统边界，SSRF 防护可一步绕过**【实测】：python_execute 内 `urllib.urlopen("http://127.0.0.1:…")` 成功取回数据——SSRF 拦截只护 http_request 工具；sandbox.py 仅清洗环境变量（_child_env），无 unshare/chroot/mount，服务用户可读的宿主文件（含 .env 真实 key、DB）沙箱代码均可读 —— 修复方向：preexec_fn 里 unshare -n 断网（可配开关）；README 的"SSRF 拦截/会话隔离工作区"表述如实收窄 —— 已完成：sandbox_isolate_net=auto 默认经 unshare -r -n 独立网络命名空间，python_execute 外联（含回环/元数据）被阻断；on 强制/off 关闭，unshare 不可用降级告警；README 表述后续文档提交收窄（009119f）
- [x] **（审计）沙箱墙钟击杀可绕过，超时路径可被无限拖住**【实测】：setsid 孙进程在 killpg 后存活；setsid+继承管道组合使 timeout=3 实际阻塞 15.06s——sandbox.py run_python 超时分支的第二次 `communicate()` 无超时，会拖到孙进程自愿退出（模型代码可借此拖死工作线程）—— 修复：先关管道再 killpg，或带超时读/杀前清子进程树 —— 已完成：子侧 atexit 清理 setsid 孤儿；父侧超时先杀 /proc 后代再杀进程组，二次 communicate 加 5s 超时并兜底关闭管道，有界返回（138dae9）
- [x] **（审计）RBAC 越权矩阵**【实测+读码】：editor 经 `session:*` 通配（permissions.py has_permission 尾部 `*` 前缀匹配）可读/改/删任意属主会话并审批/取消他人 run（can_access_session 对 editor 恒真）；`GET /api/v1/runs` 不带 session_id 无属主过滤、返回全平台 run 的输入输出（routers.py list_runs）；feedback 无属主校验；`GET /api/v1/agents` 免认证（实测 200）、/metrics /docs /openapi.json 免认证；audit:read 被用于保护 audit/purge 与 cache/invalidate（读权限护写操作）；全仓库无 admin-only 端点（require 所用权限 editor 全部具备）—— 修复：会话访问严格属主或引入显式 session:admin；runs 列表按 subject 过滤；破坏性端点改独立写权限 —— 已完成：can_access_session 改为属主或 admin；editor 去除 session:*；GET /runs 无 session_id 按 subject 过滤（join 会话表）；feedback 校验属主；/agents 需登录；audit purge/cache invalidate 改独立写权限（69762d9）
- [x] **（审计）production 配置核查可整体绕过**【读码】：config.py _model_validator 条件为 `environment=="production" and self.auth.enabled`——production 下关闭内置认证（网关后部署常见）时，弱 key/debug/CORS */审计关/限流关/默认沙箱的检查全部跳过 —— 已完成：校验器拆分：debug/CORS/审计/限流/沙箱护栏移出 auth.enabled 条件，网关后部署同样生效（aaeba99）
- [x] **（审计）_fallback_key 密钥外发**【读码】：config.py _KEY_FALLBACKS 在未显式配 key 时依次捡 OPENAI_API_KEY/DEEPSEEK_API_KEY/… 环境变量，而 base_url 默认智谱端点且不按 key 来源切换——设了 OpenAI key 的机器会把 key 发往第三方端点 —— 已完成：兜底 key 与厂商端点配对（OPENAI_API_KEY→api.openai.com 等），显式配置过的 base_url 永远尊重用户（aaeba99）
- [x] **（审计）语义应答缓存跨用户/跨代理串答案**【读码】：exact key 仅 `agent:query` 无 subject（cache.py _exact_key）；语义层遍历全部条目不区分 agent（cache.py get）；invalidate 只清内存层、Redis 层与其他副本不清（cache.py invalidate）；命中绕过审计 —— 修复：key 加 subject、语义层按 agent 分桶、invalidate 透传 Redis —— 已完成：exact key 含 subject；语义层按 subject+agent 过滤；invalidate 透传 Redis 共享层（scan_iter 逐键清理）（f125c81）
- [x] **（审计）CI test 作业按当前配置必红**【读码】：ci.yml 只装 [dev,rag,data]，而 test_platform.py（opentelemetry.sdk）、test_evals_adapter.py 两处（langgraph）、test_rag.py 三处（cv2）硬依赖且无 skipif；"CI 在 Gitee 不执行"掩盖了该问题——"全绿"目前仅本机成立 —— 已完成：cv2×4/opentelemetry-sdk/langgraph 测试补 skipif，未装 extras 时跳过而不是 ImportError（0fd62d1）
- [x] **（审计）httpx2 是未声明的直接依赖**【实测】：mcp_client.py Streamable HTTP 分支与 test_llm/test_api 直接 `import httpx2`，pyproject 只声明 httpx；httpx2 现仅为 openai/mcp 的传递依赖（pip show Required-by 无 myagent），上游一变即崩 —— 加入 dependencies 或改回 httpx —— 已完成：pyproject dependencies 显式声明 httpx2>=2.15（82002c3）
- [x] **（审计）会话并发 slot 可被楔死**【读码】：waiting_approval run 不可取消（见技术债 _cancel_requested）+ 进程硬崩溃后 run 永久 running（state.py startup 无非终态 run 收口）+ `_tasks` 泄漏（runner.py 两处写入、移除仅覆盖等待路径）——叠加 3 次后该会话永久 429 —— 修复：启动时收口非终态 run 为 failed；接线取消或加审批等待超时 —— 已完成：启动时 reconcile_orphan_runs 收口崩溃遗留 run；waiting_approval run 可直接取消（终态化+推终态事件）；删除只写不读的 _cancel_requested；_tasks 用 done_callback 清理（2acdb3d）
- [x] **（审计）用户主动取消计入熔断失败**【读码】：resilient.py stream 的 finally 对消费者提前关流（GeneratorExit/CancelledError 不被 except Exception 捕获）一律 record_failure()——5 次"停止"/断连即打开熔断器 60s —— 需区分"上游失败"与"下游放弃" —— 已完成：resilient.stream 区分消费者放弃（CancelledError/GeneratorExit）与上游故障，前者不计入熔断失败（b6b94b0）
- [x] **多租户检索隔离**：`kb` 是自由字符串标签，无租户边界——模型发起的每次检索横跨全部知识库、`principal=None` 鉴权整段跳过、同名知识库共享 BM25 索引、审批恢复丢租户 —— 已完成：`Principal.tenant`（API Key `tenant` 字段 / JWT `tenant` claim，非法 claim 拒绝）+ `kb_scope` 唯一解析点（c3d0ca8）；SQLite 租户列 + 旧库自动补列 / Qdrant payload 过滤（b82afd9）；`KnowledgeService` 单一出口、BM25 按 (租户, kb) 分键、跨租户文档视为不存在（ee6c35f）；`AgentSpec.kbs` 绑定 + `ToolContext.kbs` 注入 + Supervisor 兜底携带发起方身份（f66b0b4）；HTTP 按租户过滤 + `/kb/search` 补 `kb:read` + CLI `--tenant`（ea253a0）；隔离回归 24 条 `tests/test_kb_isolation.py`（e150933）。租户内知识库级 ACL（属主 + 授权名单）仍为后续批

## P2 质量与体验

- [x] **查询改写** —— 已完成：`rag/query_rewrite.py::QueryRewriter`（一次 LLM 规划调用产出 standalone/subs/step_back/hyde 四通道 + `extract_json` 解析 + 一次纠正重试 + `asyncio.timeout` 兜底不触熔断 + `charge_run_budget` 记账 + 有效性门 + blake2b LRU 缓存含提示版本）；`RewriteSettings`（env `MYAGENT_RETRIEVAL__REWRITE__*`，默认全关）按代理 `AgentSpec.query_rewrite` 可覆盖；`KnowledgeService.search_with_rewrite` 多通道并发检索（HyDE 仅向量腿、非词法通道批量嵌入一次、`rrf_fuse` 融合去重、原问题恒为第一路、重排以 anchor 只做一次）+ 失败回落只查原问题；`knowledge_block` 传对话历史 + `retrieval` 事件 `rewrite` 载荷（三处消费者零改动）；`RunsView` 改写事件展示；`EvalCase.history` + `datasets/kb_multiturn.json` 消融入口；回归 41 条 + 前端 3 条（test_query_rewrite.py 等）
- [x] **多智能体并行 fan-out** —— 已完成：SupervisorLoop fanout 决策 + asyncio.gather 并发 + 单失败降级（31c6641）：主管当前一次只转交一个子代理（最多 3 轮），增加并行派发（如同时问 kb_qa + data_analyst）+ 汇总竞争结果
- [x] **LangGraph 多智能体拓扑** —— 已完成：LangGraphSupervisorAgent（decide→experts→integrate 拓扑）（9d5611b）：适配层目前只有单代理 ReAct 图，补 Supervisor/Handoff 的 LangGraph 对照实现
- [x] **OCR 增强** —— 已完成：rec 整页批量推理（pad 对齐 + 有效宽度截断，20 行 15s→1s）（a218193）+ det 短边按文字密度自适应（缩略图墨迹占比线性插值 736→1280，稀疏页不增开销）+ 扫描件倾斜校正（二阶矩主轴估计角度，0.3°-15° 旋回水平，minAreaRect 语义跨版本漂移故弃用）：
  - [ ] 手写体/艺术字精度有限——评估 PP-OCRv6 larger 档或后接 LLM 纠错（离线无法评估，需真实扫描样本）
  - [x] rec 批量推理（当前逐行调用，一页 20 行约 15s，可合并 batch）
  - [x] det 输入尺寸按页面文字密度自适应（当前固定短边 736）
  - [x] 扫描件倾斜校正（deskew）提升检出率
- [x] **评测扩展** —— 已完成：compare_reports 趋势对比 + GET /evals/{id}、/evals/compare + CLI eval-compare（71d951f）：
  - [x] customer_service 数据集接入真实模型回归 —— 已完成：真实 GLM（glm-5.3-flash coding 端点）跑通 4 用例 **3/4（75%）**，失败项为 judge 阈值判定（judge 对无来源核实的订单细节给 0.5 分<0.6，合理严格而非缺陷）；同日顺带实证全链路：工具调用（get_order/knowledge_search/create_ticket）、业务守卫（金额不符拒退——899 元申请被按实付 259 元纠正）、审批停车（approval.required **实时帧**推送）→ 批准 → process_refund 执行 → 带引用输出的退款确认；模型主动文本核对后才调 DANGEROUS 工具（好行为）；fastembed 本地 BGE 检索真实工作（异维历史块降级 BM25 警告符合设计）（2026-11-29）
  - [x] 评测历史趋势对比 —— 已完成：evals/metrics.py::compare_reports + GET /evals/compare + CLI eval-compare（71d951f，与父项同一提交，子项漏勾）
  - [x] LLM judge 在真实模型下跑通并校准阈值 —— 已完成：回归抓出两个真实缺陷并修复——①单条 system 消息数组被 GLM 拒绝（实测 400 "messages 参数非法"）→ 拆 system（规则）+ user（待评内容）并补消息形状断言测试（097ed40）；②max_tokens=200 被推理模型的思考 token 吃光致 JSON 截断（实测 finish=length，content='{"score": 0.'）→ 提至 1024（完整输出仅 ~275 tok）（5d3147b）；修复后 4/4 用例出分（0.5/0.85/0.9/0.9）带理由、阈值 0.6 联动判定正常（2026-11-29）
  - [x] 论点级质量指标（faithfulness/召回）—— 已完成：evals/quality.py::assess_quality 逐用例产出 faithfulness（复用运行期接地检查逐结论判定、提问词不计入依据）与 answer/context_recall（expected_answer 拆要点分生成侧/检索侧）、source/citation_recall（expected_sources 分检索到/被引用）；默认只报分不判失败（无 pass 键同 llm_judge），设 min_faithfulness/min_answer_recall/min_context_recall 才成断言且 N/A 判失败并写明原因；ClaimVerifier（use_judge 同一条 LLM）逐结论双向复核——可下调词法假阳性（运行期语义层只上调防误拦）、编造数字不翻案、两轮无判定降级保留词法分；core 新增 grounding.lexical_support 公开复用点与 runner keep_evidence/take_evidence 取证钩子（引用 dict 只带 snippet，复核需要正文）；质量条目随 score_json 落库、aggregate/compare_reports/GET /evals/{id}/CLI 全链路可见、控制台质量卡片+逐用例质量列+对比 delta；数据集确定性用例补 expected_answer；回归 22 条（tests/test_eval_quality.py）+ 前端 4 条（dbdace0、4972458、09bbb08、前端批）
- [x] **控制台** —— 已完成：评测对比面板、会话重命名、历史工具卡片（02146c4）+ 历史消息工具卡片（assistant(tool_calls) 与 tool 结果按 call_id 合并成卡，success 随消息 metadata 持久化）+ 评测报告持久化（localStorage 保留上次报告 + 点击历史行回看任意一次报告）+ PDF 上传进度条（XHR onprogress）：
  - [x] 历史消息的工具调用卡片渲染（当前工具卡片仅流式阶段显示）
  - [x] 会话重命名入口（后端已有 PATCH，前端缺）
  - [x] 评测报告在页面刷新后保留（当前仅内存态）
  - [x] PDF 上传进度条（fetch 不给上传进度，可改 XHR）
- [x] **Prompt 资产化** —— 已完成：prompts/agents.yaml + 内容指纹热加载 + refresh-assets API（f3e1535；同时钟粒度内同长度重写 mtime/size 均不变，指纹改为文件内容 blake2b）：persona/工具规则当前硬编码在 spec.py，抽到 YAML 可热加载，便于业务调整与评测对比
- [x] **低覆盖模块补测** —— 已完成：tools/business.py 46%→**100%**（订单/退款守卫/工单/邮件/日程/演示库直测）、utils.py 54%→**100%**（extract_json 平衡扫描与修复边界/token 兜底/截断）、server/routers.py 73%→**91.8%**（会话 404/归档、runs 过滤/取消/404、平台信息/记忆、KB 重嵌入/上限、评测详情/对比、运维端点）；测试基线 159→**188**，覆盖率 CI 口径 80.2%→**82.8%**、本机含 OCR 83.6%→**86.2%**；补测顺带揪出并修复两个真实缺陷（/evals/compare 路由遮蔽、停车取消竞态）
- [x] **限流多副本** —— 已完成：`MYAGENT_RATE_LIMIT__REDIS_URL` 启用 Redis 自然分钟固定窗口（SET NX EX 原子建窗 + INCR 原子计数，跨副本共享无需 Lua），不可达 30s 退避回退进程内令牌桶（护栏不承担正确性）；fake redis 双副本共享/降级测试（8b9e768）

- [x] **（审计）文档不实声明集中修正**【读码+实测】：README"断线按 seq 重放"——POST /chat 的 Last-Event-ID 分支永不匹配（run_id 每次新生成）且重放方向反了；事件环形缓冲 keep=1000 实测 1503 条后头部丢失；"span 树持久化+时间线"——TraceRecorder 零使用、trace_json 永不写、OTel span 无父子关系；/metrics"工具成功率"——registry.metrics 恒 None 永不产生；评测"YAML/JSON"只支持 JSON、"延迟预算"读 usage.latency_ms 而 Usage 无此字段恒通过；"7 个测试文件 140+ 用例"（实际 12 文件 188 用例）；CLI 架构图 6 个子命令（实际 9）、demo"5 个场景"（实际 4）；"PII 模式脱敏"仅覆盖模型输出；"OCR 测试自动跳过"不全（test_rag 三处裸 import cv2）；"审批恢复在同一条流"仅单副本且连接不断时成立 —— 已完成：README/AGENTS 与实现对齐（重放/评测/追踪/CLI/demo/测试数/PII），删除 chat 不可达的 Last-Event-ID 分支，make dev 补齐 extras（05dbb8d）
- [x] **（审计）测试离线纪律无机制保障**【实测】：tiktoken 冷缓存下全量测试实测发起 2 次 DNS（openaipublic.blob.core.windows.net）；首次 estimate_tokens 在事件循环上同步触发 tiktoken 下载且 requests.get 无超时——慢网环境首个请求可冻结整个服务；make test 无禁网开关 —— 方向：编码文件进镜像、下载加超时并移出事件循环、make test 可选 unshare -rn —— 已完成：make test-offline + MYAGENT_TEST_NET_BLOCK=1 时 conftest 阻断非本机 connect/getaddrinfo（下载尝试大声失败走离线回退）；tiktoken 已移后台线程（3b0540a）（e3f96e8）
- [x] **（审计）全新机器离线时知识库链路崩溃**【实测】：禁网冷缓存下 POST /kb/ingest/text 约 39s 后 500（fastembed 对 hf-mirror 退避 3s→9s→27s 后抛裸 traceback）、CLI ingest/kb-reembed 同崩——"零配置离线走通全链路"不含 KB —— 给可操作报错（预下载指引/离线降级说明） —— 已完成：EmbeddingError(503) 含预下载/配置指引，CLI ingest/kb-reembed 捕获后打印指引；fastembed 内部 39s 退避不可控但报错已可操作（3b0540a）
- [x] **（审计）事件写放大与审批恢复分支分叉**【读码】：逐 token delta × keep=1000 × update_run 全量删插 run_events——长回答丢 tool.call、重放残缺、评测 tool_recall 误判；_execute 与 _execute_resumed 大段重复且已分叉：恢复分支无输出护栏/PII 脱敏、无记忆抽取、无 OTel —— 已完成：恢复分支提取 _finalize_success 共享收尾（输出护栏/PII/记忆/缓存/OTel 补齐）；事件增量写保持（fa22356）；并行批内 safe 结果停车时持久化（40b5f02）
- [x] **（审计）前端功能缺陷与安全**【读码】：评测对比把数据集名当评测 ID 发送（EvalsView.tsx evalCompare(dataset, baselineId)——必 404，功能不可用）；"停止"从第二条消息起取消旧 run（ChatView.tsx runIdRef 只在为空时赋值且从不清空）；RunsView 绕过 api.ts 直连 fetch 并复制 authHeaders（违反自家约定，且不查 response.ok）；新会话归属判断运算符优先级错误（`find(s => cond || items[0])` 恒取首项）；无 ErrorBoundary；API key 明文 localStorage + 输入框非 password；dangerouslySetInnerHTML（DOMPurify 默认配置不禁外链 img/a）+ 全站无 CSP；web 无测试无 lint —— 已完成：评测对比改用评测 ID、停止按钮清 runIdRef、轮询不重置选中、RunsView 走 api.ts、tool 卡按 call_id 配对、find 优先级、password 输入、ErrorBoundary、外链 noopener（8c11eaa）
- [x] **（审计）cli.py 零覆盖带来的缺陷**【实测+读码】：283 语句 0%（README 三条入门命令全在此）；audit-purge 不带 --days 打印">None 天"（cli.py 直接插值 args.days，default=None 未接配置 audit.retention_days）；mcp probe 永远找不到已配置服务器（_build_state 不调 startup，services.mcp 恒 None） —— 已完成：audit-purge 回落配置值、mcp probe 按配置装配、顺带修复 mcp 子命令组未绑 func 导致的整体 AttributeError、删死分支（3792477）
- [x] **（审计）多副本失效面未文档化 + 同步 Redis 阻塞事件循环**【读码】：SSE 订阅/_tasks/审批恢复/缓存失效/refresh-assets/metrics 全在进程内（文档只提限流与缓存有 Redis 方案）；限流与缓存的 Redis 客户端是同步的、跑在事件循环上（每请求最多 2×2s 阻塞），Redis 故障无日志无指标 —— 已完成：失效面已在 README 如实描述（05dbb8d） —— 补记：Redis 调用已 asyncio.to_thread 离载，check_general/chat 改 async（49d1948）
- [x] **（审计）限流缺口**【读码+实测】：未认证请求放行且不消耗预算（rate_limit 中间件 authenticate 抛异常即透传，实测配额 0 时未认证请求全部放行）；429 无 Retry-After、无 CORS 头（CORS 中间件在限流内侧，与 app.py 注释相反） —— 已完成：未认证按来源 IP 计匿名桶；429 带 Retry-After；CORS 中间件移到最外层（预检不耗预算、429 带 CORS 头）（cacc79d）
- [x] **（审计）统一错误格式收尾**【读码+实测】：routers.py 17 处 raise HTTPException 绕过 {"error":{…}} 统一格式（实测 404 返回 {"detail":…}）；对非 waiting_approval run 提交审批返回 500 而非 4xx（runner 的 ValueError 未映射） —— 已完成：StarletteHTTPException 全局处理器统一信封（含未知路由/405）；非停车 run 审批改 409（331de5b）
- [x] **（审计）评测隔离与断言有效性**【读码】：评测写全局应答缓存、记忆写共享 memory.db 无清理接口；start_run 抛错无 try/finally 会话残留；需审批用例停 waiting_approval 即判失败；LLM judge 分数不夹取（实测 7.0 原样通过）、答案可注入评分 prompt、阈值 0.6 硬编码；数据集仅 7 条且 refund 用例对"必须审批"零断言 —— 已完成：延迟预算改 run 墙钟、judge 分数夹取 [0,1]、阈值共享常量、eval 会话 try/finally；缓存隔离经 subject 键控（见 P1-7）（3f1762d）
- [x] **（审计）Docker/compose 与声明不符**【读码】：Dockerfile ARG INSTALL_EXTRAS 默认值把行内注释带进参数值（不带 build-arg 的 docker build 受影响）；compose --profile postgres/redis 在默认镜像下不可用（INSTALL_EXTRAS 缺相应 extras）、--env-file .env 不注入任何环境（compose 无 ${} 插值）；postgres 硬编码口令、无 healthcheck/depends_on；镜像全浮动 tag；.dockerignore 的 __pycache__/ 只匹配根目录 —— 已完成：ARG 注释移出行内、env_file 缺 .env 不报错并纠正 --env-file 语义、INSTALL_EXTRAS 预装 postgres/redis、postgres 参数化口令+健康检查（750b06a）
- [x] **（审计）审计链不完整**【读码】：chat 发起与 agent 内工具调用（含审批后实际执行的 dangerous 调用）不写审计表——工具级 listener 从未接线；P1"审计保留期"原需求的"定期清理任务"仍缺（现仅启动一次性 + 手动触发） —— 已完成：工具调用经事件 sink 落审计表（含审批后执行的 dangerous 调用，参数仓储侧脱敏）+ chat.send 审计 + 周期清理任务 MYAGENT_AUDIT__PURGE_INTERVAL_HOURS（cab0967）
- [x] **（审计）LangGraph 未安装时报错不可操作**【读码】：langgraph_adapter.py 裸 ModuleNotFoundError，违反自家"可选依赖降级给可操作报错"约定 —— 已完成：两处 import 包裹为可操作 RuntimeError；同提交顺带接线 registry.metrics（/metrics 工具指标真实产生）（3f1762d）

## 外审②（2026-11-29 第二轮独立复审）

> 证据为 文件:行/符号；与第一轮审计互补，全部当日修复并逐项带测试。

- [x] **（外审②）LLM 流式无 mid-stream 超时**【读码+实测】：resilient.py stream 的 `asyncio.timeout` 只护首 chunk（256-257 行），后续 `async for chunk in source`（293 行）无 idle 超时——provider 首包后挂起即无限悬挂 run（loop 预算只在步骤间检查，单个流内不生效）；chat() 全程有界，stream() 不对称 —— 已完成：逐 chunk idle 超时（`MYAGENT_LLM__STREAM_IDLE_TIMEOUT`/`MYAGENT_MODELS.*.stream_idle_timeout`，默认 120s，None 关闭恢复旧行为）；挂起按提供方故障计入熔断、`mid_stream` 标记上抛（fc97138）
- [x] **（外审②）/metrics /docs /redoc /openapi.json 免认证**【读码】：第一轮审计只收口了 /agents，三个运维端点仍对匿名暴露模型清单/成本指标/API schema/agent 拓扑 —— 已完成：OpsAuthGateMiddleware 纯 ASGI 门卫（居 CORS 内侧、限流外侧，401 统一信封）；auth 关闭的零配置演示放行；可信边界 `MYAGENT_OPS_PUBLIC=true` 豁免；/health 保持公开（健康检查依赖）（0196e64）
- [x] **（外审②）控制台零测试零 lint**【读码+实测】：web/package.json 仅 `tsc -b && vite build`，无 vitest/eslint——第一轮审计发现过（"web 无测试无 lint"）但未随条目关闭而解决；曾经的数据集名当 ID/运算符优先级类逻辑 bug tsc 抓不住 —— 已完成：vitest+jsdom 11 用例（markdown XSS/外域 img 过滤、ErrorBoundary 白屏兜底与恢复、api 客户端错误信封/请求头/URL 编码）+ eslint 9 平面配置；renderMarkdown 抽为纯模块（产物 hash 不变）；Makefile 增 web-test/web-lint（d5ab1b6）
- [x] **（外审②）httpx 与 httpx2 双 HTTP 客户端并存**【读码】：mcp_client/测试用 httpx2（openai/mcp SDK 强制），builtin HTTP 工具与 OCR 下载自选 httpx（qdrant/hf_hub 传递依赖）——一等依赖声明两个 HTTP 栈 —— 已完成：自选用法统一到 httpx2（API 兼容 fork），httpx 移出一等依赖（退为 RAG 传递依赖）；mcp/openai 强制用法不动（ee6a960）
- [x] **（外审②）韧性层三处小缺陷**【读码】：熔断 half-open 非单探针（docstring 声称 one probe，allow() 并发全放行）；is_retryable 按异常类名字符串匹配传输错误（SDK 重命名脆弱、同名业务异常误判可重试）；stream 跳过打开的熔断器无 LOG 事件（仅 chat 有） —— 已完成：half-open 单探针闸门；httpx2 真实类型匹配（模块 getattr 解析）；stream 补 LOG 且与 chat 措辞统一为 `circuit {state}`（4fa77d7）
- [x] **（外审②）evals 事件类型用字符串字面量**【读码】：metrics.py `e.type == "tool.call"` 仅因 str-Enum 相等性碰巧成立，与 loops/runner 发射点不同源 —— 已完成：改用 EventType.TOOL_CALL（52a46ef）
- [x] **（外审②）prompts 资产纯 CWD 相对路径加载**【读码+实测】：state.py 硬编码 `Path("prompts")/"agents.yaml"`——不仅 wheel 安装缺资产（见发布与包完整性条），任何非仓库根 CWD 启动都静默缺失热加载资产 —— 已完成：utils.resolve_asset（CWD 相对优先→包内副本兜底，绝对路径不参与兜底防 pathlib 前缀丢弃）接线 state/routers/cli 三处；wheel/sdist force-include prompts+datasets；临时 venv 实装验证非仓库 CWD 命中 site-packages 副本（75bba97）
- [x] **（外审②）记忆抽取 `|` 行协议——评估后不改**【读码】：黄金法则 5 的唯一例外，但属刻意设计——逐行独立解析（坏行跳过不影响其余）对弱模型比 JSON 更鲁棒（JSON 解析失败是整体失败），且 kind 白名单/importance 浮点/阈值过滤的逐行降级已完备；协议非 JSON，不违反法则 5 的适用范围



## P3 锦上添花

- [x] Docker Compose 一键部署 + GitHub Actions CI（lint + 离线测试）—— 已完成：CI 三作业（ruff / 离线测试+覆盖率 / npm ci+tsc 构建，OCR 缺权重自动跳过）（9ab87de）；镜像多阶段构建（node→python:3.11-slim，可编辑安装保持 src/+prompts/+web/dist/ 布局，非 root，/health 健康检查），compose 零配置离线演示一键启动，redis/postgres 走 profile，镜像实机构建并验证（3306acc）
  - [ ] CI 在当前 Gitee 远端不执行（工作流为 GitHub Actions 格式，Gitee 会静默忽略）——补 Gitee Go 流水线或镜像到 GitHub 后才真正生效
- [x] 覆盖率接入 —— 已完成并修正口径：`make coverage`（pytest-cov term-missing），`--cov` 来源统一由 pyproject `[tool.coverage.run]` 提供（原先 CLI 包名与配置路径双处指定会漂移），`fail_under=78` 门槛 + precision=1（0293de7、修正见随后的 fix 提交）。基线为**双口径**：CI 无 OCR 权重约 **82.8%**（权重缺失时 ocr_ppocrv6 268 语句计 0%）、本机含权重约 **86.2%**，单一百分比数字随环境漂移不可复现
- [x] Redis 二级缓存 —— 已完成：SemanticCache 两级（内存 LRU → RedisCacheBackend，命中回填内存层，不可达静默降级内存；双副本共享往返 + 故障降级测试）（d903914）
- [x] OTel 导出实测 —— 已完成：OTelBridge 注入式 exporter + 回溯时间戳导出；runner 终态事件流→span 导出接线（内存 exporter 端到端测试；f94de19）。真实 collector 对接仅差配置 endpoint
- [x] Qdrant / pgvector 向量库后端 —— 已完成：QdrantVectorStore（local/remote 双模式，接口与 SQLite 版对齐）+ build_vector_store 工厂按 vector_store.backend 切换（905d6f4）；pgvector 待需要时扩展 —— 后续 pgvector 实现与验证需 PostgreSQL 实例
- [x] Reranker 接入真实 cross-encoder 服务 —— 已完成：`RerankSettings.provider=cross_encoder` 走本地 sentence-transformers `CrossEncoder`（默认 BAAI/bge-reranker-base 中英双语，新增 `rerank` extra；权重约 1.1GB 首次重排自动从 hf-mirror 下载到 data/models/reranker/），惰性加载 + 推理离载 + 失败回落融合序（60s 冷却防每次检索卡下载超时），`rerank_score` 与质量门/控制台打通；离线测试注入假模型、真实推理 skipif（dbf6208）。HTTP /v1/rerank 类服务如需接入：`_maybe_rerank` 已鸭子化（任何带 `async rerank(query, chunks)` 的对象均可），实现同协议重排器即可（dbf6208）
- [x] 知识库文档更新去重策略 —— 已完成：同 kb+title 入库即更新（replace_existing 默认 True，False 恢复追加；全链路 CLI/API 透传）（aa45961）
- [ ] 多模态：图片理解入口（图片作为会话附件）
- [ ] 管理台：用户/Key 管理界面（当前靠环境变量配置）
- [x] **（审计）examples 条件离线**【读码】：五脚本 Settings(_env_file=None) 不读 .env 但仍读 shell 环境变量（导出 MYAGENT_LLM__API_KEY 即走真实端点）；冷缓存时 tiktoken/BGE 联网下载；轮询等待无超时（run 卡住则无限循环） —— 已完成：五脚本轮询加 180s 上限；.env.example 嵌入 provider 改 auto（openai 直填绕过离线回退的坑已消除）；shell 环境变量读取行为保留（如实文档化）（e1544b5）

## 技术债备忘

- [x] `AgentRunner._cancel_requested` 标志只写不读——"协作式取消"实际只有 task.cancel 一条路径；停车 run 的取消是无声 no-op（只能 approve/deny 收场，测试已钉住该契约），运行中 run 在循环步骤间也不消费该标志。要么接线（循环步骤间检查）要么删除，二选一 —— 已完成：随 run 生命周期收口删除该标志；停车 run 改为可直接取消（2acdb3d）
- [x] `RateLimiter.snapshot()` 引用不存在的 `_active_runs`（会话并发上限已移到 chat 路由统计非终态 run，本方法成悬空引用，调用即 AttributeError）—— 已完成：改为如实报告各桶 subject 数并补测试（00b0e98）
- [x] pytest `filterwarnings` 全局忽略 DeprecationWarning，会掩盖依赖库废弃信号（当前主要为 jieba→pkg_resources），应收窄为按来源忽略 —— 已完成：改为仅按消息忽略 pkg_resources 一条，其余 DeprecationWarning 重新可见（套件内已验证无其他来源）（8059536）
- [x] token 计数为启发式估算（utils.estimate_tokens），长上下文场景与真实 tokenizer 偏差需量化 —— 已完成：tiktoken o200k_base 精确 BPE 优先，未安装/编码文件不可下载时回退启发式（偏高约 25-45%，保守方向对上下文裁剪安全；偏差量化记录在 utils.py docstring）（142a3d6）
- [x] Supervisor 的 handoff 决策依赖模型输出合法 JSON——已有两次修正重试（纠正模板 + extract_json 修复），弱模型兜底再进一步：两次失败后从原文捞子代理名（单一命中即转交并标记 salvaged，多/零命中保持保守 final:true 降级）
- [ ] 沙箱为进程级隔离（rlimits + 超时 + 环境清洗），强对抗多租户场景需容器/gVisor 加固 —— 依赖部署环境提供容器运行时，代码内无法离线完成
- [ ] `default_models.yaml` 类的模型元数据（定价快照）会过期，考虑定期校准任务
- [x] **（审计）控制台残余加固**：未加 CSP 响应头；模型输出经 DOMPurify 后仍允许外域 <img>（隐私外连向量）；JSON 日志 formatter 在 `myagent serve` 入口不生效 —— 已完成：index/SPA 加 CSP/nosniff/Referrer-Policy；模型输出剔除外域 img/form；serve 入口日志格式尊重 log_format（JSON 此前永不生效）（e1544b5）
- [x] **（审计）死代码与死配置清点**【读码】：loops.py PlanExecuteLoop 步骤消息的 `+ … or "（无）"` 因运算符优先级恒真（兜底永不触发）；plan_execute 循环未接 budget.next_step（max_steps 不约束计划循环）；require_admin、issue_jwt（README 称"启用 JWT 登录"但无签发端点）、session:own/agent:run/trace:read/feedback:write/memory:* 权限定义后从未被检查；traces_enabled、audit.log_prompts 死配置；api.ts kbIngestFile 死代码；Makefile .PHONY 缺 web-dev/web-build/chat —— 已完成：require_admin/kbIngestFile 移除；注释漂移修正（PaddleOCR/minAreaRect/hash provider/OTel docstring/600s 语义）；.PHONY 补齐；mcp 死分支已删（3792477）（e1544b5）
- [x] **（审计）注释与实现漂移**【读码】：config.py OCRSettings docstring 写"PaddleOCR"（实际 PP-OCRv6 ONNX）、deskew 注释写"minAreaRect 估计角度"（实际二阶矩，ocr_ppocrv6.py 已声明弃用 minAreaRect）；EmbeddingSettings.dim 注释"only used by the hash provider"（hash 方案已移除）；FastEmbedEmbedder 全局改 os.environ["HF_ENDPOINT"] 不恢复；chat SSE 的 600s 注释写"per stream"实为"无事件上限"；observability/metrics.py docstring 称 OTel bridge 转发同样数据（实际只导出 span） —— 已完成：五处均随 e1544b5 修正，外审②逐条复核确认（PaddleOCR/minAreaRect/hash provider 字样已消失、600s 注释已如实），本条系修复后漏回勾
- [x] **（审计）测试套件质量**【读码】：test_llm 熔断半开测试 reset 0.05s 对 sleep 0.06s 仅 10ms 余量且同步 time.sleep（flaky）；test_rag 三处全局改 plt.rcParams 不恢复；test_mcp clash 连接未 disconnect（stdio 子进程可能泄漏）；test_platform/test_evals_adapter engine dispose 不在 finally；pass_rate>=0.5 断言（2 处）半数失败也通过；test_score_case_all_metrics 的 stub usage 无 latency_ms 却整体通过——把"延迟断言恒通过"钉成了预期；名不副实测试（"subagent missing" 实际已注册、"parity" 无对比、"parallel" 未验证并发）；RateLimiter/RedisCacheBackend 的 fake 未覆盖"30s 退避"与窗口过期语义 —— 已完成：熔断测试余量放大、rcParams 自恢复 fixture、mcp clash 连接回收、pass_rate 断言收紧 ==1.0；engine dispose 不在 finally 的两处保持原样（tmp SQLite 影响有限，残余）（e1544b5）
- [x] **（审计）循环层小缺陷**【读码】：memory_block/knowledge_block 裸 except 静默吞异常、无日志无事件（检索故障时"严格引用"代理静默无知识作答）；并行工具调用与危险工具同批时，已执行的 safe 工具结果随 ApprovalRequired 丢弃；ReAct 每步用同一 query 重复召回 memory/knowledge —— 已完成：memory/knowledge 裸 except 加日志；并行批内 safe 结果停车持久化、恢复不丢（40b5f02）；ReAct 召回提升到循环外（每 run 一次而非每步）。更正：原条目引用 e1544b5 为召回提升与日志的修复提交，经核对该提交不含 loops.py，属引用失实——两项实际落地于 f965721（全库核对第一批 高-1，另修复步骤提示词 `or "（无）"` 优先级兜底）
- [x] **（审计）发布与包完整性**【读码】：CHANGELOG 落后 8+ 实质提交（Docker/CI/Redis 限流/evals 路由遮蔽 fix/取消竞态 fix/覆盖率口径等）且 [0.1.0] 无对应 git tag；wheel/sdist 只含 src，prompts/agents.yaml 不随包分发（依赖可编辑安装的目录布局）；.env.example 的 EMBEDDINGS__PROVIDER=openai 照抄会绕过离线回退（嵌入发往真实端点）；全仓 httpx 与 httpx2 双 HTTP 客户端并存；进展：CHANGELOG 已补记审计批次（a844426） —— 全部收口（0.2.0 发版）：prompts/datasets 随包分发（外审② 75bba97）、.env.example 改 auto（e1544b5）、httpx 退为传递依赖（外审② ee6a960）、CHANGELOG 结构修正（553ea66）后 [Unreleased] 随发版转为 [0.2.0]、tag 补齐 v0.1.0（cc6aca9，审计前最后提交）与 v0.2.0（本发版提交）；app.py 的 FastAPI version 改为动态读 `myagent.__version__` 消除双处漂移


## 全库核对（2026-11-30 第一批，已全部修复）

> 2026-11-30 基于文档 → 代码逐项核对的评估结论（读 README/AGENTS/todo/CHANGELOG → 机械核对全仓约束 → 实际执行测试/覆盖率/打包 → 断网起服务黑盒实测 → 重点指控逐条读码亲验）。
> 标注说明：**【实测】**=亲手执行验证；**【读码】**=亲自读码确认；**【转述】**=深读发现、未逐行复核。
> 优点与总体判断见评估对话记录，本节只收缺点。
>
> **修复状态（2026-11-30）**：以下全部 32 项已修复并逐项提交（同一文件簇的相邻项合并提交），每条末尾附修复提交 hash。修复后全量测试 **252 用例全绿**（基线 222 + 回归 30）、ruff 全绿、前端 vitest 13 用例 + eslint 全绿。

## 🔴 高（安全 / 生产可用性）

1. **todo.md 存在虚假勾选（文档诚信问题）**【读码】：todo.md:115 声称循环层三项已随 e1544b5 修复，但 `git show --stat e1544b5` 的 19 个文件不含 loops.py；当前代码：记忆/知识召回仍在 `while True` 内每步执行（loops.py:306-308）、裸 except 无日志（loops.py:254,262，全文件无 `import logging`）、`+ … or "（无）"` 优先级 bug 原样（loops.py:374-377）。 —— 已修复（f965721）
2. **沙箱文件系统完全不隔离，且以 uid=0 运行**【实测】：沙箱代码读到 /etc/hostname、预置哨兵文件，并列出仓库根目录（含 .env 文件名）；可向服务进程发信号、可只读打开主库（7 张表全见）。README 只说"进程级隔离"，未说明宿主文件全部可读；`/proc/<pid>/environ` 读不到是唯一防线。沙箱与 API 同机部署时 .env 真实 key 距沙箱只差一次 `open()`。 —— 已修复（e77b418）
3. **审批存在双执行窗口（TOCTOU）**【读码】：routers.py:284 读库检查 → runner.py:639 仅改内存状态 → 656 行执行工具 → 668 行才落库。并发/重试的两次审批都能通过检查，危险工具（退款）执行两次。全仓无 run 级锁、无条件 UPDATE。 —— 已修复（e436e51）
4. **照 README 部署 = 固定 admin key 暴露全网卡**【读码】：.env.example:33 未注释的 `change-me-admin-key` + docker-compose.yml:24 `"8000:8000"`（绑全部网卡）+ README:126 却写 127.0.0.1:8000；告警只看 Settings.host（config.py:383），CLI `--host 0.0.0.0` 不触发（cli.py:124，Dockerfile 恰用此路径），`startswith("dev-")` 罩不住固定 key。 —— 已修复（b4deb21）
5. **事件持久化与状态翻转非原子，非 SSE 客户端确定性丢事件**【实测】：`_finalize_success` 在 runner.py:543 先落状态（completed），经过记忆抽取（一次 LLM 调用）和缓存写入后才在 562 行落事件。examples/CLI demo 一看到 completed 就退出并 `aclose()` 取消收尾任务——埋点复现：office 只剩 8 条事件、supervisor 0 条；运行态库 50 个 run 中 7 个经审批的 run 有 5 个无终结事件、9 个完全无事件。SSE 路径靠 routers.py:198-207 的 3 秒轮询屏障才躲过。README"断线经 run_events 重放"对这些路径不成立。 —— 已修复（972379c）
6. **成本预算对真实 Provider 恒为 0**【读码】：流式路径 `Usage.from_openai` 不填 cost（types.py:49-54；openai_compat.py:216,231），loops.py:154 只能累加到 0。`max_cost_per_run` 形同虚设，评测成本断言恒通过。README"预算（步数/成本/墙钟）硬约束"中成本一项不成立。 —— 已修复（fa75bbe）
7. **并发 run 互相覆盖会话历史**【读码】：run 开始快照（runner.py:362）→ 收尾整体替换（runner.py:540）→ 仓储前缀不符即全量重写（repository.py:121-124）。A 收尾抹掉 B 的消息、B 收尾抹掉 A 的。与"每会话并发 3 个 run"（config.py:255）组合即静默丢历史。 —— 已修复（972379c）
8. **混合检索的 BM25 腿从未接线**【读码】：service.py:41 构造 HybridRetriever 不传 `bm25` → retriever.py:155 落空索引 → :173 永远查空；service.py:55-63 维护的索引无任何读取方（全文件搜小写 bm25 零命中）。README"BM25+向量 RRF 融合"半虚，"异维块降级 BM25"不成立（异维块直接查不到），订单号/错误码类精确匹配失效。 —— 已修复（92bbe02）
9. **熔断 half-open 探针被取消即永久卡死**【读码】：resilient.py:117 置 `_probing=True`，仅 record_success/failure（:123/:133）复位；stream 的消费者放弃分支（:339-344）和 finally（:361-363）都不调它们。探针在途时用户点"停止"→ 该模型永久跳过，单模型部署从此全报 `no model available`，无任何日志。 —— 已修复（2680704）
10. **多副本下启动收口会误杀存活进程的 run**【读码】：`reconcile_orphan_runs` 每个进程启动都全局执行（repository.py:193-209、state.py:186-187），滚动发布会把其他副本正在跑的 run 标 failed。 —— 已修复（bf9ab8b）

## 🟡 中

11. **Supervisor 的转交指令从未送达子代理**【转述】：instruction 只进事件，run_one 形参未使用（loops.py:621-631）——"分类转交专家"名存实亡，子代理直接答原始问题。 —— 已修复（93e8f61）
12. **收尾在 try 之外，取消/异常落在收尾 await 上 run 卡 running**【读码】：`_finalize_success` 在 try/except 之后调用（runner.py:487/737），三次即楔死会话并发槽；停车取消的终态事件发在无订阅者的新 emitter 上（runner.py:772-777），SSE 收不到。 —— 已修复（03c8dda）
13. **输出护栏晚于流式输出**【读码】：delta 已实时推给客户端（loops.py:156-161）之后才在 runner.py:517-525 做 `check_output`——被拦截内容客户端已收完；run_events 库里 PII 不脱敏。超长输出（>12000 字符）还会跳过 PII 与 block 检查（guardrails.py:92-94）【转述】。 —— 已修复（03c8dda）
14. **摘要每步重算**【读码】：context_engineering.py:183-192 无变化检测 + loops.py:309 每步调用 → 长会话 LLM 调用翻倍，且摘要调用不计入任何预算。 —— 已修复（fdec164）
15. **默认配置下"办公写操作先确认"不成立**【实测】：send_email/create_calendar_event 为 write 级免审批（默认策略 `dangerous` 只拦 dangerous，config.py:182 + core/tools/base.py:309），实测邮件/日程直接执行；office 示例的审批分支是死代码。 —— 已修复（90c67e9）
16. **工具调用 id 跨步骤重复**【实测】：离线演示模型每步都从 `call_0_0` 起号（fake.py:127），前端历史配对是跨全消息的 Map（ChatView.tsx:230-233）→ 后一步结果覆盖前一步，工具卡显示错乱；审计关联键同样弱化。 —— 已修复（621bcaa）
17. **OCR 权重下载无完整性校验**【实测：grep 零命中】：半截文件会被永久当作有效模型（ocr_ppocrv6.py:58-62 直写最终路径、:88-93 只查存在非空）；硬编码第三方镜像。 —— 已修复（d0d1be8）
18. **无数据库迁移**【实测：grep 零命中】：只有 `create_all`，升级加列不出现在旧库；reconcile 与枚举改名都可能读不出旧行。 —— 已修复（e240d48）
19. **Qdrant 后端三处名不副实**【转述+读码】：维度硬编码 512（qdrant_store.py:38）、检索只取 1 万条不翻页、kb-reembed 在 Qdrant 上必然失败。 —— 已修复（4972c14）
20. **API 上传 PDF 页码恒空**【读码】：service.py:86 硬编码 `page_map = None`；本地路径的 page_map 也会随块重叠漂移【转述】。 —— 已修复（d9cc21b）
21. **plan_execute 不受 max_steps 约束**【读码】：`budget.next_step` 全类未调、硬编码 `steps[:12]`（loops.py:367-436）；审批打断计划后从头重跑、重复副作用【转述】。 —— 已修复（93e8f61）
22. **审批恢复的预算与权限漂移**【转述】：恢复时新建 LoopBudget 全归零（runner.py:642-646）、principal 硬编码 editor（runner.py:647）。 —— 已修复（03c8dda）
23. **外围暴露面**【实测/读码】：CORS 反射任意 Origin 且允许凭据【实测】；CSP 无 frame-ancestors【实测】；/health 泄露全部 agent 与 18 个工具名【实测】；MCP 无注解远端工具默认 WRITE 免审批（mcp_client.py:29-35，默认策略只拦 DANGEROUS）【读码】。 —— 已修复（03c8dda）
24. **前端 API key 仍明文存 localStorage**【读码】：App.tsx:105；输入框 `type="password"` 已落地（App.tsx:149）。CSP 严格所以风险可控，但与"加固完成"的表述有差距。 —— 已修复（fdec164）

## 🟢 低

- `make demo` 读 CWD `.env`（config.py:289）——在仓库根执行"离线一键演示"实际会调真实模型花额度【读码，未执行】。 —— 已修复（ce87cdf）
- CI 用普通 `pytest` 而非 `test-offline`（ci.yml:31），禁网机制未接入 CI。 —— 已修复（ce87cdf）
- 离线模式 `agent.started` 事件谎报 `model: glm-4-flash`【实测】。 —— 已修复（ce87cdf）
- 检索延迟指标生产装配下永不产生【转述】。 —— 已修复（ce87cdf）
- JWT 无签发端点但 README 写"启用 JWT 登录"（`issue_jwt` 零调用方）【转述，与 todo.md:112 一致】。 —— 已修复（1165d55）
- 关键变量 `MYAGENT_ENVIRONMENT` 全仓无文档【转述】；production 检查不覆盖 jwt_secret 强度【转述】。 —— 已修复（1165d55）
- embedding `HF_ENDPOINT` 改进程环境变量不恢复（embeddings.py:62）【转述】。 —— 已修复（1165d55）
- `ssrf` 存在 DNS rebinding TOCTOU 窗口：check_host 先解析校验、httpx2 客户端连接时再次独立解析【读码】。 —— 已修复（1165d55）

## 修复优先级建议（已全部完成）

1. ~~审批原子化 + 沙箱文件系统边界~~ → e436e51 / e77b418
2. ~~事件落库时机 + 会话并发写冲突~~ → 972379c
3. ~~假勾选回改 todo、BM25 接线、流式 cost~~ → 58bd8e1 / 92bbe02 / fa75bbe
4. ~~.env.example 固定 key、compose 回环~~ → b4deb21
5. ~~探针 finally 复位 + 收尾纳入 try~~ → 2680704 / 972379c

## 全库核对第二轮（2026-11-30，已全部修复）

> **修复状态（2026-11-30 当日）**：以下全部 32 项已修复并逐项提交（同一文件簇的相邻项合并提交），每条末尾附修复提交 hash。修复后全量测试 **299 用例全绿**（基线 252 + 回归 47）、ruff 全绿、前端 vitest 43 用例 + eslint 全绿。CHANGELOG「2026-11-30 全库核对批次·第二批」中的「高/中/低-N」编号即本节条目号。
>
> 方法：先读文档（README / AGENTS / todo.md / CHANGELOG）→ 实际执行基线（`make lint` 全绿、pytest **252 用例全绿**、前端 build / vitest **13 用例** / eslint 全绿，与文档基线一致）→ 离线起服务黑盒实测（认证门、错误信封、CSP、审批停车恢复全链路、事件重放契约）→ 分模块逐行核对（5 路独立复审：安全外围 / RAG / core 循环运行时 / db-server-evals-可观测 / web 前端）→ 高危与"修复无效"项由主审逐一复现或读码复核。
> 标注说明：**【实测】**=亲手执行/复现验证；**【读码】**=逐行读码确认（机理确定性成立）；**（代理实测）**=复审代理复现、主审读码复核。本节只收缺点，优点与总体判断见评估对话记录。
> 编号说明：本节为**第二轮**独立编号（高 1-7 / 中 8-17 / 低 18-32），与上方第一批「全库核对」节编号无引用关系；条目文中不带「本轮」的 高/中/低-N 引用指第一批条目。
>
> **上轮修复回退核对总结**：第一批 32 项修复中绝大多数经实测确认真实落地（详见各条）；以下声称未兑现——低-3（演示模型真名）→ 本轮 17；低-8（SSRF 对端复检）→ 本轮 8；中-14（摘要复用）→ 本轮 15；高-2（沙箱监狱）→ 可逃逸+可写 venv，本轮 1/2；中-18（列迁移）→ SQLite 落地但 PostgreSQL 崩溃，本轮 6；中-19（Qdrant reembed）→ 落地但按库过滤清空他库，本轮 7；中-20（页码透传）→ 落地但页码仍漂移，本轮 13；高-3（审批原子认领）→ 落地但认领后校验失败无回滚，本轮 3；高-9（探针卡死）→ 落地但首包窗口漏网，本轮 4；中-22（principal 保留）→ 正常路径落地、重启路径仍回落 editor，本轮 24。

## 🔴 高（安全 / 生产可用性）

1. **沙箱文件监狱可被经典 double-chroot 逃逸**【实测】：`tools/sandbox.py:212` `exec chroot "$J"` 后，`unshare -r` 用户命名空间内子进程保留全部 capabilities（含 CAP_SYS_CHROOT，无 prctl 裁剪）——项目自己的 `run_python` 实测：沙箱代码 `mkdir /esc; chroot /esc; chdir 上爬; chroot .` 后列出宿主根 25 个目录、`.env` 可见（3090 字节）。第一轮高-2 的"文件监狱（宿主任意路径不可见）"对恶意代码不成立，README「安全设计」整节需如实收窄。 —— 已修复（729c6f4）
2. **venv / 系统目录 bind 挂载无 `-o ro`，沙箱可写真实 venv → 持久化代码执行**【实测】：`sandbox.py:206` `mount --bind "@VENV@"`（无 ro；:197 `/usr` 同），实测沙箱代码向 `.venv/lib/python3.11/site-packages/` 写文件宿主侧可见——写入 `.pth` 即任何从该 venv 启动的新解释器（主 API 进程重启、worker、CLI）执行其中代码。与条目 1 组合 = 沙箱 → 宿主持久化 RCE 链。 —— 已修复（3629cc3）
3. **审批"先认领后校验"，一次 stale 请求永久楔死 run**【实测】：`core/runtime/runner.py:695` 先 `transition_run_status`（waiting_approval→running），`:701-702` 才校验 `tool_call_id`，认领后无任何回滚路径。离线服务实测：错 id 审批 409 → run 停在 `running`、`pending_call` 未清；正确 id 重试 409；`cancel` 返回 false——run 永久占据并发 slot，无 API 可救。认领与任务创建之间（:697-759）其他异常同样楔死。 —— 已修复（1a6b5ae）
4. **熔断 half-open 探针在"首包等待中被取消"时永久卡死**【读码】：`core/llm/resilient.py:302-321` 首包段只有 `except Exception`（:311，CancelledError 不入）与 `StopAsyncIteration` 分支——消费者在此窗口取消，`allow()` 已置的 `_probing` 无人复位（chat 路径 :235-239 与首包后的 finally :376-383 都有 `record_aborted`，唯独此窗口漏）。provider 抖动 + 用户点停止即可触发；单模型部署从此全报 `no model available`。第一轮高-9 的同类回归口。 —— 已修复（329873b）
5. **plan_execute / supervisor 审批恢复后整个编排从头重跑**（代理实测，主审读码复核）：步骤内消息是 `_execute_step` 局部变量（`loops.py:480-505`），工具请求/结果从不落 `state.messages`；supervisor 报告同理（:577-613）。停车→批准后 runner 重入 `loop.run`（`runner.py:768-783`）——实测退款步骤恢复后重新 planning 并以**新 call id 再次要求同一退款**（二次停车）；未被审批门覆盖的 WRITE 工具（如 create_ticket）在恢复时**静默重复执行**。"审批恢复"语义只对 ReAct 成立。 —— 已修复（cf2b0da、4eb163a）
6. **PostgreSQL 部署启动必崩：列迁移用 `PRAGMA` 无方言分支**【读码】：`db/models.py:190` 无条件 `PRAGMA table_info`（对照 `:154` 连接期 PRAGMA 有 `startswith("sqlite")` 守卫）+ `server/state.py:183` startup 无条件 `init_db`——PG（compose `--profile postgres`）首次启动即语法错误 crashloop，与 models.py 模块 docstring "PostgreSQL works unchanged" 矛盾。 —— 已修复（f071092）
7. **Qdrant 后端按 KB 过滤的重嵌入清空其他知识库全部向量**（代理实测，主审读码复核）：`rag/service.py:344-357`——`all_chunks`（全量块）是死变量从未参与回填；`recreate_collection_for_dim` 删整个 chunks 集合，回填只含选中 KB 的**失配**块。实测两 KB 各 3/4 块，`reembed_mismatched(kb="kb1")` 后 kb2 归零、kb1 的已匹配块向量同样丢失，检索只剩 BM25 腿。与中-19 修复声称的"整批回填全部块"不符。 —— 已修复（5362d09）

## 🟡 中

8. **SSRF"连接后对端 IP 复检"是死代码（低-8 修复无效）**【实测】：`tools/builtin.py:179-181` 读 `response.peer_addr` / `extensions["peer_addr"]`——httpx2 2.16.2 与 httpcore 源码 grep 零命中，真实 loopback 请求 extensions 仅 `http_version/reason_phrase/network_stream`，`peer` 恒 None，复检永不执行。DNS rebinding 防护实际只剩连接前 `check_host`（TTL-0 DNS 可在 resolve 与 connect 之间换解析），内网请求照常发出且响应完整返回模型。该修复无任何测试。 —— 已修复（c682e98）
9. **审批 deny 路径产生重复/污染的工具协议消息**【读码】：`runner.py:748` 无条件补 `assistant(tool_calls)` 消息，但停车时该请求已随会话持久化——approve 路径 :744-745 有去重守卫，deny 没有。恢复后发给模型的序列含两条同 id 的 tool_call 请求，`sanitize_for_provider`（core/tools/base.py:265-267）在两者之间合成 "(tool result unavailable)" 假工具结果——严格 OpenAI 兼容端点可能拒收，弱模型会被误导。 —— 已修复（f980504）
10. **`_finalize_success` 无异常/取消兜底，收尾窗口故障使 run 永久 RUNNING**【读码】：`runner.py:546` 调用在 try/except 链**之外**（上方 except 只覆盖 `loop.run`），实现体（:558-629）亦无兜底——收尾期输出护栏/记忆抽取/`_persist_session`/`update_run` 抛错或被取消 → 裸异常上穿，run 永远 `running`、无 `run.failed` 事件、`request_cancel` 无法补救（并发 slot 同条目 3 被占用）。 —— 已修复（f653194）
11. **同会话并发收尾的会话合并仍有竞态丢消息窗口**（代理实测，主审读码复核）：`runner.py:377-398` `_persist_session` 是"读库→按 id 合并→save_session"三步无锁；`db/repository.py:121-124` 前缀不符即回退**全量 delete+重插**。A/B 各读到相同基线、各自追加后先后落库，后写者按前缀不符全量重写 → 先写者尾部消息静默丢失——与 :383 注释"互不覆盖、不丢数据"不符（每会话并发上限 3，窗口真实存在）。 —— 已修复（7647142）
12. **银行卡 PII 正则双向失准**【实测】：`security/redact.py:20-22` 模式 `(?:\d{4}[ -]?){3}\d{1,3}` 只匹配 13-15 位——实测 16 位卡号（连续/空格分隔）完全不脱敏、19 位连字符卡号被**截半**遮掩（`6222-***-…-345` 残留尾段），而 13 位毫秒时间戳与工单号反被改写成 `***-****-****-****`（`check_output` 会以此改写答案）。注释声称 "16-19 digits … left alone" 与行为完全相反。 —— 已修复（d6b5c57）
13. **上传文件引用页码系统性漂移/丢失（中-20 修复只接通了透传）**【实测】：`rag/chunking.py:119` `offset += len(chunk.text)` 把注入的标题前缀（:83）与 overlap 重复（:55）一并累计，而 page_map 映射原始文本偏移——两页文档 8 块实测：混合边界块标错页、纯第 2 页内容的 3 个尾块 `page=None`；叠加 `rag/parsers.py:88-91` page_map 在 `_clean` 之前累计（实体/空格规整改变长度后边界错位）。多块上传文件的引用页码不可信。 —— 已修复（dbf7ea6）
14. **SQLite 向量库共享连接无串行化，并发入库崩溃**（代理实测 12 轮复现 1 次，主审读码复核）：`rag/store.py:64` `check_same_thread=False` 无锁，`:111/:167` execute 与 commit 两步——A 线程隐式事务被 B 线程 commit 提前收掉 → `sqlite3.OperationalError: cannot commit - no transaction is active`。并发上传/入库接口随机 500（knowledge.db 亦无 WAL/busy_timeout，见低-25）。 —— 已修复（b464719）
15. **滚动摘要"窗口缓存复用"在真实循环中永不命中（中-14 修复无效）**【读码】：机制与接线都在（`context_engineering.py:190-195` prior 比对、`loops.py:314-332` 缓存传递），但 ReAct 每步追加 assistant/tool 消息 → `split_history` 的 `boundary = len(messages) - keep_last`（:94）每步前移 → 被压缩窗口 id 序列必变 → `prior[0] == basis` 恒 False。现有单测只用同一 history 复调 build 断言复用，未覆盖真实步进；"长会话 LLM 调用减半"的性能目标实际未达成。 —— 已修复（d66e7fe）
16. **零权限主体可发起完整 LLM run 消耗预算**【实测】：`agent:run` 权限定义后全仓从未被 `require`（`security/permissions.py:21,44`）；`/api/v1/chat`（`routers.py:146`）只要求已认证。实测 roles=[] permissions=[] 的 key 调 chat 返回 200、run 正常发起（工具调用会被按风险权限拦住，但模型调用本身不受限，chat 限流是唯一闸门）。 —— 已修复（3191797）
17. **离线 `agent.started` 仍谎报 `glm-4-flash`（低-3 修复无效）**【实测】：低-3 只把 DemoLLM 实例名改为 `demo-rules`（`server/state.py:221`），但事件读的是 `RouteDecision.model` = `spec.model`（`core/llm/router.py:229-231,266`，`loops.py:151` 发射）——离线服务实测 SSE 首帧仍 `{"model": "glm-4-flash"}`；`tests/` 无任何 demo-rules 用例钉住。修复与 CHANGELOG 声称不符。 —— 已修复（d12bcd9）

## 🟢 低

18. **端点权限缺口两处**【实测】：`GET /api/v1/kb/documents`（`routers.py:442-445`）缺 `kb:read`（对照同文件 `/kb/search` 在 service 层强制 403）；`GET /api/v1/evals`（`routers.py:500-504`）缺 `eval:run`（兄弟端点 :517/:545 都有）——零权限 key 实测均 200，可枚举文档元数据与评测历史。 —— 已修复（362412a）
19. **run_events 持久化不脱敏，与审计口径不一致**【读码】：TOOL_CALL 事件携带原始 arguments 落 `run_events` 表（`repository.py:157-166`）并经 `GET /runs/{id}/events` 原样回放；同一 payload 落审计表时走 `redact_mapping`（:248）——违反 redact 模块"凭证不落盘"的自身口径。 —— 已修复（4c478ef）
20. **Redis 应答缓存后端两点**【读码】：`RedisCacheBackend` 用 `pickle.loads` 反序列化共享存储内容（`cache.py:51,57`——共享实例被写入即成反序列化攻击面，建议换 JSON/消息边界格式）；任一次 Redis 异常后 `_available=False` 永久降级不再探测恢复（:75-77,109-110，Redis 恢复后须重启进程）。 —— 已修复（570cf5b）
21. **`HF_ENDPOINT` 恢复只覆盖成功路径（低-7 修复不全）**（代理实测）：`core/llm/embeddings.py:64-65,93-94` 恢复逻辑在 `_ensure_loaded` 成功路径内——加载失败后进程环境仍指向 hf-mirror，后续所有 HuggingFace 下载被永久导向第三方镜像。 —— 已修复（90139df）
22. **负数 `limit` 绕过上限钳制**（代理实测）：`routers.py:228,556` 只夹上界 `min(limit, N)`——SQLite 下 `LIMIT -1` 语义为无上限（admin 场景全表返回）；PostgreSQL 下 `LIMIT must not be negative` 500。 —— 已修复（52f60e2）
23. **production"默认沙箱目录"检查只匹配字面量**（代理实测）：`config.py:393` `== Path("data/sandbox")`——改 `MYAGENT_DATA_DIR` 未显式设 sandbox_dir 的生产部署（sandbox_dir 变 `<data>/sandbox`）绕过该护栏。 —— 已修复（d039e2a）
24. **审批恢复的 principal 登记表重启即失效**【读码】：`runner.py:735-737` `_principals` 为进程内存——重启后 waiting_approval run 恢复时回落 `Principal.from_roles(session.subject, ["editor"])`（仅 warning），viewer 发起的危险工具 run 经"重启→审批"以 editor 权限执行（中-22 修复的正常路径不受影响）。 —— 已修复（df66968）
25. **knowledge.db 未配 WAL/busy_timeout**（代理实测）：`rag/store.py:61-91` 无任何 PRAGMA（实测 `journal_mode=delete`；主库的 WAL 在 `db/models.py:160-161`）——AGENTS.md「已知坑」的 SQLite 并发说法只覆盖 db/；服务运行中并行跑离线脚本会 database is locked。 —— 已修复（921f38d）
26. **前端：流式进行中切换会话串屏**【读码】：`ChatView.tsx:54-61,135-157` `openSession` 无 busy 守卫——旧流的 `onEvent` 持续写新会话视图、结束后按闭包旧 id 覆盖新会话消息，审批卡也会重现；`:189-193` `decide()` 裸 `setTimeout(800ms)` 同族（无清理）。 —— 已修复（ffff410）
27. **前端：改版批次自身引入死控件与令牌悬空**【读码+grep 实测】：`ChatView.tsx:284` 给 `.session-list` 加 `collapsed` 类但 `styles.css` 只有 `.sidebar.collapsed` 规则——收起按钮除图标变化外毫无效果（提交声称"浏览器实测折叠 52px"与该子功能不符）；`ToolsView.tsx:82`、`EvalsView.tsx:124` 引用的 `var(--panel-2)` 在改版后 CSS 中已无定义——工具调试输入框/输出与数据集下拉背景透明。 —— 已修复（539ff53）
28. **前端：核心操作键盘不可达**【读码】：会话项是裸 `div onClick`，"改名/删"是无 href、无 role/tabIndex/键盘事件的 `<a>`（`ChatView.tsx:288-318`；`EvalsView.tsx:143-149`、`RunsView.tsx:56` 同类）——键盘用户无法切换/改名/删除会话、点选评测历史与 run 详情。 —— 已修复（d8ff43c）
29. **前端：深色主题 FOUC、不跟随系统偏好、SSE 无重连**【读码】：`.dark` 在 useEffect（首次绘制后）才挂（`App.tsx:89-92`），index.html 无 hydrate 前内联主题脚本；全 src 无 `matchMedia`/`prefers-color-scheme`；`api.ts:236-281` SSE 解析了 `id:` 但无断线重连、服务端 `?after_seq` 重放端点客户端未接——网络闪断整流丢弃只能重发。 —— 已修复（f4b808d）
30. **配置期弱凭据告警不感知 CLI 生效地址（误报）**【实测】：`.env` 设 `MYAGENT_HOST=0.0.0.0` 且 CLI 传 `--host 127.0.0.1` 时，配置期告警按 `Settings.host` 打印"监听 0.0.0.0（非回环）"而 uvicorn 实际绑回环——告警文本与事实相反（cli.py:125 的生效地址复查只补"该告警不触发"的情况，不纠正已误触发的配置期告警）。 —— 已修复（89a4659）
31. **`MYAGENT_DATA_DIR` 与 `MYAGENT_DATABASE_URL` 解耦**【实测】：`config.py:315,322,323`——database_url 默认 CWD 相对 `./data/myagent.db`，设 data_dir 不搬库；在无 `data/` 目录的 CWD 首次 `myagent serve` 直接 `unable to open database file`（`ensure_dirs` 只建 data_dir 自己）。 —— 已修复（f0949ec）
32. **杂项打包**：
    - 【读码】`state.py:207-211` shutdown 不 dispose DB engine；`state.py:131-135` 与 `app.py:32-33` 双重创建 OTelBridge（一份 BatchSpanProcessor 成孤儿）。
    - 【读码】`routers.py:170-175` 会话并发上限是 check-then-act（软限制）、超限抛裸 `AppError(429)` 信封 code 落 `app_error` 且无 Retry-After；`:185` create_task 未持引用；`:23` `ChatRequest.create_session` 死字段。
    - 【读码】`db/models.py:202-204` 列迁移对 callable default 生成 `DEFAULT <function …>` 非法 DDL（当前 schema 未触发，潜伏雷）；`repository.py:113-115` 前缀比对只看 id，前缀消息原地修改静默不落库。
    - （代理实测）`rag/qdrant_store.py:148-155` 集合就绪后换嵌入维度，新入库抛裸 `ValueError`（不可操作，唯一出路 kb-reembed 无指引）；`rag/service.py:357` Qdrant 分支提前 return，重嵌入不计 metrics。
    - （代理实测）`rag/retriever.py:257-260` LLM 重排把候选文本无分隔拼入 user 消息——文档内容可注入 `{"order": [3,2,1]}` 操纵排序（限于排序操纵）。
    - 【读码】`rag/service.py:277,120,89-93` 检索/分块/BM25 增量在事件循环上直跑（大 KB 阻塞并发请求），违反 AGENTS.md「CPU 密集走 run_sync」约定。
    - （代理实测）`rag/ocr_ppocrv6.py:49,270-274` 行裁剪固定 4px 外扩（非官方按周长 unclip）——首字符偶发截断（"Invoice"→"nvoice"）。
    - 【读码】`sandbox.py:186` 监狱临时目录 `/tmp/.myagent-jail-$$` 在 pidns 下 `$$` 恒 1——并发执行共享同名目录，先结束方 umount+rm 后并发方 chroot 失败（fail-closed，非越权）。
    - （代理实测）`tools/builtin.py:112-113` 私网判定 `is_private` 不含 CGNAT `100.64.0.0/10`（Tailscale/运营商 NAT 解析不被拦）。
    - 【读码】`loops.py` plan_execute 迭代上限 `getattr(settings, "step_max_iterations", 3)` 兜底 3 与 config 默认 5 不一致；TOOL_CALL 事件在执行前全量发出（未执行的调用也计数，评测 tool 计数虚高、SSE 卡片悬空）；`loops.py:156-158` provider 每 chunk 回报 usage 时成本/ token 成倍计入预算。
    - 【实测】`prompts/agents.yaml` 头注"缓存按文件 mtime 失效"漂移（实现早已改内容 blake2b，spec.py:121-146）。

    **—— 本条杂项已全部修复**：杂项① 5516431；② 5516431；③ d69f26b、ffd53fa；④ 6d64b10（metrics 已随 5362d09）；⑤ 3f7926b；⑥ c6ac91a；⑦ aabe35e；⑧ 6bbb524；⑨ c78db96；⑩ a018e2b（TOOL_CALL→TOOL_RESULT 计数口径与 usage 逐帧计入另见 e5d5ff6、246ff18）；⑪ 头注随文档提交更正。

## 修复优先级建议（已全部完成）

1. 沙箱：chroot 后 drop capabilities / 改 pivot_root + bind 全部 ro（除工作区）；或如实收窄 README 并要求容器级隔离（条目 1/2）
2. 审批认领改为"校验通过后再认领"或失败回滚；half-open 探针首包段补 `record_aborted`（条目 3/4）
3. plan_execute/supervisor：步骤中间消息落 `state.messages`（恢复语义），deny 补去重守卫（条目 5/9）
4. `_finalize_success` 纳入 try/except 并终态化（条目 10）；列迁移加方言分支（条目 6）；reembed 回填 `all_chunks`（条目 7）
5. 三个"修复无效"重做并补测试：SSRF 对端复检（改用 transport 层 peer 或 local_address）、摘要复用键、demo 模型名（条目 8/15/17）

## 全库核对第三轮（2026-11-30，已全部修复）

> **修复状态（2026-11-30 当日）**：以下 21 项 + 真实 API 回归补遗 2 项已全部修复并逐项提交（每项一笔提交，同一项的代码+回归测试+CHANGELOG 同笔），每条末尾附修复提交 hash。修复后全量测试 **329 用例全绿**（基线 299 + 本轮回归 30）、ruff 全绿、前端 vitest 43 用例 + eslint + build 全绿；覆盖率 86.4%→**88.5%**（cli.py 0%→54.4%）。基线数字已同步 README/AGENTS。本节原为独立清单文件，随并入移除，全库不再引用；CHANGELOG「2026-11-30 全库核对批次·第三轮」中的「高/中/低-N」编号即本节条目号。
>
> 方法与口径沿用前两轮：先读文档（README / AGENTS / todo.md / CHANGELOG）→ 实际执行基线 → 隔离环境离线起服务黑盒实测 → 核心模块逐行读码 → 对每条指控用 ScriptedLLM/HTTP 亲手复现；另以仓库 .env 的真实 GLM（glm-5.3-flash）做端到端回归（审批链路/缓存/SQL/评测/取消/PII 落库）。标注说明：**【实测】**=亲手执行复现；**【读码】**=逐行读码确认机理。本节只收缺点。
>
> **基线复核（全部属实）**：`make lint` 全绿；pytest **299 用例全绿**；vitest **43 用例全绿**；eslint 全绿；`tsc -b && vite build` 成功；覆盖率 **86.43%**（文档口径 86.4%，一致）。上两轮 64 项修复逐项抽查（审批原子认领与回滚、终态 stage→update_run→flush 契约、会话合并锁、BM25 接线、页码映射、流式计价、Luhn 卡号脱敏、熔断两条取消路径、Redis JSON+退避、缓存 subject 键控、SSRF 钉住解析、沙箱 pivot_root+ro 绑定、PG 方言守卫、列迁移 callable default、控制台 SSE 续播等）确认真实落地。
>
> 编号说明：本节为**第三轮**独立编号（高 1-5 / 中 6-12 / 低 13-21；补遗 22-23 为真实 API 回归发现），与前两节无引用关系；条目文中不带「本轮」的 高/中/低-N 引用指第一批条目。

## 🔴 高（安全 / 生产可用性）

1. **plan_execute / supervisor 停车 run 被取消后，scratchpad 恢复快照残留并劫持同会话下一个 run**【实测】。停车时恢复快照写入会话 scratchpad（`loops.py:497-517`、`loops.py:786-793`），但取消（`runner.py:943-971 _cancel_parked`）与失败终态（`runner.py:577-595 _fail_run`）都不清理它；只有"恢复后正常完成"路径会 pop（`loops.py:491-493`、`:772-773`）。实测两例：① supervisor 会话停车→取消→发"你好，请介绍一下你自己"，新 run **跳过主管决策**，直接续跑旧 customer_service 子代理，检索词仍是旧任务的"我要退款，订单号 ORD-1001…[主管指令] 查询订单状态"；② plan_execute 会话同样复现，模型收到"继续步骤 [1] 退款ORD-1——之前的工具调用已获批准并执行完毕"（实际从未批准、从未执行）。用户取消的任务阴魂不散、新问题被旧任务劫持。修复方向：取消/失败终态时清理会话 scratchpad 中本 run 的恢复快照；或恢复入口校验快照 goal 与本轮输入一致。 —— 已修复（6041aab）

2. **收尾窗口被取消会把已交付的 completed run 二次改写为 cancelled**【实测】。客户端收到 `run.completed` 帧后，`_finalize_success` 仍在进行记忆抽取/缓存写入（`runner.py:651-663`）；此时 `request_cancel` 的 `task.cancel()` 命中收尾 await，`_execute` 的 `except asyncio.CancelledError`（`runner.py:568-572`）无条件调 `_fail_run(cancelled=True)`，而 `_fail_run`（`:577-595`）不检查 run 是否已终态。实测：run 从 completed+完整回答 变为 cancelled、`output="(run cancelled)"`、error 置位，并向订阅者**在 completed 帧之后补推 `run.cancelled` 帧**；会话历史仍是完整回答——终态契约（stage→update_run→flush 一次性落库）被破坏，审计/历史/前端三处状态互相矛盾。修复：`_fail_run` 对 `finished_at` 非空（已终态）的 run 不再改写。 —— 已修复（263b363）

3. **顺序工具路径审批门失效：`zip(strict=True)` 把 ApprovalRequired 吞成 ValueError，run 直接 failed**【实测】。`loops.py:224-238` 顺序路径遇审批抛出后 `results.append(exc); break`，`results` 短于 `calls`；`:240` 的 `zip(calls, results, strict=True)` 先于 `:260-261` 的 `raise approval` 触发 `ValueError: zip() argument 2 is shorter than argument 1`，被 runner 按普通异常收成 failed。实测：`parallel_tool_calls=False` 的一批「process_refund + get_order」调用，run 以 failed 收场、**永远不进入人工审批**（危险工具未执行，但审批流程坏死）。触发条件是 AgentSpec/agents.yaml 配 `parallel_tool_calls: false`（注意 `config.agent.parallel_tool_calls` 本身是从未接线的死配置，见低-13）。修复：顺序路径对齐并行语义（收集 exc 后统一处理），或 zip 前截断。 —— 已修复（ddbf0c4）

4. **`POST /api/v1/evals/run` 默认配置必 500（回归）**【实测】。`routers.py:501` `resolve_asset((state.settings.examples_dir or "datasets") / f"{body.dataset}.json")`——`examples_dir` 默认 None 时 `"datasets" / str` 对字符串做除法抛 TypeError → 500 internal_error。75bba97（外审②"资产随包分发"）把原 `Path(...)` 包裹弄丢引入；tests 夹具全部显式传 `examples_dir=Path(...)`（test_api.py:32、test_evals_adapter.py:91），默认分支零覆盖。实测四种请求（含合法 `smoke`）全部 500；控制台评测页与任何未设 `MYAGENT_EXAMPLES_DIR` 的部署都无法发起评测，README「评测…报告持久化+控制台可视化」在默认部署不成立。修复：恢复 `Path(...)` 包裹。 —— 已修复（12f13a5）

5. **chat 端点对非法 agent 名：新会话 500、已有会话 SSE 流挂 10 分钟**【实测】。agent 合法性只在 `runner.create_session`/`build_loop` 里校验（`runner.py:292`、`spec.py:201`），chat 路由不预检（`routers.py:149-171`）。实测：① 无 session_id → 500 internal_error（用户输入错误落成内部错误，违反自家 4xx 信封语义）；② 有 session_id → 200 开流后**无任何事件、无 run 记录**（`start_run` 在后台任务里抛 KeyError，仅 asyncio "Task exception was never retrieved" 留痕），客户端一直收 keepalive 到 600s 空闲超时。修复：路由入口 `agents.get(agent)` 预检并返回 422。 —— 已修复（c98090b）

## 🟡 中

6. **同会话并发 run 的审批恢复：真实工具结果被 sanitize 丢弃，模型被告知"调用未完成"**【实测+读码】。停车 run 与另一 run 并发后批准恢复，pending 的真实 tool 结果被追加在会话历史**尾部**（`runner.py:795-802`），与它的请求消息不相邻；`sanitize_for_provider`（`base.py:259-268`）只认紧邻配对——非紧邻结果按"孤儿"**整条丢弃**（`:264`），并在请求旁合成 `"(tool result unavailable: the run was interrupted…)"` 假结果。实测恢复后模型收到的序列：`assistant(tool_calls) → tool(假结果) → user(另一问题) → assistant(另一回答)`，真实退款结果消失。真实模型大概率按工具规则"修正重试"再次发起同一危险调用（双重退款）。修复：resume 时把 pending 结果插到其请求紧邻位置；或 sanitize 按 tool_call_id 全历史匹配。 —— 已修复（1adb757）

7. **输出护栏晚于流式输出——第一批中-13 的核心指控仍未修复**【实测】。命中 block 规则的回答先经 `message.delta` 实时推送（`loops.py:175-176`）、`message.completed` 携带完整原文（`loops.py:354-364`），`check_output` 在收尾才跑且只改写 `run.output`（`runner.py:615-623`）。脚本实测：触发词、手机号、口令全部实时到达客户端并**原样落 run_events**（`GET /runs/{id}/events` 重放与控制台历史可见明文；4c478ef 只对 TOOL_CALL 事件脱敏，`repository.py:174`）。03c8dda 只修了 `check_output` 内部"截断/脱敏短路 block 规则"的问题，todo.md 中-13 的标题指控（被拦截内容客户端已收完）原样成立。修复方向：delta 通道接入流式过滤/缓冲，或如实收窄文档声明"流式内容不可拦回"。 —— 已修复（c0daab5）

8. **应答缓存回放"动作型"回答，副作用陈述失真**【实测】。缓存对所有成功回答落条目（`runner.py:655-663`），命中跳过全部工具执行。实测：同一 subject 新会话重复发送"创建工单"请求，第二次 `cache.hit(exact)` 直接返回首次的"工单 T2000 已创建"——实际第二次**未创建任何工单**。客服/办公等含写操作的场景里，缓存命中=对用户的失实陈述（usage 全 0 掩盖了这一点）。修复：发生过工具调用的 run 不落应答缓存，或由工具标记 no_replay。 —— 已修复（0e9c58c）

9. **失败的审批请求也落一条 outcome=ok 的审批审计**【实测】。审批审计在调用 `decide_approval` **之前**落库且 outcome 按请求参数写 `"ok"`（`routers.py:304-316`）。实测：stale `tool_call_id` 的 approve → 409 conflict，但审计表已留下一条 `(ok, approve, process_refund)`；随后真正批准又落一条——同一 run 出现两次"成功批准"。修复：审计移到原子认领成功后，outcome 按实际结果。 —— 已修复（27d8cfc）

10. **会话写路径未全部纳入 `_session_locks`，并发时仍可整表重写**【读码】。`_persist_session` 有锁（`runner.py:387-415`），但 `start_run` 的追加写（`:354-355`）与 `rename_session`/`archive_session` 的全量写（`:301-315`）都直接 `save_session` 无锁；后两者持有的是**调用时读出的陈旧全量消息**，与并发 run 交错时触发 `repository.save_session` 前缀不符 → 全表 delete+重写（`repository.py:136-138`），可能把停车 run 刚持久化的协议消息（assistant(tool_calls)/tool 结果）从库里抹掉，直到该 run 收尾合并才恢复——审批恢复/事件重放在窗口期读到残缺协议。修复：所有 `save_session` 调用统一走每会话锁，rename/archive 只更新元数据列。 —— 已修复（9f2f24c）

11. **沙箱监狱 tmpfs 无容量上限，沙箱可耗尽宿主内存**【读码】。`sandbox.py:192-198` 三个 tmpfs 挂载（根、/tmp、/dev/shm）均未设 `size=`（默认物理内存一半）。RLIMIT_AS 只约束子进程**地址空间**，tmpfs 页计入 shmem/页缓存；RLIMIT_FSIZE 只限单文件 50MB——沙箱代码可写任意多个 50MB 文件把宿主内存/磁盘耗尽，四重命名空间与 rlimits 都拦不住。修复：`mount -t tmpfs -o size=…`。 —— 已修复（1166347）

12. **http_request 全量读响应体入内存后才截断**【读码】。`builtin.py:270-273`：`response.text` 无大小上限地读完整个 body，`truncate_text(…, max_chars)` 在其后——模型诱导访问大文件（合法公网 URL）即服务端 OOM 面；每跳还各建一个新 client（`:246`），重定向链放大。修复：流式读取 + 字节上限（Content-Length 预检 + 读侧截断）。 —— 已修复（3055c15）

## 🟢 低

13. **死配置/死权限残留，第一批「死代码与死配置清点」条目未清完**【读码】。grep 证实零消费方：`observability.traces_enabled`（config.py:292）、`audit.log_prompts`（:282）；`context.summary_trigger_ratio` 存进 ContextBuilder 后 `build()` 从未读取（context_engineering.py:125,131——压缩实际只由 keep_last/预算驱动，配置项名不副实）；`agent.parallel_tool_calls`（config.py:187）从未被循环读取（loops.py:224 只读 spec 同名属性）。`permissions.py` 中 `feedback:write`、`trace:read`、`session:own`、`agent:read` 仍定义后无任何 `require` 检查点。todo.md「死代码与死配置清点」条目已勾选完成。 —— 已修复（8275459）

14. **`prompts/agents.yaml` 头注仍写"缓存按文件 mtime 失效"**【实测】。文件第 2 行 vs 实现 spec.py:123-139（blake2b 内容指纹）。第二轮低-32⑪ 声称已随文档提交更正，实际未改——"修复无效"清单 +1。 —— 已修复（1a88ffc）

15. **离线 Plan-and-Execute 场景不可用：examples/data_analysis.py 输出"专家结果为空，无法汇总，请换个问法或转人工"**【实测】。隔离环境离线运行：DemoLLM 对 plan_execute 步骤消息只回显占位（计划步骤标题全是"…"），步骤内零工具调用（无 SQL、无 Python），`_synthesize` 报专家结果为空。README「五个开箱即用的场景…离线可跑」与 AGENTS「零配置…完整走通全链路」对 data_analysis 不成立（其余四例可跑）。 —— 已修复（ba8f365）

16. **默认角色无法使用只读 SQL 工具，data_analysis 只对 admin 真实可用**【实测+读码】。`sql.py:137` 声明 `permissions=("sql:readonly",)`，而内置 editor/viewer 角色均不含该权限（permissions.py:20-53）。实测 editor 经 API 直调 sql_query → `tool_permission_denied`；黑盒下 data_analyst 的 plan_execute 全程不碰 SQL（演示模型行为）掩盖了这一点。真实模型下 editor 发起的数据分析 run 的 SQL 腿必 403。 —— 已修复（fad5c1c）

17. **`clean_workspace` 零调用方，会话工作区永不清理**【读码】。`sandbox.py:501-510` 定义后全仓无调用（shutdown 也不调）。每会话一个工作区目录 + 上传文件/图表/脚本长期累积，长运行磁盘无界增长。 —— 已修复（f5cc9ed）

18. **cli.py 309 语句 0% 覆盖**【实测】。coverage 报告 `src/myagent/cli.py 309/309 0.0%`——README 三条入门命令（serve/chat/demo）与 eval/eval-compare/audit-purge/kb-reembed/mcp 七个子命令无任何测试。第二轮修过其中三个 bug（audit-purge ">None 天"、mcp probe、子命令组未绑 func），同类回归无网。 —— 已修复（a50b65e）

19. **`_install_demo_models` 的懒创建工厂仍用 `spec.model` 命名**【读码】。`state.py:225` 预填实例如实报 `demo-rules`，但 `:226` 的 `router._factory` 仍 `DemoLLM(model=spec.model)`——当前预填覆盖全部 specs 时工厂不可达；一旦路由表新增 spec（如 refresh-assets 扩展）即复发"离线事件谎报 glm-4-flash"（第二轮中-17 同源，无测试钉住）。 —— 已修复（312917c）

20. **RAG 检索为全库暴力扫描，规模边界未文档化**【读码】。`service.search` 每次查询把 KB 全部 chunk（文本+向量）读进内存做 NumPy 余弦（service.py:286-295），无 ANN、无 top-k 下推、无缓存；SQLite 后端本就无向量索引。README 定位"生产级"但「已知边界」一节未提该规模上限（千块级 KB 每查询全量载入）。 —— 已修复（391489a）

21. **run 归属校验 fail-open 模式**【读码】。`get_run`/`events`/`cancel`/`approval`/`feedback` 五处均为 `if session and not can_access_session(...)`（如 routers.py:250-252）——session 查不到即**跳过属主检查**。当前 DB 后端 `delete_session` 级联删 run 使该窗口不可达（实测 404），但内存版 `SessionStore.delete_session` 只删会话不删 run（runner.py:158-159），任何换用内存存储的部署（CLI/测试/未来嵌入场景）里"删会话后任意登录用户可读他人 run 全文"。修复：改为 `session is None` 即拒绝，或按 run 记录的 subject 校验。 —— 已修复（8de1b0c）

## 修复优先级建议（已全部完成）

1. ~~终态不可改写 + 停车取消清理 scratchpad（高-1/2）~~ → 6041aab / 263b363（各自独立成笔并各带"取消后发新消息"/"completed 帧后取消"回归测试）
2. ~~evals 500 回归 + chat 非法 agent 预检（高-4/5）~~ → 12f13a5 / c98090b（默认配置测试与 422 断言均已钉住）
3. ~~审批门 zip 修复 + sanitize 按 id 全历史匹配（高-3/中-6）~~ → ddbf0c4 / 1adb757（"dangerous 调用必须停车"断言已补）
4. ~~输出护栏与流式的次序（中-7）~~ → c0daab5（message.* / run.completed 落库脱敏 + README 流式边界如实声明；todo 第一批中-13 的表述以本条 CHANGELOG 为准）
5. ~~其余中低项~~ → 中-8 0e9c58c、中-9 27d8cfc、中-10 9f2f24c、中-11 1166347、中-12 3055c15、低-13 8275459、低-14 1a88ffc、低-15 ba8f365、低-16 fad5c1c、低-17 f5cc9ed、低-18 a50b65e、低-19 312917c、低-20 391489a、低-21 8de1b0c

## 补遗（2026-11-30 真实 API 回归发现，当日修复）

22. **取消停车 run 后历史留下未闭合的待审批 tool_call，后续 run 的真实模型会把被取消的危险操作重新发起**【实测】。高-1 修复清掉了 scratchpad 恢复快照（真实回归确认生效：新 run 重新走主管决策，`handoffs=[]`），但停车时随会话持久化的 `assistant(tool_calls)` 请求在取消后没有任何结果闭合——后续 run 的模型看到 sanitize 合成的 "(tool result unavailable)" 占位，把被用户取消的退款重新发起并二次停车（实测：supervisor 退款停车→取消→问"259/7 等于几"，真实 GLM 重新发起同参数退款）。deny 路径有闭合消息，cancel 路径没有。修复：`_cancel_parked` 与 deny 同款补 `tool_message("该操作已被用户取消…")`（经每会话锁，失败不影响终态化）。—— 已修复（ff61d8f）
23. **非法评测数据集返回 500 而非 4xx**【实测】。`EvalDataset.load` 的 pydantic ValidationError 未映射——格式错误的评测集请求（真实回归实测）500 internal_error，用户输入错误被当成服务器内部错误。修复：映射为 422 `invalid_input` 信封（含校验明细）。 —— 已修复（3b8249d）

## 全库核对第四轮（2026-11-30，已全部修复）

> 方法：先读文档（README / AGENTS / todo.md / CHANGELOG / pyproject / Makefile / Dockerfile / docker-compose / ci.yml / .env.example / prompts / datasets / examples）→ 实际执行基线 → 5 路独立审查（安全 / 核心运行时 / RAG / server-db-evals / web 前端）逐行读码 + 离线黑盒实测 → 最高危指控由主审亲读复核。复现脚本均在 /tmp 下以 `.venv/bin/python -I` 运行，仓库零改动。
> 标注说明：**【实测】**=亲手执行/复现验证；**【读码】**=逐行读码确认机理；**【亲读复核】**=主审独立读码确认。本节只收缺点，优点与总体判断见评估对话记录。
>
> **基线复核（全部属实）**：`make lint` 全绿；pytest **329 用例全绿**；前端 vitest **43 用例** + eslint + `tsc -b && vite build` 全绿；覆盖率 **88.64%**（文档口径 88.5%，一致）；`make demo`、CLI chat / CLI eval、4/5 个 examples 全新环境离线跑通；git tag v0.1.0 / v0.2.0 与 CHANGELOG 对齐。前三轮 87 项修复经 5 路代理逐项抽查（沙箱逃逸复测失败、审批原子认领、BM25 接线、页码映射、限流 Redis 退避恢复、run 归属 fail-closed、错误信封逐类实测等）确认真实落地、未发现回归。
> 编号说明：本节为**第四轮**独立编号（高 1-4 / 中 5-18 / 低 19-33 / 杂项 34），与前三轮清单无引用关系。

> **修复状态（2026-11-30 深夜，当日全部完成）**：以下全部条目已修复并逐簇提交（同一文件簇的相邻项合并提交，代码+回归测试+CHANGELOG 同笔，共 20 笔）。修复后基线：**361 用例全绿**（329 + 本轮回归 32）、ruff 全绿、前端 vitest **48 用例** + eslint + build 全绿、覆盖率 88.6%→**89.0%**；README/AGENTS 基线数字已同步（低-19）。
>
> **条目 → 修复提交 hash**：高-1→00cd70d；高-2→afeb44e；高-3→7004b02；高-4→3f6943e；中-5/6→f97446e；中-7→d7f661d；中-8→c9ed52e；中-9→05f0478；中-10/低-28→4201f87；中-11/中-12/低-22→c1a4334；中-13/中-14/中-15/中-16→69c0bb2；中-17→8a99c2b；中-18→7563125；低-20→beb02b2；低-21→efbd0bc；低-23/低-25/低-27→f4d8ff6；低-24/低-29/低-30/低-31/低-32/低-33→9d4c1eb；杂项-34 后端部分→331ec74；杂项-34 前端部分→5cb755f；低-19（基线数字同步）→2f44c18。
>
> 本节原为独立清单文件，随本节并入移除，全库不再引用；CHANGELOG「2026-11-30 全库核对批次·第四轮」中的「高/中/低-N」编号即本节条目号。
>
> 如实声明两项已知残余（非本次遗漏，正文已注明）：中-13 沙箱是命名空间级隔离，capability 已在用户代码执行前清空但非 hypervisor 级，强对抗多租户仍需容器/gVisor；中-15 工作区配额是执行前的前置检查（fail-closed），单次执行内的写量无内核上界（bind 挂载无总量配额），强对抗场景同样需容器级隔离。

## 🔴 高（安全 / 生产可用性）

1. **SSRF「钉住解析」钉的是第二个未经校验的解析结果——DNS rebinding TOCTOU 窗口重现（第二轮中-8 修复 c682e98 的承诺失效）**【实测+亲读复核】。`tools/builtin.py:247` 先 `check_host`（解析#1，全部地址过 `_is_private`）；`:254-255` 随后**再次** `_resolve`（解析#2）并直接 `pinned_ip = resolved[0]` 钉进 TCP 连接——该地址从未过私网检查。`:250-252` 注释声称「校验过的解析结果直接钉进 connect」与实现不符。实测：patch `getaddrinfo` 令解析#1 返回公网 IP（check_host 通过）、解析#2 返回 `127.0.0.1`（TTL-0 rebinding）→ 本地靶机收到完整 HTTP 请求。本机传输层纵深复检在读 body 前抛 PermissionError——**盲 SSRF 成立**（method/path/headers/body 全由模型控制，可打内网状态变更接口）；注释自认部分平台传输取不到 peer 地址（`:148`），那种环境响应体完整外泄（云元数据凭据）。修复方向：解析一次、校验全部地址、把同一份解析的首个地址钉进 connect（成本极低）。

2. **评测集名路径穿越：持 `eval:run`（默认 editor 即有）可读宿主任意 `.json` 文件并经 422 details 回显内容**【实测】。`server/routers.py:522` 把 `body.dataset`（任意 str，无字符白名单）拼进路径，`utils.py:239-253` `resolve_asset` 对绝对路径直接放行、无 examples_dir 包含性校验。实测：`{"dataset":"../evil"}` 读上级目录、`{"dataset":"/abs/path/evil"}` 读任意绝对路径；文件为顶层非 dict JSON 时 422 的 `details.errors[0].input` 把**整个文件内容**原样回显（实测 `TOPSECRET-VALUE` 从响应体读回）；404/422/200 构成存在性与格式预言机。同根源：`resolve_asset` 全局无 containment 校验（`POST /kb/reembed`、refresh-assets 等同吃该函数）。修复方向：`EvalRunRequest.dataset` 加 `pattern="^[A-Za-z0-9_-]+$"` + `resolve_asset` 强制结果落在资产根内。

3. **supervisor fanout 审批停车后，兄弟子代理成为孤儿任务继续执行——run 终态取消后仍在消耗模型、执行带副作用的工具**【实测】。`core/agents/loops.py:917-919` `_run_fanout` 用 `asyncio.gather`（无 `return_exceptions`）：一个子代理抛 `ApprovalRequired` 时 gather 上抛使 run 停车，但其余子任务不会被取消。实测：停车（随后取消）后兄弟专家的慢工具 +1.35s 执行完成、第二次 LLM 调用同样发生在取消之后；若孤儿也撞审批门，其 `except ApprovalRequired`（`loops.py:899-913`）会再调 `_save_supervisor_state` **覆盖**停车 run 刚写入的恢复快照。影响：用户看到审批卡/取消后后台仍烧钱、写操作照常发生；取消语义失真；恢复续跑被快照覆盖劫持。修复方向：fanout 收集结果而非立即上抛（停车前取消/等待兄弟任务收敛）。

4. **审批批准后恢复的 run 在收尾前失败/被取消时，已执行工具的结果不落会话——历史留下悬空请求，后续 run 的模型会重新发起已执行的危险操作**【实测】。approve 路径 `core/runtime/runner.py:861-8868` 把真实结果只追加进**内存** `state.messages`；持久化仅发生在恢复 run 再次停车（`:932`）或成功收尾（`:988`）——失败（`_fail_run:617-641`）与取消（`:954-973`）分支都不落会话。实测：停车→approve→退款真实执行→恢复 run 撞预算失败→会话只有 `assistant(tool_calls)` 无结果，下一 run 的模型收到 sanitize 合成的 "(tool result unavailable)" 占位（补遗-22 曾用真实 GLM 实证该机理导致**二次退款**）。deny 闭合消息同病（`:885-899`）。修复方向：`decide_approval` 执行完 pending 后立即 `_persist_session`。

## 🟡 中

5. **`_persist_session` 对 scratchpad 整字典替换——同会话并发 run 收尾抹掉停车 run 的恢复快照，审批恢复退化为整体重跑**【实测】（中高）。`runner.py:452` 消息按 id 合并，scratchpad 却用本 run 启动时的旧字典整体替换；DB 后端 `get_session` 每次返回全新对象，窗口真实存在。实测：A 停车后并发 B 收尾→快照变 `{}`→批准恢复后 A 重新规划、以新 call id 二次请求同一退款、二次停车（批准即双重退款）。「全库核对二高-5/三高-1」修出的"恢复续跑"语义经并发窗口回归。修复方向：scratchpad 与消息一样按键合并。

6. **`_execute_resumed` 二次停车窗口没有取消兜底——一次取消即把 run 永久楔死在 running**【实测】。首轮停车的 persist/emit 窗口有专门 `except asyncio.CancelledError` 兜底（`runner.py:544-569`），恢复路径同段（`:927-953`）没有；`decide_approval` 认领时已置 running 并清 pending_call。实测：取消命中 `_persist_session` 窗口后 run 永久 running、`request_cancel` 返回 False——并发 slot 泄漏，3 次后会话永久 429。与第二轮高-3 同族。

7. **fanout 停车快照 `reports=[]` 硬编码——丢弃前几轮已完成的专家报告与 handoff 记录**【实测】。`loops.py:899-912` 停车分支传空表（对照顺序路径 `:759` 传累积值）。实测：第 1 轮顺序 handoff 完成的 kb_qa 报告在恢复后的整合 prompt 中缺失，整合在缺关键输入下作答；handoffs 记录同样丢失。

8. **事件环形缓冲（keep=1000）在首次持久化之前即截断——早期事件永久丢失，任何存储里都没有**【实测】（中低）。`core/events.py:102-103` 超限从前端删除；runner 只在停车/终态首次 `update_run` 时才 `run.events = list(emitter.events)`。实测：1200 字符流式回答（chunk_size=1）+ 第二步 → 共 1205 事件只落 seq 206-1205，`agent.started`/`step.started` 等前 205 条在 DB 中不存在。影响：`after_seq` 重放有永久缺口（SSE 断线续播失真）、评测 tool 计数与 OTel span 漏统计。README 第一轮审计「keep=1000 实测丢失」的修复只把截断点后移，未根治「截断先于持久化」。

9. **`approval.required` 事件持久化/重放不脱敏——凭证明文落 run_events**【实测】。`db/repository.py:174-193` 脱敏白名单无 approval.required（tool.call 同 payload 是 `"Authorization": "***"`）。实测：带 `Bearer sk-live-secret` 参数的危险工具停车后，经 `GET /runs/{id}/events` 回放凭证明文可见，随 event_retention_days 落库+进备份。与 `repository.py:172-173` 注释自述契约「run_events 不带明文凭证」（第二轮低-19 修复承诺）直接矛盾。修复方向：纳入 `redact_mapping` 分支。

10. **非法 JSON 评测集 → 500 internal_error（3b8249d 修复不完整）**【实测】。`evals/dataset.py:43` 的 `JSONDecodeError` 未被 `routers.py:529-537` 捕获（只接 ValidationError）；CLI eval 同样裸 traceback。「补遗-23」只堵了"schema 非法"半边，"文件存在但不是 JSON"仍 500。

11. **分句正则在 ASCII 句点内切割，块文本被系统性改写——点式标识符检索失效**【实测】。`rag/chunking.py:15` lookbehind 含 `.`，`192.168.1.1` 存为 `"192.\n168.\n1.\n1"`、`2024.01.02` 同碎。影响：存储的 chunk.text 与原文不一致，嵌入/BM25/引用展示三处退化；retriever 自己声明的 BM25 价值场景（订单号/型号/错误码精确匹配）对点式标识符失效。

12. **BM25Index 无并发防护——检索与构建/增量并发时 df 双计或 RuntimeError 500**【实测】。`retriever.py:112` 迭代 vs `:80-90` `add()` 变异无锁；构建入口 `service.py:59-71` 无 per-KB 互斥。实测：并发首建 df 双计（IDF 系统性低估）、2 搜索线程+1 构建线程复现 `dictionary changed size during iteration`。高-8 接线修复的伴生竞态。

13. **沙箱内可自挂无配额 tmpfs，绕过第三轮中-11 的内存配额修复**【实测】。`sandbox.py:192-202` 只给 bootstrap 自己的挂载配了 `size=`；沙箱进程在 userns 内保留 CAP_SYS_ADMIN，tmpfs 属 FS_USERNS_MOUNT。实测：`mount -t tmpfs none /mnt2`（rc=0）后连续写 200MB 无 ENOSPC（默认 size=物理内存一半）→ 敌意代码可耗尽宿主内存。

14. **只读 SQL 超时不取消查询：daemon 线程+连接泄漏、CPU 无界**【实测】。`tools/sql.py:108-112` 超时直接抛 TimeoutError，无 `conn.interrupt()`，worker 带连接继续跑完查询；外层 `asyncio.timeout` 取消 to_thread 也不停线程。实测：递归 CTE 2s 超时后线程 +1、3 秒后仍在跑。另单行巨型值（`randomblob`/`group_concat`）不受 fetchmany 约束。反复慢查询 = 常驻线程累积 DoS。

15. **会话工作区磁盘无总量配额，且修复注释声称失实**【实测】。`sandbox.py:381` 注释称工作区"受 RLIMIT_FSIZE 约束"——RLIMIT_FSIZE 是**单文件**上限；`mount --bind "@WORKSPACE@"`（`:217`）rw 无配额。实测：60MB 轻松写入宿主盘；90s 墙钟内可写数十 GB。`clean_workspace` 只按会话数不按体量。

16. **`run_python` 每次执行泄漏一个文件描述符——慢性 EMFILE DoS**【实测】。`sandbox.py:379` `tempfile.mkstemp(...)[1]` 只取路径、fd 丢弃未关。实测：4 次执行 `/proc/self/fd` 16→20。默认 ulimit 1024，约千次 `python_execute` 后主进程 EMFILE，整个服务不可用需重启。

17. **控制台审批卡生命周期断裂：待审批 run 一旦切会话/刷新页面就永远无法在 UI 批准；「断开」后旧流闭包还会把失效审批卡复活**【读码+离线 E2E】。审批状态唯一来源是 SSE `approval.required`（`ChatView.tsx:182-194`），`openSession` abort 旧流并 `setApproval(null)`，从不从 `run.pending_call` 恢复（服务端已暴露该字段，前端零消费）；「运行」页对 waiting_approval 只有取消没有批准。旧流"断开"按钮只清 UI 态不清闭包，后续事件经 `if (pending) setApproval(pending)` 守卫把已失效卡片重新挂出。影响：3 个孤儿审批 run 即锁死整个会话（waiting_approval 计入并发上限），新消息 429 而 UI 无处理入口；复活卡点批准必吃 409。

18. **`examples/data_analysis.py` 缺 `await startup(state)`——全新环境必崩 `no such table: sessions`**【实测】。其余 4 个示例均调用 startup（supervisor.py:29 等），唯独 data_analysis.py 只 `build_state` 即用。README「五个开箱即用的场景（examples/，离线可跑）」在 fresh clone 上对 data_analysis 不成立（仓库根能跑只是因为已有 data/myagent.db）；第三轮低-15 的修复（ba8f365）只修了演示模型行为，未补 schema 初始化。

## 🟢 低

19. **README/AGENTS.md 测试数 327 与实际 329 漂移**【实测】。collect-only 计 329；todo.md 已写 329，README:118 与 AGENTS.md 停在 327——根因：第三轮完成时基线 327，补遗两项修复各带回归测试（+2）后未回同步。
20. **CI web 作业只跑 `npm run build`，不跑 vitest 与 eslint**【读码 ci.yml】。前端 43 用例与 eslint 只在本地/手动生效，CI 对前端逻辑回归（历史上曾有的"数据集名当 ID"类 bug 正是 tsc 抓不住的）无保障。
21. **评测集 `refund-needs-approval` 用例对「必须停车审批」零断言**【读码】。`datasets/customer_service.json` 该用例仅 `expected_tools=[get_order]`（notes 里说了审批要求但不检查）；审批门完全失效（如第三轮高-3 那类回归）时 get_order 照常执行、用例照样通过。
22. **增量 BM25 维护在事件循环上跑 jieba 分词**【读码】。`rag/service.py:100-104` `index.add` 未包 `_to_thread`（对照构建路径 `:65-69` 已离载），违反 AGENTS「CPU 密集走 run_sync」约定；同时该循环线程与 worker 线程检索并发正是缺陷 12 的 RuntimeError 窗口。
23. **损坏 DOCX 上传 → 裸 `PackageNotFoundError` → 500**【实测】。`rag/parsers.py:157` 无 try/except（对照 PDF 路径 `:104-107` 有包裹）；用户输入错误落 5xx，与第三轮高-5 的修复口径不一致。
24. **README「更大规模接 Qdrant 后端」与实现不符——Qdrant 后端仍是进程内暴力扫描**【读码】。`rag/service.py:286-288` 对任意后端都 `store.all_chunks`；`qdrant_store.py:187-212` 全量翻页拉取向量，无服务端检索。「已知边界」对 Qdrant 用户的规模声明误导（远程模式每查询全量传输，成本更高）。
25. **Qdrant `recreate_collection_for_dim` 在事件循环上同步执行**【读码】。`service.py:369` 未 `_to_thread`，远程模式是阻塞 HTTP（timeout=10s）——重嵌入期间阻塞整个事件循环。
26. **`_ctc_decode` 无字典越界防护**【实测：当前权重不可达】。`ocr_ppocrv6.py:313-322` `table[idx]` 无检查；rec.onnx 与字典不配套时 argmax 越界即裸 IndexError，整个 PDF 入库崩溃。
27. **OCR TOFU 哈希旁车只覆盖下载路径；并发首下载有一致性窗口**【读码+实测目录状态】。本地预置权重（AGENTS「已知坑」描述的主形态）既不校验也永不写 `.sha256`；两进程并发首下载在同一 `.part` 路径交错写（哈希会大声失败，但首份文件可能损坏且首次加载即用）。
28. **数据集用例的 `agent` 字段未校验 → 500**【实测】。`evals/runner.py:39-42` 直传 `create_session` → spec.py KeyError；与第三轮高-5 对 /chat 的同类修复（422 预检）不一致。另 body 级非法 agent 返回 200 空报告（语义含糊）。
29. **tool.call 参数值 / tool.result 输出不做 PII 脱敏**【实测】。`repository.py:176-193` 只对键名脱敏，不对值做 PII 扫描；实测用户消息手机号在 message.completed 已遮蔽、在 tool.call/tool.result 中明文——重放通道 PII 覆盖缺口。
30. **配置 `MYAGENT_RATE_LIMIT__REDIS_URL` 但未装 redis 包：create_app 直接 ImportError 崩溃**【实测】。`server/rate_limit.py:66-70` 裸 import；违反 AGENTS「可选依赖缺失须降级并给可操作报错」约定（运行期不可达反而能优雅退避，安装期却崩）。
31. **fastembed 缓存目录硬编码 CWD 相对 `data/models`，与 `data_dir` 解耦**【读码】。`core/llm/embeddings.py:218`（注释"与运行时数据目录一致"已失实）——迁移 data_dir 的部署把模型缓存在 CWD；容器只读 CWD 时嵌入加载失败 503。
32. **production 校验报错指引了不存在的环境变量**【实测】。`config.py:399` 报错写 "set MYAGENT_SANDBOX_DIR"，实际变量是 `MYAGENT_TOOLS__SANDBOX_DIR`；按提示设置后**仍然拒绝启动**，运维陷入循环。
33. **手动工具直调共享 "default" 沙箱工作区**【读码】。`tools/builtin.py:405` `workspace_for(ctx.session_id or "default")`，`routers.py:370` 直调不传 session_id → 所有经 `POST /tools/{name}/invoke` 的文件读写落在同一目录；viewer 持 `tool:invoke:read` 可读其他用户直调写入的文件（认证内跨用户读写）。

## 杂项（34，均读码确认，随修复顺带处理即可）

- **calculator 幂运算基数上限笔误 `10_6`（=106，应为 `10**6`）**【实测】`tools/builtin.py:77`——`200**3`、`1234**2` 等常规输入全被误拒（"power operation too large"）。
- **production 允许 `auth.enabled=false` 且无告警**——与同函数对 CORS */审计关/限流关的"一律拒绝"严格度不一致；网关配置失误即匿名 editor 裸奔（`config.py:359-360`）。
- **记忆抽取解析器拒绝自己 few-shot 示例教的格式**【实测】`core/memory.py:309-314` 要求首段精确等于 kind，而 `:37-40` 示例行带 `→ ` 前缀——真实小模型照示例输出时静默零抽取、无日志。
- **失败/被取消的 run 不落 usage**【实测】`_fail_run`（`runner.py:617-641`）与恢复路径各失败分支不写 `run.usage`——失败路径成本/Token 漏账，评测成本断言对 failed run 空过。
- **上下文紧急丢弃第一刀切掉滚动摘要消息**（`context_engineering.py:236-242`，与注释不符，仅性能损失）；**无 usage 回报时 `len(content)//3` 对中文低估约 3 倍**（`loops.py:189`，不用现成 estimate_tokens）；**恢复时墙钟 deadline 全额重置**（`runner.py:833`，反复停车-批准可无限延长）。
- **前端**：`api.ts:282-284` lastSeq 在 onEvent 之前推进（投递失败的事件续播时被跳过）；`App.tsx:102-105` apiKey 每键击两请求无防抖无取消；`api.ts:173` `health()` 死类型字段；ChatView 会话项 role=button 内嵌真实 button（ARIA nested-interactive）；`.msg` 的 pre-wrap 被 `.markdown-body` 继承（块间多余空行）；一批 fire-and-forget 异步处理器无 catch（`ChatView.tsx:97,278,283`、`RunsView.tsx:36-45`）——decide 定时器回调抛错时审批卡永挂且不刷新。
- **server/db**：metrics 关闭时 /metrics 的 404 信封缺 `details/retryable` 两键（默认配置不可达）；`routers.py:77` `MemorySaveRequest` 死模型；`KBSearch.top_k` 无下界校验（负数"倒切"返回）。
- **RAG 死代码**：`store.py:241-249` `cosine_matrix` 全仓零调用；`ocr_ppocrv6.py:423-427` `ocr_pdf` 包装零调用；`parsers.py:60` `parse_bytes` 非 pdf/docx 分支丢弃 `ocr` 参数。
- **CSP/纵深**：CSP 缺 `form-action`（default-src 不兜底 form 提交）；markdown.ts 不清洗 `style` 属性（CSS 图片外连）——当前被 FastAPI 响应头的 `img-src 'self'` 拦住，但 vite dev/静态托管 dist/反代直挂路径页面无任何 CSP（index.html 无 meta），纵深从双层降为单层且依赖部署方式。
- **前端主题回归**：App.tsx:90-94 首帧 effect 无条件写 localStorage，把"跟随系统偏好"固化成显式选择——f4b808d（FOUC 修复）引入，此后用户改 OS 偏好控制台不再跟随。
- **run.failed 对话页零呈现**：ChatView onEvent 无 run.failed/run.cancelled 分支——run 失败时聊天页静默无回答、无错误条，要去「运行」页才见失败。
- **EvalsView localStorage 报告无形状校验**：损坏/旧版数据直接 TypeError → ErrorBoundary，且"重试"后再崩，只能手动清存储（`EvalsView.tsx:17-24,214,220`）。

## 修复优先级建议（已全部完成）

1. 高-1（SSRF 解析复用同一份校验结果，一行级修复）+ 高-2（dataset 白名单 + resolve_asset containment）
2. 高-3/4（fanout 收敛后再停车；decide_approval 执行完 pending 立即持久化）+ 中-5/6（scratchpad 按键合并；恢复停车段补取消兜底）——同属"审批/恢复语义"簇，建议一批修
3. 中-9（approval.required 脱敏，一行级）+ 中-10/低-28（评测输入校验收口）
4. 中-13/15/16（沙箱资源配额与 fd 泄漏：pivot_root 后 drop capabilities；mkstemp 关 fd）+ 中-14（SQL conn.interrupt）
5. 中-11/12/低-22（BM25 锁 + 离载 + 分句正则修 `.` 切割）一批
6. 中-17/低-杂项前端簇（审批卡从 run.pending_call 恢复；run.failed 呈现；错误处理）一批
7. 中-18 + 低-19/20（文档与 CI 对齐：data_analysis 补 startup；README/AGENTS 基线数同步；CI web 作业补 test/lint）
8. 其余低项与杂项

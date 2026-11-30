# myagent 待办清单

> 更新日期：2026-11-30。已完成的核心能力见 README「功能地图」，本文件只记录待办与已知边界。
> 优先级：P1 = 影响生产可用性，P2 = 明显提升质量/体验，P3 = 锦上添花。
> 2026-11-29 全库代码审计补充：新增条目标**（审计）**，证据为 文件:行/符号；标【实测】=已复现验证，【读码】=静态阅读确认。
> 2026-11-30：独立文件 list.md（全库核对缺点清单，070a76d–1c568a9）并入本文件末尾「全库核对」节——全部 32 项已修复，每条附修复 hash；CHANGELOG 中的 "list.md 高/中/低-N" 编号引用即该节条目号。
> 2026-11-30（晚）：第二轮全库核对发现 32 项新缺陷（含 3 项"上轮修复未生效"），当日全部修复——见重新建立的独立文件 list.md（编号引用以该文件为准，与本节第一批编号无关）。

## 已完成概览

- LLM 层：OpenAI 兼容流式 Provider、重试/熔断/降级链、模型路由、Embedding（fastembed 本地 BGE / openai 可切换，hash 方案已移除）
- Agent 内核：ReAct / Plan-and-Execute / Supervisor(Handoff) 三种循环，Runner 支持 SSE 事件流、人工审批暂停恢复、预算硬约束、协作取消
- 工具层：RBAC + 风险分级审批门（含逐工具审批覆盖，办公写操作先确认为真）、SSRF 防护 HTTP（对端 IP 复检）、沙箱内文件工具、四重命名空间 Python 沙箱（网络隔离 + 文件系统监狱 + pidns）、只读 SQL、业务工具、MCP 双向桥（无注解远端工具默认 DANGEROUS）
- RAG：多格式解析（含扫描版 PDF 自动 OCR，权重下载原子落盘 + TOFU 哈希固定）、结构感知分块、混合检索（BM25 真实接线 + 向量 RRF，异维块经词法腿降级）、LLM 重排、引用溯源（含页码）
- 平台：FastAPI（SSE 对话/审批同流，终态事件与状态原子落库）、审批原子认领（并发双审批不再双执行危险工具）、SQLAlchemy 异步仓储（轻量列迁移）、审计脱敏、评测框架、Prometheus 指标、Trace、TS/React 控制台（API key 默认 sessionStorage）、CLI
- 测试：299 离线测试全绿，lint 全绿（覆盖率门槛 78；本机 86.4%）；控制台另有 43 个 vitest 用例 + eslint；2026-11-29 真实 GLM 回归通过（见 P2 评测扩展子项）；2026-11-30 全库核对两批共 64 项缺陷全部修复（第一批见末尾「全库核对」节，第二批见独立文件 list.md，每条附修复 hash）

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

## P2 质量与体验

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
- [ ] Reranker 接入真实 cross-encoder 服务（当前为 LLM 清单式重排；离线无法验证，需 cross-encoder 模型服务）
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
- [x] **（审计）循环层小缺陷**【读码】：memory_block/knowledge_block 裸 except 静默吞异常、无日志无事件（检索故障时"严格引用"代理静默无知识作答）；并行工具调用与危险工具同批时，已执行的 safe 工具结果随 ApprovalRequired 丢弃；ReAct 每步用同一 query 重复召回 memory/knowledge —— 已完成：memory/knowledge 裸 except 加日志；并行批内 safe 结果停车持久化、恢复不丢（40b5f02）；ReAct 召回提升到循环外（每 run 一次而非每步）。更正：原条目引用 e1544b5 为召回提升与日志的修复提交，经核对该提交不含 loops.py，属引用失实——两项实际落地于 f965721（list.md 高-1，另修复步骤提示词 `or "（无）"` 优先级兜底）
- [x] **（审计）发布与包完整性**【读码】：CHANGELOG 落后 8+ 实质提交（Docker/CI/Redis 限流/evals 路由遮蔽 fix/取消竞态 fix/覆盖率口径等）且 [0.1.0] 无对应 git tag；wheel/sdist 只含 src，prompts/agents.yaml 不随包分发（依赖可编辑安装的目录布局）；.env.example 的 EMBEDDINGS__PROVIDER=openai 照抄会绕过离线回退（嵌入发往真实端点）；全仓 httpx 与 httpx2 双 HTTP 客户端并存；进展：CHANGELOG 已补记审计批次（a844426） —— 全部收口（0.2.0 发版）：prompts/datasets 随包分发（外审② 75bba97）、.env.example 改 auto（e1544b5）、httpx 退为传递依赖（外审② ee6a960）、CHANGELOG 结构修正（553ea66）后 [Unreleased] 随发版转为 [0.2.0]、tag 补齐 v0.1.0（cc6aca9，审计前最后提交）与 v0.2.0（本发版提交）；app.py 的 FastAPI version 改为动态读 `myagent.__version__` 消除双处漂移


## 全库核对（2026-11-30，原 list.md 并入，已全部修复）

> 2026-11-30 基于文档 → 代码逐项核对的评估结论（读 README/AGENTS/todo/CHANGELOG → 机械核对全仓约束 → 实际执行测试/覆盖率/打包 → 断网起服务黑盒实测 → 重点指控逐条读码亲验）。
> 标注说明：**【实测】**=亲手执行验证；**【读码】**=亲自读码确认；**【转述】**=深读发现、未逐行复核。
> 优点与总体判断见评估对话记录，本文件只收缺点。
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


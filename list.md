# list.md — 全库核对第二轮（2026-11-30）

> **修复状态（2026-11-30 当日）**：以下全部 32 项已修复并逐项提交（同一文件簇的相邻项合并提交），每条末尾附修复提交 hash。修复后全量测试 **299 用例全绿**（基线 252 + 回归 47）、ruff 全绿、前端 vitest 43 用例 + eslint 全绿。
> 编号引用：CHANGELOG「2026-11-30 第二轮全库核对批次」中的 "list.md 高/中/低-N" 即本文件条目号。
>
> 方法：先读文档（README / AGENTS / todo.md / CHANGELOG）→ 实际执行基线（`make lint` 全绿、pytest **252 用例全绿**、前端 build / vitest **13 用例** / eslint 全绿，与文档基线一致）→ 离线起服务黑盒实测（认证门、错误信封、CSP、审批停车恢复全链路、事件重放契约）→ 分模块逐行核对（5 路独立复审：安全外围 / RAG / core 循环运行时 / db-server-evals-可观测 / web 前端）→ 高危与"修复无效"项由主审逐一复现或读码复核。
> 标注说明：**【实测】**=亲手执行/复现验证；**【读码】**=逐行读码确认（机理确定性成立）；**（代理实测）**=复审代理复现、主审读码复核。
> 优点与总体判断见评估对话记录，本文件只收缺点。
> 编号说明：todo.md 末尾「全库核对」节（2026-11-30 第一轮，32 项）已全部修复并入档；本文件为**第二轮**独立编号，无相互引用关系。CHANGELOG 历史条目中的 "list.md 高/中/低-N" 仍指第一轮条目号。
>
> **上轮修复回退核对总结**：第一轮 32 项修复中绝大多数经实测确认真实落地（详见各条）；以下声称未兑现——低-3（演示模型真名）→ 本轮 17；低-8（SSRF 对端复检）→ 本轮 8；中-14（摘要复用）→ 本轮 15；高-2（沙箱监狱）→ 可逃逸+可写 venv，本轮 1/2；中-18（列迁移）→ SQLite 落地但 PostgreSQL 崩溃，本轮 6；中-19（Qdrant reembed）→ 落地但按库过滤清空他库，本轮 7；中-20（页码透传）→ 落地但页码仍漂移，本轮 13；高-3（审批原子认领）→ 落地但认领后校验失败无回滚，本轮 3；高-9（探针卡死）→ 落地但首包窗口漏网，本轮 4；中-22（principal 保留）→ 正常路径落地、重启路径仍回落 editor，本轮 28。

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

## 修复优先级建议

1. 沙箱：chroot 后 drop capabilities / 改 pivot_root + bind 全部 ro（除工作区）；或如实收窄 README 并要求容器级隔离（条目 1/2）
2. 审批认领改为"校验通过后再认领"或失败回滚；half-open 探针首包段补 `record_aborted`（条目 3/4）
3. plan_execute/supervisor：步骤中间消息落 `state.messages`（恢复语义），deny 补去重守卫（条目 5/9）
4. `_finalize_success` 纳入 try/except 并终态化（条目 10）；列迁移加方言分支（条目 6）；reembed 回填 `all_chunks`（条目 7）
5. 三个"修复无效"重做并补测试：SSRF 对端复检（改用 transport 层 peer 或 local_address）、摘要复用键、demo 模型名（条目 8/15/17）

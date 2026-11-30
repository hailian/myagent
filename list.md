# 全库核对——缺点清单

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

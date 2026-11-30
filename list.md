# list.md — 第四轮全库核对缺点清单（2026-11-30）

> 方法：先读文档（README / AGENTS / todo.md / CHANGELOG / pyproject / Makefile / Dockerfile / docker-compose / ci.yml / .env.example / prompts / datasets / examples）→ 实际执行基线 → 5 路独立审查（安全 / 核心运行时 / RAG / server-db-evals / web 前端）逐行读码 + 离线黑盒实测 → 最高危指控由主审亲读复核。复现脚本均在 /tmp 下以 `.venv/bin/python -I` 运行，仓库零改动。
> 标注说明：**【实测】**=亲手执行/复现验证；**【读码】**=逐行读码确认机理；**【亲读复核】**=主审独立读码确认。本节只收缺点，优点与总体判断见评估对话记录。
>
> **基线复核（全部属实）**：`make lint` 全绿；pytest **329 用例全绿**；前端 vitest **43 用例** + eslint + `tsc -b && vite build` 全绿；覆盖率 **88.64%**（文档口径 88.5%，一致）；`make demo`、CLI chat / CLI eval、4/5 个 examples 全新环境离线跑通；git tag v0.1.0 / v0.2.0 与 CHANGELOG 对齐。前三轮 87 项修复经 5 路代理逐项抽查（沙箱逃逸复测失败、审批原子认领、BM25 接线、页码映射、限流 Redis 退避恢复、run 归属 fail-closed、错误信封逐类实测等）确认真实落地、未发现回归。
> 编号说明：本节为**第四轮**独立编号（高 1-4 / 中 5-18 / 低 19-33 / 杂项 34），与 todo.md 三轮清单无引用关系。

> **修复状态（2026-11-30 深夜，当日全部完成）**：以下全部条目已修复并逐簇提交（同一文件簇的相邻项合并提交，代码+回归测试+CHANGELOG 同笔，共 20 笔）。修复后基线：**361 用例全绿**（329 + 本轮回归 32）、ruff 全绿、前端 vitest **48 用例** + eslint + build 全绿、覆盖率 88.6%→**89.0%**；README/AGENTS 基线数字已同步（低-19）。
>
> **条目 → 修复提交 hash**：高-1→00cd70d；高-2→afeb44e；高-3→7004b02；高-4→3f6943e；中-5/6→f97446e；中-7→d7f661d；中-8→c9ed52e；中-9→05f0478；中-10/低-28→4201f87；中-11/中-12/低-22→c1a4334；中-13/中-14/中-15/中-16→69c0bb2；中-17→8a99c2b；中-18→7563125；低-20→beb02b2；低-21→efbd0bc；低-23/低-25/低-27→f4d8ff6；低-24/低-29/低-30/低-31/低-32/低-33→9d4c1eb；杂项-34 后端部分→331ec74；杂项-34 前端部分→5cb755f；低-19（基线数字同步）→本 docs 提交。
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

## 修复优先级建议

1. 高-1（SSRF 解析复用同一份校验结果，一行级修复）+ 高-2（dataset 白名单 + resolve_asset containment）
2. 高-3/4（fanout 收敛后再停车；decide_approval 执行完 pending 立即持久化）+ 中-5/6（scratchpad 按键合并；恢复停车段补取消兜底）——同属"审批/恢复语义"簇，建议一批修
3. 中-9（approval.required 脱敏，一行级）+ 中-10/低-28（评测输入校验收口）
4. 中-13/15/16（沙箱资源配额与 fd 泄漏：pivot_root 后 drop capabilities；mkstemp 关 fd）+ 中-14（SQL conn.interrupt）
5. 中-11/12/低-22（BM25 锁 + 离载 + 分句正则修 `.` 切割）一批
6. 中-17/低-杂项前端簇（审批卡从 run.pending_call 恢复；run.failed 呈现；错误处理）一批
7. 中-18 + 低-19/20（文档与 CI 对齐：data_analysis 补 startup；README/AGENTS 基线数同步；CI web 作业补 test/lint）
8. 其余低项与杂项

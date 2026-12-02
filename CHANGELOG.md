# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式；条目中的 hash 对应 git 提交。
同一类型内的多个批次按时间正序排列，批次用四级子标题标注。

## [Unreleased]

### Fixed

#### 2026-12-02 全库核对第七轮（对应 list.md「第七轮」，条目编号即其 高/中/低-N）

- **中-1 `start_run` 准备段异常让 `/chat` 静默挂到 600s 并留孤儿会话/孤儿 run**【真实 uvicorn】：第五/六轮的预检只堵住了两类配置错误，`create_run`/`save_session` 等存储错误仍在端点的后台任务里死亡且无人取回——实测 200 text/event-stream、4s 内 0 帧、`GET /runs` 为空、`create_session` 已先期落库留下空会话；run 行已落库而用户消息写失败时更会留下永久 running 的孤儿 run 占并发槽。修复：`AgentRunner.start_run` 拆为 `prepare_run`（校验 → 建循环 → 落 run 行与用户消息 → 挂事件扇出，异常同步抛给调用方）+ `launch`（启动后台任务），`start_run` 本身契约不变（CLI / 评测的 `wait=True` 路径不受影响）；`/chat` 开流前 `await prepare_run`，失败即回普通 HTTP 错误（ValueError→422、KeyError→404、其余走全局 500 处理器留栈），未落 run 行的回滚本请求新建的会话；`save_session` 失败时先按终态契约把 run 收口为 failed（带可重放 `run.failed` 事件）再抛——收口放在会话锁之外（`_fail_run` 的快照清理要拿同一把非重入锁，锁内调用即死锁，回归测试抓出）。后台任务改在开流前启动：响应尚未开始客户端就断开时 run 照常执行并持久化，订阅已建立不丢帧；`_background_tasks` 强引用集合随旧写法一并删除（`test_round2_server.py` 的强引用测试随契约迁移为观察 `Runner._tasks`）。回归 4 条（真实 uvicorn；旧码上全部失败，日志里正是 "Task exception was never retrieved"）。
- **中-2 应答缓存键不含会话/历史：依赖上下文的追问在全新会话被原样回放旧答案**【实测】：`_exact_key` 只有 subject + agent + 规范化文本——同用户在会话 1 里「退货要多久」→「那换货呢」得到上下文相关回答后，在**全新会话**首条直接发「那换货呢」→ `cache.hit`、旧回答原样回放并写入新会话历史、LLM 新增调用 0 次；「继续 / 详细说说 / 是的，确认」类追问全部命中（同用户在别的会话里对别的话题说过同一句话即可），缓存默认开启。修复：key 加入会话历史指纹 `conversation_context_key(messages)`（当前用户消息之前的全部消息，只取角色/正文/tool_call id 不取 metadata，正文不截断；空历史为固定键 `-`），语义层同样按该指纹隔离（不同对话前缀下文本相近也不得互相回放）；runner 在查缓存前由 `state.messages[:-1]` 计算并随 `cache.put` 写回条目 metadata。无历史的相同首条消息仍互相命中（缓存加速面不丢），既有不传 `context` 的调用等价于首条语义；旧键随算法变更自然失效（内存态重建、Redis 按 TTL 老化）。回归 4 条（旧码上 2 条行为失败——全新会话追问 `cache_hit: True`；1 条等价守卫；1 条新 API）。
- **中-3 `/kb/ingest/file` 先把整个上传读进内存再比较 20MB 上限**【真实服务进程】：`data = await file.read()` 在 `len(data) > 20_000_000` 之前，服务端无请求体上限——审计以 256KB 分块流式上传 120MB：返回 413，但服务进程 VmHWM 105MB → 228MB（+123MB），拒绝发生在物化之后，持 kb:write 的请求体多大内存就涨多大。修复：`_read_upload_bounded` 先按 Starlette 在 multipart 解析阶段已知的 `UploadFile.size` 拒绝（零读取），再按 `limit + 1` 有界读取兜底（size 缺失/不符时最多也只物化上限 + 1 字节）；上限提为常量 `MAX_UPLOAD_BYTES`。审计原始脚本复跑：120MB → 413，VmHWM 104 → 108MB（+3MB）。回归 2 条（真实 uvicorn 那条在旧码上 `read(-1)` 全量物化而失败）。
- **中-5 supervisor 路径停车后被取消：闭合消息在父会话里是孤儿，模型下一轮看不到"已取消"**【实测】（第三轮补遗-22 的修复对该路径无效）：`_cancel_parked` 把闭合 `tool` 消息追加到父会话，但顺序转交/fan-out 的子代理协议消息只活在 `sub_state.messages`，父会话里从没有对应的 `assistant(tool_calls)` 请求——实测停车→取消后父会话为 `[user, tool(process_refund)]`，下一轮经 `sanitize_for_provider` 孤儿被整条丢弃，模型看到「退款请求 → 新问题」，"该操作已被用户取消"对模型不可见（补遗-22 用真实模型实证过的"被取消的危险操作被重新发起"在该路径原样成立）。修复：`AgentRunner._closure_message(pending, history)` 先按 `tool_call_id` 在会话历史里找请求——找得到（ReAct / plan_execute：协议消息镜像进父会话）仍补 tool 结果配对（补遗-22 不回退）；找不到改写 USER 位的平台记录（`[平台记录] 子代理发起的工具调用 X(脱敏参数) 该操作已被用户取消…`，参数经 `redact_mapping` 按审计口径脱敏，`metadata.kind=cancel_note`），经 sanitize 后仍对模型可见。控制台 `ChatView` 把 `kind=cancel_note` 的消息按失败态工具卡片渲染，不冒充用户气泡。回归：后端 2 条（旧码上父会话确有孤儿 tool 消息）+ vitest 1 条（旧码上按用户气泡渲染而失败）。
- **中-7 取消 run（或工具超时）不终止在途沙箱：模型代码继续跑到自然结束、照常写工作区**【实测】：`asyncio.timeout` / `task.cancel()` 只取消 `await to_thread(...)`，线程与子进程不受影响；`run_python` 的等待循环只看溢出与墙钟（`time.sleep(0.05)` 轮询），没有取消钩子——实测取消 0.5s 后 run 状态即 `cancelled`，但心跳文件 3s 后仍在推进，12 秒循环跑完并写出 `finished` 标记（上限 `python_timeout + 5`，期间占 CPU/内存与一个线程池槽位）。修复：`FunctionTool.execute` 为每次同步调用发布 `threading.Event` 取消信号（contextvar `_CANCEL_EVENT` 随 `to_thread` 复制的上下文带进工作线程，`current_cancel_event()` 可读），await 被取消时置位再重抛；`run_python(cancel_event=)` 的等待循环改用 `Event.wait(0.05)`——取消/溢出置位即刻醒来，取消即 `_kill_tree` 并返回 `cancelled=True`（stderr 标注 `execution cancelled`，工具 metadata 带 `cancelled`）。任何同步工具都可按同款方式接入协作式取消。回归 3 条：信号到达工作线程、`run_python` 直调杀进程、真实 run 取消后心跳停止且无 `finished`（旧码上心跳 6→10 仍在推进）。
- **中-6 `python_execute` 在默认线程池里同步轮询等待：并发沙箱饿死全部同步工具**【实测】：`run_python` 的等待循环（`time.sleep(0.05)` 轮询）跑在调用线程，而 `FunctionTool.execute` 用 asyncio 默认线程池 `min(32, cpu+4)`——4 核机器 8 个会话各跑一个 6 秒沙箱时，`calculator("1+1")` 延迟 1.2ms → 4.2s，2 vCPU 容器只有 6 个线程，`calculator`/业务工具/嵌入/向量库/记忆的全部 `to_thread` 一起排队。修复：`FunctionTool` / `@tool` 新增 `executor=`，`python_execute` 绑定模块级惰性专用线程池 `_SandboxExecutor`（首次提交时创建，`MYAGENT_TOOLS__SANDBOX_MAX_WORKERS` 设定大小，None = `max(2, min(8, cpu×2))`，`build_tool_registry` 组装期经 `configure_sandbox_executor` 给定——首版把配置放在工具函数里刷新，而池在 `submit` 时（函数执行之前）就已创建，拿到的是陈旧值，回归测试抓出后改为组装期配置），池大小即并发沙箱上限、超出的在池内排队；`run_in_executor` 不复制上下文，显式用 `contextvars.copy_context().run` 包裹，中-7 的取消信号才进得了线程。等待循环同时改用 `overflow.wait(0.05)`，输出溢出即刻醒来。回归 3 条：默认池打满时 calculator 仍毫秒级（沙箱等放行文件才退出，旧码上 calculator 阻塞到 8s 超时——初版用 1.5s 沙箱在旧码上也通过，是空转测试，已改为确定性写法）、池大小随配置且并发峰值受限、专用执行器路径保留取消信号。
- **中-8 全新 clone 跑 `docker compose up` 必失败：`./data` 被 Docker 以 root 创建，`app` 用户不可写**【真实镜像黑盒】：`docker-compose.yml:29` 短语法 bind 挂载 `./data:/app/data`，宿主目录缺失时由 Docker 以 `0:0 755` 创建，镜像内 `chown`（Dockerfile:30）只覆盖镜像层；`data/` 在 .gitignore 里，fresh clone 必然缺失——且原报错是 SQLite 的 `unable to open database file`（mkdir 对已存在目录成功），运维看不出是权限问题。修复：① `Settings.ensure_dirs` 对数据/沙箱目录做可写检查（`os.access(W_OK)`，mkdir 的 PermissionError 同样包装），不可写即抛带出路的 `PermissionError`（`mkdir -p data && sudo chown -R 1000:1000 data` / 换 named volume / 直接运行时确认属主）；CLI `main()` 捕获后打印 `[fatal]` 退出码 2。② README「Docker 部署」代码块加入 fresh clone 前置步骤并说明原因，compose 挂载处加注释。真实镜像验证：不存在的宿主目录挂进去 → `[fatal] 目录不可写：data（当前进程 uid=1000）…` 退出码 2（目录确为 `root root`）；chown 1000:1000 后容器正常启动建出 myagent.db 等文件。回归 2 条（非 root 运行；旧码上抛的是裸 mkdir 报错、不含 chown 指引）。
- **中-9 滚动摘要等辅助 LLM 调用不计入 run 预算：成本约束对它们不生效**【实测】（第一轮中-14 遗留的另一半）：`LoopBudget.add` 只在 `call_model` 里调用，而 `LLMSummarizer`（接 `router.llm()`）、记忆抽取（`extract_llm.chat`）、LLM 重排（`retriever.py`）都直接 `llm.chat`——实测摘要 51,000 tokens + 回答 320 tokens、预算 $0.5 → 实际 $5.13，run `completed`，记账 $0.032；README「预算硬约束」对长会话的实际开销不成立，`/runs` 面板与评测成本断言同样低报。修复：`context.budget_var` + `bind_budget()`——`AgentRunner` 把每个 run 的 `LoopBudget` 绑进上下文（首轮 `_execute` 与审批恢复 `_execute_resumed` 两条路径，子任务继承）；三处调用点经 `charge_run_budget(response, llm, what=…)` 计入：用量取 provider 回报，缺失时按文本估算并用 `llm.cost` 计价（与 `call_model` 降级口径一致），计入后立即 `budget.check()`——辅助调用把预算打穿同样以 `LLMBudgetExceededError` 停下（摘要在 `call_model` 内抛出 → run failed；召回重排打穿 → 主模型一次都不调；重排/记忆抽取自身的 best-effort 捕获不变）。记忆抽取发生在终态落库之后：计费后补写 `run.usage` 并 `update_run`（终态帧已交付、不改时序；`/runs` 面板与评测以记录为准）。无绑定时 no-op（直调工具、CLI 非运行路径不受影响）。回归 4 条（旧码上摘要打穿预算仍 `completed`、抽取成本 0.0083 未入账）。
- **高-1 Docker 默认部署路径上 Python 沙箱完全无隔离 → production fail-closed**【真实镜像黑盒】：`python_execute` 的网络命名空间与文件系统监狱都依赖 `unshare`，Docker 默认 seccomp 禁止该调用，`sandbox_isolate_*=auto` 只打两行 WARNING 就降级为"无隔离直跑"——用项目 Dockerfile 构建、按 compose 等价参数起容器后，沙箱代码读到 `/proc/1/environ` 里的 `MYAGENT_LLM__API_KEY`、看到全部数据库、直连外网 200/401，且 `python_execute` 是 WRITE 级默认免审批。修复三层：① `build_state` 启动期经 `sandbox.check_sandbox_policy` 自检（与执行路径共用 `_unshare_path`/`_fs_jail_works` 缓存），production 下配置要求的隔离不可用即抛 `SandboxIsolationError` 拒绝启动，`python_execute` 调用期同款兜底（未经 build_state 的调用方/启动后能力变化）；`MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true` 可显式接受降级（ERROR 日志写明后果），`isolate_*=on` 强制隔离不被该开关覆盖；非 production 始终仅告警（零配置可离线运行，macOS 本就无 unshare）；摘除 `python_execute` 后跳过检查。报错与 CLI `[fatal]`（`main()` 捕获，退出码 2，无 traceback）都给出四条出路（外层 gVisor/Firecracker + 接受降级 / 放行容器能力 / `MYAGENT_TOOLS__DISABLED` 摘除 / 宿主机启用 userns）。② 纵深：production 启动时 `protect_process_environ()` 把 API 进程设为 non-dumpable（`prctl(PR_SET_DUMPABLE,0)`），实测同 uid 子进程读 `/proc/<pid>/environ` 由成功变为 EACCES——即使接受降级，key 也不再可读（`MYAGENT_TOOLS__SANDBOX_PROTECT_ENVIRON=false` 恢复调试器 attach）。③ 文档：README「安全设计」与「Docker 部署」如实写明限制与三选一；compose 注释给出让完整隔离在容器内成立的最低组合（实测 Docker 28.1.1 / Ubuntu：`cap_add: [SYS_ADMIN]` + `security_opt: [apparmor=unconfined, systempaths=unconfined]` 或 `privileged`——默认 seccomp 之外 AppArmor 拦挂载传播、masked `/proc` 路径让内核拒绝在 userns 内挂新 procfs，只加 SYS_ADMIN 不够），并明示该组合等于放弃容器自身的大部分隔离；AGENTS 已知坑、`.env.example` 同步。回归：`tests/test_round7_fixes.py` 10 条（旧码上 8 条失败、2 条等价守卫）；另 4 条参数化用例钉住报错文案 / README 里写的环境变量名（`SANDBOX_ALLOW_DEGRADED`、`SANDBOX_PROTECT_ENVIRON`、`DISABLED`、`ENABLED`）确实绑定到字段——自查时发现文案曾把开关写成`…ALLOW_DEGRADED_SANDBOX`，被 `extra=ignore` 静默吞掉、配置毫无效果，真实容器里实测才暴露。
- **中-4 死配置接线**（`MYAGENT_TOOLS__ENABLED/DISABLED`、`AGENT__MAX_STEPS`、`MEMORY__EXTRACT_TIER`）：实测配 `TOOLS__DISABLED=["python_execute","http_request"]`、`TOOLS__ENABLED=["calculator"]` 后仍注册 18 个工具、`python_execute` 直调照常执行——三个字段全仓零消费方，运维"以为已关闭"是安全预期落空。`ToolRegistry` 新增 `disabled` 集合：注册期跳过（含 MCP 后续注册的工具，INFO 日志）+ 调用期 `ToolPermissionDeniedError`（模型模式 failed 结果 / strict 抛错）；`build_tool_registry` 按 `enabled` 过滤内置/业务工具（MCP 工具不受允许清单限制），`ENABLED/DISABLED` 里对不上任何内置工具的名字启动 WARNING（拼错同样危险）。`AgentRegistry(default_max_steps=)`：未在 agents.yaml / override 单独写 `max_steps` 的 agent 取 `MYAGENT_AGENT__MAX_STEPS`（资产覆盖仍在其后）；记忆抽取按 `MYAGENT_MEMORY__EXTRACT_TIER` 选档（原 `_small_llm` 写死 small）。`.env.example` 补「Tools / budgets」节。回归：`tests/test_round7_fixes.py` 7 条（旧码上全部失败）。

#### 2026-12-01 全库核对第六轮（对应 list.md「第六轮」，条目编号即其 高/中/低-N）

> **修复质量复查（2026-12-02）**：对上述修复做了三项独立核验——①全部新回归测试逐条放到**修复前**的源码（`1ea7293`）上运行——终版结果：后端 `tests/test_round6_fixes.py` 50 条中 44 条失败、2 条原样挂死（OCR 死锁即缺陷）、4 条通过属预期（3 条是设计上的等价守卫；"空首帧保留 model"针对修复阶段自身引入的回归，旧码本无此缺陷，对中间提交 `11a474a` 运行则失败）；前端修复阶段新增 8 条全部失败，复查补的低项批 16 条中 13 条失败（3 条等价守卫）——确认测试钉住的是缺陷行为而不是新 API 报错，并据此修正了 5 条在旧码上也通过的空转测试（见下方"第六轮回归测试补强"）；②手工端到端复跑沙箱/文件工具/流式等高风险路径；③逐笔重读 diff 找修复自身引入的回归。复查发现并返工的问题记录在本段之下，每条注明它修的是哪一笔。原始复现脚本位于 `/tmp`（机器重启后已清理）——**持久化的复现证据是 `tests/test_round6_fixes.py` 与 `web/src/test/chatViewFlow.test.tsx` 等回归测试本身**，list.md 各条的证据路径以测试为准。

> 第六轮核对（先读文档 → 实测基线 → 核心链路逐行读码 → 每条指控脚本亲手复现 / 真实服务黑盒验证）发现 高 2 / 中 18 / 低一批，当日全部修复，每项一笔提交（代码 + 回归测试 + 本 CHANGELOG 条目同笔）；清单、证据与逐条修复 hash 见 **list.md** 第六节。修复后基线：**436 用例全绿**（20 个测试文件，禁网口径）、ruff 全绿、前端 vitest **62 用例** + eslint + build 全绿、`make coverage` 禁网端到端 **90.5% ≥ 78**。

- **第六轮回归测试补强**（质量复查，只动测试）：对 `tests/test_round6_fixes.py` 全部 50 条做变异复核（逐条放到修复前源码 `1ea7293` 上运行）：44 条失败、2 条原样挂死（OCR 死锁即缺陷）、4 条为设计上的等价守卫（无 `/proc` 回退、`list_dir` 顺序、`split_history` 等价、空首帧重试窗）。另修正 5 条空转测试——①EvalRunner 记忆测试从**存活会话**推导主体，而 eval 会话跑完即删，残留的 `eval:<id>` 主体从未被检查（旧码上也通过）——改为全表主体扫描 + 对照组（直接抽取必须落一条），旧码上复现 `eval:eval_97e320cc5d` 残留；②"空首帧保留 model"测试夹具第二帧也带 `model`，首帧被丢也能从后帧拿到——在有回归的中间提交 `11a474a` 上照样通过；第二帧去掉 `model` 后对 `11a474a` 失败（`model is None`）；③DOCX 炸弹改用真实 64MB 阈值、结构合法的 docx（68MB XML 压缩后 ~80KB），不再 monkeypatch 私有常量——旧码上是干净的 `DID NOT RAISE RetrievalError`；④沙箱输出上限断言改用字面量 5MB、⑤工作区测试把新函数导入挪到行为断言之后——二者在旧码上的失败从 `AttributeError`/`ImportError` 变为行为差异（300MB 全量物化 / `'subject-x/..'` 解析到沙箱根）。新增 3 条真实路径测试：`python_execute` 清理保留活跃工作区（旧码上活跃工作区被清）、EvalRunner 零记忆残留、`/chat` 对空子代理 supervisor 返回 422（真实 ASGI 服务，旧码 200 + "Task exception was never retrieved"）；LangGraph 适配器测试由结构断言改为行为断言（approved 透传、usage 末帧为准、预算超限、fanout 降级，旧码上 approved 透传直接抛 `ApprovalRequired`）。
- **前端低项批复查补全**（质量复查，修的是 低项"前端低项批"）：初版有三处没修到位——①`RunsView` 的选中守卫只加在点击路径，5 秒轮询 `refresh` 里 `await api.run(wanted)` 之后仍直接 `setActive`：轮询在途时用户切到 B，晚到的 A 响应把选中跳回去（窗口期内批准/取消按钮作用于旧 run，下一次轮询才自愈）——轮询路径补同款守卫，已离开的 run 的加载失败也不再弹错误条；②`EvalsView` 持久化报告的元素形状校验注释声称拦 `scores`/`tool_calls`，实际只查了 `case_id`/`passed`——元素缺任一字段仍在渲染期 `Object.entries(undefined)` / `.join` 抛 TypeError 进 ErrorBoundary 且"重试"再崩——补齐两项校验，历史行回看对缺 `scores` 的结果归一为 `{}`；③`saveLastReport` 的 `localStorage.setItem` 无防御——禁存储时评测明明跑成功，`SecurityError` 却被 `runEval` 的 catch 当成评测失败弹错误条——持久化降级为 best-effort。新增 `web/src/test/viewsLowBatch.test.tsx`（8 条）与 `apiLowBatch.test.tsx`（8 条）把整批前端低项钉住（SSE CRLF 分帧/无空格 `data:`/缺 `event:` 行回退顶层 type、跨块残片、422 明细、禁存储下 `readApiKey`/App 首帧/评测页、RunsView 两条路径的选中竞态、EvalsView 四种损坏形状）；放到修复前源码上 13/16 失败且全为行为差异，另 3 条为等价守卫。前端 vitest 62 → **78 用例**。
- **沙箱修复返工**（质量复查，修的是 低项"孤儿补杀"与 高-1）：①为孤儿补杀加的轮询每 50ms 全量扫描 `/proc`（本机 242 进程实测 5ms/次 ≈ 10% 单核/每次执行，进程多的主机线性放大），并把 API 进程本身设成 child subreaper（进程级全局副作用：此后所有被遗弃的后代都挂到 API 进程名下）。改为独立的收割包装器：仅无 pidns 的降级模式套一层 `python -I -S -c` 包装器，由它自己登记 subreaper、主进程一退出即 SIGKILL 并收割被收养的孤儿——确定性、零轮询、API 进程不受影响；监狱模式（pidns 随 init 退出清空）本就不需要。②监狱 bootstrap 的宿主路径（监狱目录/venv/工作区/解释器/脚本）由"字符串替换进 `sh -c` 源码"改为经环境变量传入、用户代码启动前 unset——路径不再进入 shell 源码文本，引号注入面从根上消除。③管道读取改原始 fd + 增量 UTF-8 解码：主线程 close 与读线程阻塞 read 不再经 TextIOWrapper 的解释器级锁；跨 64KB 块的多字节字符不再被切成替换符（实测 60001 个中文字符零替换）。手工核对：监狱/降级两模式下沙箱内均看不到宿主路径变量、输出上限生效、退出码透传、孤儿零存活、无监狱目录残留。回归：round2 监狱契约测试随环境变量方案再迁移（无占位符/无 mktemp/`_jail_env` 映射/unset）。
- **流式两处与停车取消的小补丁**（质量复查，修的是 低项"流式解析两处"与 中-8）：①"空首帧不计首包"的修复把跳过的空帧直接丢弃——`model` 名若只出现在首帧（部分兼容层）就丢了；现在空帧保留并在首个实质帧前回放。②`"delta": null` 帧被整帧跳过时连带丢掉它携带的 `finish_reason`——该帧常是末帧，`finish_reason="length"` 丢失会让截断输出被当成正常结束；现在按空 delta 处理并保留 finish_reason/usage/model。③`_cancel_parked` 新建的 emitter 用默认 `keep=1000` 重放历史，超长 run 停车时 `run.events = list(emitter.events)` 会用截断后的序列覆盖（DB 版 store 因增量写不受影响，内存版 store 丢早期事件）；改为 `keep=max(1000, len(run.events)+200)`，与 `decide_approval` 同口径。回归测试：首帧独有 model 名被保留、null-delta 末帧的 `finish_reason="length"` 被保留、1500 条历史的停车取消在内存 store 上一条不丢且有序。
- **文件工具 fd 复核返工**（质量复查，修的是 中-17）：①**可移植性**——初版用 `realpath("/proc/self/fd/N")` 取 fd 真实路径，没有 `/proc` 的平台（macOS）上原样返回路径而被判成越界，`read_file`/`write_file`/`list_dir` 全部失效（注释写的"退化为主机行为"代码里并没有）；改为 `os.readlink` 取不到即跳过复核，resolve 阶段的越界检查仍生效（读码结论，本机 Linux 无法真机复现 mac 行为）。②**fd 二次关闭窗口**——`os.fdopen` 接管 fd 后若 with 块内抛错，异常处理器再 `os.close(fd)` 一次；fd 号在此期间可能已被线程池里的其他打开操作复用，会关掉无关的 fd。改为所有权移交后置 -1、只关一次。③**写路径副作用**——竞态下末段被换成符号链接时，`O_CREAT` 会先在链接**目标**处创建出空文件再被复核拦下；加 `O_NOFOLLOW` 直接 ELOOP。④`list_dir` 初版先截断后排序，超过 500 项时与原实现取到的集合不同；改为先排序再截断，且条目类型经 `dir_fd` 相对已打开的目录 fd 解析（不受期间换链影响），与原 `is_dir()/is_file()` 口径一致（悬空链接记 `-`）。回归测试：无 `/proc/self/fd` 时三类访问照常可用且越界仍被 resolve 拦、竞态换链下的写入不产生目标文件、523 项目录的排序/截断与原实现一致。
- **工作区目录名规则放宽为路径段校验**（质量复查，修的是 高-1 的兼容回归）：初版的字符白名单 `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` 把邮箱式（`alice@example.com`）、租户式（`tenant/user`）等完全合法的 subject 也哈希成了 `w-<sha>` 目录——升级后这些用户的直调工作区（`subject-<sub>` 下的既有文件）会"消失"。白名单当初要同时担两件事（路径别名 + shell 注入），而后者已由上一条的"宿主路径经环境变量传入 bootstrap"根除，于是规则收窄到真正危险的**路径别名**：仅空段/`.`/`..` 段、前导 `/`、NUL/控制字符、超长（>200 字节）才落哈希目录，其余 subject 维持升级前的目录布局。回归测试：五类别名形态（含 `//`）全部落沙箱根下的哈希目录、邮箱式/租户式 subject 目录名不变、带引号注入载荷的 subject 在监狱与降级两种模式下代码正常执行且宿主侧载荷未被执行。
- **沙箱工作区目录名白名单**（高-1）：直调工具（`POST /tools/{name}/invoke` 无 session_id）的工作区名取 `subject-<subject>`，而 `subject` 来自 JWT `sub`（外部 IdP 签发、平台不校验字符）——`sub="x/.."` 经 resolve 后恰为**沙箱根**（`read_file` 直读他会话文件，实测拿到他人 `secret.txt`）；含引号的 `sub` 被字符串替换进监狱引导脚本的 `sh -c` 双引号里，在 pivot_root 与 capability 降权之前的**宿主侧**执行任意命令（实测宿主文件被复制出来）。现在 `workspace_for` 对目录名做字符白名单（`[A-Za-z0-9][A-Za-z0-9_.-]{0,127}` 且无 `..`），不合规一律落 `w-<sha256[:24]>` 哈希目录（不报错，保持可用性）；正常会话 id 行为不变。回归测试：别名/引号两种 `subject` 的工作区安全 + 恶意 subject 直调 `python_execute` 黑盒正常执行。

- **supervisor 空子代理三处快速失败**（高-2）：第五轮 高-3 只堵了"子代理名不存在"——`subagents: []`（自定义 spec / 旧版热加载写入）在 `/chat` 预检（只查未知名字）放行后，`start_run` 在 create_run + 用户消息落库**之后**才经 `build_loop` 抛 `ValueError`：真实服务黑盒复现 `/chat` 200 开流后 0 事件、run 永久 `running`、`cancel` 返回 `requested:false`、日志仅一条 asyncio "Task exception was never retrieved"，3 条后会话并发槽占满。现在：①`AgentRegistry.apply_assets` 拒绝空列表并告警（保留旧值）；②`/chat` 入口预检 supervisor 至少一个子代理（422）；③`start_run` 的 `build_loop` 前置到任何持久化之前——配置错误不再留任何行。回归测试：空子代理 `start_run` 抛错不留用户消息、热加载空列表被拒绝。

- **停车 run 取消的终态事件落 `run_events`**（中-8）：`_cancel_parked` 的新建 emitter 把终态帧 `stage` 后直接 `update_run(run)`——此时 `run.events` 停留在停车时点，`GET /runs/{id}/events` 重放里永远没有 `run.cancelled`（实测 status 已是 cancelled 而事件末尾仍是 `approval.required`），README 声明的断线重放通道对这条终态永远缺最后一帧；且该路径的 `update_run` 无兜底，DB 写失败时终态帧连同状态一起丢失。现在与 `_persist_terminal` 同口径：`run.events` 整表替换为 emitter 的完整序列（重放历史 + 终态帧）、写库失败只记日志不扣发终态帧。回归测试：取消停车 run 后 `run.cancelled` 在 run.events 且 seq 排在 `approval.required` 之后。

- **批准执行入可取消任务、已删会话不再被复活消息行**（中-1）：approve 路径把被批准的工具**内联在 HTTP 请求协程里**执行——执行期间 run 不在 `_tasks`，`request_cancel` 对它返回 False；`DELETE /sessions` 到达时工具照常执行，恢复 run 继续调模型（实测删除后又调 2 次），收尾 `_persist_session` 退回整表覆盖分支把 6 行消息 INSERT 回已删会话。现在：①批准执行登记为 `_tasks` 任务（取消/删会话与运行中 run 同语义；取消窗口按取消意图终态化、已产生结果先落会话、端点照常返回 cancelled 状态）；②`_persist_session` 区分「会话已删」（跳过持久化）与「存储故障」（退回原行为报错）。回归测试：慢退款执行中删会话 → sessions/runs/messages/run_events 四表 0 行、退款至多执行一次。

- **OCR 权重缺失的「按需下载」不再自我死锁**（中-2）：`_ensure_loaded` 持有不可重入的 `threading.Lock` 期间调用 `_ensure_file`，其"文件缺失 → 下载"分支（第四轮 低-27 的并发首下载互斥）再次 `with self._lock`——同一线程自我等待、锁永不释放（实测 det/rec/preprocessor 三种缺失形态的工作线程全部挂死）。这是 README/AGENTS 写明的首次使用路径（`data/models/ppocrv6/` 只在本地）。锁改 `threading.RLock`：跨线程互斥语义不变、嵌套取放安全。回归测试：假下载（不联网）下 `_ensure_loaded` 必须在超时内大声失败而不是挂死。

- **`replace_existing` 先嵌入后删旧**（中-3）：`ingest_text`/`ingest_file` 的同标题更新（默认开启）先删旧文档再嵌入——嵌入端点瞬时不可用（LLMError）时旧文档已删、新文档未写，一次普通更新变成数据丢失（实测库由 1 篇变 0 篇；`POST /kb/ingest/*` 把该错误映射为 503，用户重试时旧内容已不在）。现在删除移到嵌入成功之后：失败时旧文档原样保留、重试即恢复；成功路径替换语义不变。回归测试：嵌入故障下同标题入库旧文档仍在、成功路径仍替换。

- **Qdrant 后端错误路径收口**（中-15）：chunks 集合延迟创建的设计让**全新部署**的读路径直接 scroll 不存在的集合——`/kb/search`、`stats`、`dim_histogram`、`/kb/reembed` 全部裸 `ValueError: Collection not found` → 500（实测）；进程重启后换嵌入模型的首个 upsert 同样是裸 `ValueError: Vector dimension error`（同进程内走的是可操作的 RetrievalError，重启即丢失）。现在：集合不存在时读路径按空库处理（`all_chunks→[]`、`get_chunk→None`、`delete_document→False`）；实例构造时从已存在的集合读出真实维度，维度不匹配统一包成指路 `kb-reembed` 的 `RetrievalError`。回归测试：全新部署六类读操作全空不抛、重启换模型入库 → RetrievalError（qdrant extra 缺失时跳过）。

- **全库合并 BM25 视图首建与并发入库的竞态**（中-16）：`_index_new_chunks` 对全库视图的判断在 `_ALL_INDEX_KEY` 锁**外**——`_ensure_all_index` 首建期间（已读完 store 快照、仍在工作线程构建）并发入库的新块判断为 False 被跳过，首建完成后 `_all_indexed=True`，新块在跨库检索（`kb=None`）里永久缺席且不自愈（实测 store 31 块 / 全库索引 30）。现在判断与增量 add 整体移入全库锁内：首建进行中则等待，完成后新块正常加入。回归测试：SlowIndex + HookedStore 协调（首建线程读完快照时事件通知）下并发入库，全库索引必须含新文档且检索命中。

- **文件工具 open 后按 fd 复核包含性**（中-17）：`resolve_in_sandbox` 的 resolve() 检查与 `open()` 之间存在 TOCTOU——工作区对沙箱是 rw bind 挂载，`python_execute` 的代码可在两步之间把路径分量换成指向宿主的符号链接（实测 4000 次并发换链读到 20 次 `/etc/hostname`，editor 同时直调 python_execute 与 read_file 即可读到服务用户可读的任意宿主文件）。现在 `read_file`/`write_file`/`list_dir` 全部改为 fd 化访问：`os.open` 后经 `/proc/self/fd/N` 复核实际打开对象的包含性——fd 指向的是打开瞬间的 inode，open 之后换链只影响路径名；复核失败的 fd 立即关闭并抛 PermissionError。回归测试：符号链接逃逸被拒（确定性）+ 1200 次并发换链零泄漏（修复前同口径实测命中）。

- **DOCX 解压放大上限**（中-18）：上传接口的 20MB 限制按**压缩后**字节计——高压缩比的 `word/document.xml` 解压放大后被 python-docx 全量物化再截断（实测 0.28MB 压缩 → ~240MB XML，耗时 17.5s、峰值内存 +211MB；同压缩比 20MB 上限内可造 ~17GB XML）。现在解析前用 zip 条目的 `file_size` 廉价预检未压缩总量（默认 64MB，`_MAX_DOCX_UNCOMPRESSED`），超限抛可操作的 RetrievalError。回归测试：收紧上限下高压缩 docx 在物化前被拒、正常小文档不受影响。

- **沙箱输出读侧上限**（中-4）：`run_python` 用 `communicate()` 无上限地读完整个管道，stdout/stderr 截断发生在**全量物化之后**——实测子进程 1.9s 写 300MB stdout，API 进程峰值内存 40→899MB；模型代码一行 `while True: sys.stdout.write(...)` 即可 OOM 服务进程。现在双读线程各自累计、超过 4MB 上限即停止读取并主动杀进程收场（与墙钟超时同一收场路径；正常输出行为不变，截断语义仍在 python_execute 的 truncate_text）。回归测试：300MB stdout 的读取有界（<5MB）、有界时间内返回，正常输出不受影响。

- **只读 SQL 单值物化上限**（中-5）：`fetchmany` 把整行取回后 `_jsonable` 才做 4096 字符截断——`hex(zeroblob(150MB))` 一行让 API 进程峰值内存 32→1034MB（连接未设 `SQLITE_LIMIT_LENGTH`，默认 1GB）。现在连接级 `setlimit(SQLITE_LIMIT_LENGTH, 1MB)`：巨值在 SQLite 层即报 `string or blob too big`（DataError），物化有硬上界；1MB 远超 4096 截断口径，合法单元格不受影响。回归测试：巨值查询快速报错且 RSS 增长有界、正常查询行为不变。

- **工作区清理改空闲时长淘汰**（中-6）：`clean_workspace` 按目录 mtime 淘汰"最旧的 50 个"——viewer 只需 `list_dir`（`tool:invoke:read`）刷出 51 个新会话目录，即可把活跃会话的工作区挤进淘汰区（实测受害会话的 `report.pdf` 被删除、随后读取 FileNotFoundError；目录 mtime 只在增删条目时变化，长期覆盖写文件的活跃会话反而更"旧"）。改为空闲时长淘汰：目录 mtime 早于保留期（`MYAGENT_TOOLS__SANDBOX_WORKSPACE_RETENTION_HOURS`，默认 24h，0 关闭）才删——`python_execute` 每次执行都在工作区创建/删除运行脚本，活跃会话天然新鲜。回归测试：51 目录挤出攻击下受害工作区完好、过期目录被清、0 关闭路径。

- **root_path 子路径部署下门卫与限流失效**（中-7）：`OpsAuthGateMiddleware` 用 `scope["path"]` 精确匹配、限流中间件用它做 `startswith(api_prefix)`——都不剥 `root_path`，而 Starlette 路由层会剥：`uvicorn --root-path /pfx` + 不剥前缀的反代下，未认证 `/pfx/metrics`、`/pfx/openapi.json`、`/pfx/docs` 全部 200（21KB API schema 匿名可读），带 key 的 `/pfx/api/v1/*` 不消耗任何限流桶（实测）。现在两个纯 ASGI 中间件统一经 `_route_path`（剥 root_path，旧版 Starlette 的不含前缀形态不受影响）。顺带：`/docs/oauth2-redirect` 与 `/docs/`、`/redoc/` 家族路径纳入门卫（原先仅四个精确路径，Swagger 重定向页匿名可达）。回归测试：TestClient(root_path="/pfx") 下运维端点 401、API 请求入限流桶、oauth2-redirect 401。

- **知识库变更失效应答缓存、命中路径回放引用**（中-9）：缓存键只含 subject+agent+query，KB 入库/删除/重嵌入不失效缓存——知识以召回块注入（非工具调用）的 `kb_qa`/`customer_service` 回答照常落缓存，文档更新后命中路径回放旧政策（实测第二次提问仍答"7 天内申请"且未检索）；且命中路径硬编码 `citations=[]`——严格引用代理的命中回答只剩正文里的 `[n]` 标记。现在：四个 KB 变更端点统一经 `_invalidate_kb_cache` 失效两级缓存（与 refresh-assets 同口径）；缓存写入时把引用存进条目 metadata、命中时回放。回归测试：命中 run 带 1 条引用、失效后重新检索并给出新政策答案。

- **上下文溢出不再重试、不进熔断**（中-10）：`LLMContextLengthError.retryable=True`（语义是"调用方压缩后可重试"）被韧性层当成瞬时故障——同一超长请求原样重试 3 次 + fallback 1 次，且计入熔断：单个用户连发两条超长消息就把主模型熔断 60s，全站流量被切到备用模型（实测两次溢出后 primary failures=5、state=open，后续正常请求跳过主模型）。现在 `LLMContextLengthError`/`LLMUnsupportedParamError` 视为确定性失败：当前模型内不重试（每次请求恰好 1 次）、不计熔断；fallback 到更大上下文/不同参数集模型的语义保留。回归测试：三次超长请求下两模型各恰好被请求 3 次（每请求 1 次）、熔断器保持 closed。

- **跨源重定向剥离 API 认证头**（中-11，五 中-4 残余）：固定三元组 `authorization/cookie/proxy-authorization` 漏掉了最常见的 API 认证头——实测 A 源 302 → B 源（另一端口）收到完整 `X-Api-Key: SECRET-APIKEY` 与 `X-Auth-Token: SECRET-XAUTH`。改为按名称模式剥离（authorization/cookie/proxy-/token/secret/credential/api-key/auth/signature/session），凭据语义的头宁枉勿纵，普通自定义头（X-Request-Id）不受影响。回归测试：双回环靶机下跨源 302 后 X-Api-Key/X-Auth-Token 不转发、X-Request-Id 照常（五 中-4 原测试继续通过）。

- **对话页交互三处**（中-12/13/14，同文件簇一并提交，vitest 54→58）：①**「停止」取消到旧 run**（中-12）——`runIdRef` 只在为空时写入、只在流仍持槽位时清空；流式进行中切会话/点「断开」后 `abortRef` 被置空、旧流 finally 跳过清理、`send` 起始也不重置，下一次 run 的 id 写不进 ref，「停止」把请求打到**上一个会话的旧 run**（组件测试实测取消 `/runs/run_A` 而当前是 run_B，新 run 服务端继续跑而 UI 显示已停止）。现在切会话、断开、send 起始三处同步清空 `runIdRef`。②**审批卡复活**（中-13）——`pending` 是流级闭包变量、命中 `approval.required` 即赋值且从不清空，之后每帧 `if (pending) setApproval(pending)`：批准后 800ms 定时器清掉的卡在同一条流的下一帧立即重现（再点批准必 409）；服务端 deny 决策还复用 `approval.required` 事件回传（`tool=None`），前端把 `{'tool': None, 'args': null}` 渲染成「执行 None」的卡。现在：决策成功即登记 `run:call`（onEvent 据此丢弃旧 pending；失败保留卡片并提示）；带 `decision` 的事件不再建卡。③**输入法组合中的 Enter 发送拼音半成品**（中-14）——ChatView/KBView 的 keydown 只判 `key==="Enter"`，Firefox/Safari 选词确认的回车冒泡为 Enter 直接发送（Chrome 发 `Process` 不受影响）。现在 `isComposing || keyCode===229` 直接 return。回归测试：新增 `chatViewFlow.test.tsx` 4 例（fetch 全打桩：停止取消当前 run / 批准后不复活 / deny 回传不建卡 / IME Enter 不发送且普通 Enter 正常）。

- **监狱临时目录不再残留**（低）：bootstrap 的 `trap cleanup EXIT` 因末尾 `exec` 永不触发（内层 sh exec 掉了本 shell）——但即使去掉 exec 也清不掉：`pivot_root` 之后 `$J` 就是新根，trap 里的 `umount/rm "$J"` 指向新根中不存在的路径，宿主 `/tmp` 的目录（tmpfs 挂载点）从来清不掉，每次执行残留一个（实测 1847→1848 只增不减）。现在监狱根目录由**父进程** mkdtemp 并经 `@JAIL@` 占位传入，进程退出、命名空间销毁、tmpfs 卸载后由父进程 rmtree（自检探针同口径）。回归测试：run_python 前后 `/tmp/.myagent-jail-*` 集合不变、正常执行不受影响。

- **OCR 加载失败不残留半初始化坏态**（低）：`_ensure_loaded` 顺序赋值 `_det → _rec → _table`——rec.onnx 损坏时 `_det` 已置、其余为 None，下次调用因 `self._det is None` 不成立跳过加载，`recognize_image` 直接 `AttributeError: 'NoneType' object has no attribute 'run'`，直到重启（实测两次调用形态为 `RuntimeError` → `AttributeError`）。现在失败时整体回滚三个字段再抛出：下一次调用真正重试。回归测试：垃圾权重下两次 `_ensure_loaded` 同形失败、无 AttributeError 坏态。

- **NaN 金额与未知工具名泄露**（低，两项一并提交）：①`parse_tool_arguments` 用非严格 `json.loads`——`{"amount": NaN}` 解析成 `float('nan')` 后，退款守卫 `x <= 0 or x > 上限` 对 NaN 恒为 False，实测 `process_refund` 退款 **nan 元**成功且订单被标记已退。现在参数层严格解析（`parse_constant` 拒绝 NaN/Infinity）+ 递归 `_all_finite` 二次把关（extract_json 修复路径仍宽松）+ 守卫层 `math.isfinite` 双保险。②未知工具的报错把全量工具名回给低权限主体——`hide_unauthorized` 让 viewer 的 schema 只有 `get_order`，但模型幻觉一个工具名后收到的错误文本却列出 `process_refund` 等全部工具。现在可用清单按调用者权限过滤。回归测试：NaN 字面量/NaN dict 均被拒、正常参数不变、退款守卫拒绝 nan；viewer 收不到未授权工具名而 admin 全量可见。

- **护栏 warn 模式留痕**（低）：五 低-5 让 `guardrail_injection_action=warn` 可配，但 runner 只看 `verdict.allowed`——warn 命中的注入尝试无事件、无日志、无 run 标注（实测相关日志 0 条），运营侧无法观测，warn 与"关闭"无异。现在 warn 命中发 `guardrail.blocked` 事件（带 `action:"warn"`、规则名与命中片段）+ WARNING 日志，放行行为不变；控制台/评测对该事件类型按未知类型忽略，持久化走既有脱敏通道。回归测试：warn 配置下 run 正常完成、事件与日志齐备。

- **`/memory` 端点接线 `memory:*` 权限**（低）：`memory:*`（三 低-13 清点过的"定义后从未被检查"残余）——`GET /memory` 无 require：零权限 key 200（对照 `/audit` 403）、无 `memory:*` 的 viewer `DELETE /memory/{id}` 通过授权门、仅在查找时 404（黑盒实测）。现在读 `memory:read`、写 `memory:write`：editor 的 `memory:*` 前缀匹配不受影响，viewer/零权限 403。回归测试：黑盒三类 key 的读/删矩阵。

- **评测记忆不抽取、会话锁回收**（低）：①`EvalRunner` 以一次性 `eval:<id>` 为主体发起 run，收尾的自动记忆抽取照常运行——抽取的记忆无清理通道、按评测次在 memory.db 累积（实测 delete_session 后仍残留 1 条/次），也让评测可复现性受记忆注入影响。`start_run` 新增 `extract_memory` 开关，评测路径关闭。②`_session_locks` 全部 `setdefault`、无删除点——会话删光后每会话一把 asyncio.Lock 永久留存。`delete_session` 成功后弹出（并发来迟者拿新锁，而会话已删、持久化走 vanished 跳过）。回归测试：评测主体零记忆残留、正常路径仍抽取、删除后锁回收。

- **fallback 恢复"单次尝试"约定**（低）：`build_llm` 递归构造——每个 fallback 又是带完整重试（默认 3 次）与独立熔断器的 ResilientLLM，外层 docstring 承诺的 *Each fallback model gets a single attempt* 被内层放大：503 时实测主 3 次 + fallback 3 次；双层熔断叠加后真实错误被 `no model available (circuit open)` 掩盖。现在 fallback 构造为裸 `OpenAICompatLLM`（提取 `_openai_llm_from_spec` 复用）：外层 wrapper 对所有位置统一计时/计 metrics/发事件（五 低-10 的接线不变），`_breaker_for` 挂在裸实例上仍有独立熔断。回归测试：chat/stream 两路径下 503 → 主 3 次 + fallback 恰好 1 次。

- **流式解析两处兼容性收口**（低，一并提交）：①**空首帧关闭重试窗口**——常见兼容层先发 role-only 占位块（`content:""`）再断连：resilient 把这个空帧当成"首包"，用户尚未见到任何 token 就把可重试的连接故障按 `mid_stream` 处理（实测首帧前断连重试 3 次、空首帧后断连只请求 1 次）。现在空帧（无内容/无推理/无工具/无 finish/无 usage）跳过不计首包。②**`"delta": null` 帧**——个别兼容层末帧发 null delta，`delta.content` 直接 `AttributeError`，把已收完的正常流判成失败。现在该帧跳过（仅透传其 usage）。回归测试：自建 abort transport 下空首帧+断连重试满 3 次；null-delta 流正常收尾（content=hello、finish=stop）。

- **LLM 层杂项五处**（低，一并提交）：①`BaseLLM(capabilities=set())` 经 `or {"tools"}` 被静默变成支持工具——显式声明"无能力"的模型照发工具 schema；现尊重显式空集，缺省不变。②`StreamAccumulator` 的 usage "首帧即锁定"——逐帧累计回报的兼容层（Ollama/vLLM）只记到部分值（实测 10/3 记成 10/1）；改 last-wins，与 `loops.call_model` 同口径。③路由 cost 策略：显式定价（含全 0 的免费模型）被 `pricing.known`（快照命中与否）挡在档位参考价之后，免费模型被判贵（实测 0.002050 vs 付费小档 0.000307）；现在显式定价优先。④`routing.{tier}_model` 配置绕过能力过滤——`needs_vision` 的请求被路由到配置的无视觉模型；现在配置模型不在 capable 集合时回退档位内候选。⑤complexity 策略目标档位无可用模型时，reason 仍写目标档位误导归因；现如实标注"无可用模型，回退首选"。⑥`OTelBridge(endpoint=…)` 在未装 OTLP exporter 时照样 `available=True`——tracer 无 processor，span 静默丢弃且无告警；现保持不可用并 WARNING 指引安装。回归测试：空 capabilities 生效、last-frame usage、OTel 不可用路径（装了 exporter 的环境跳过）。

- **utils 边界两处**（低，一并提交）：①`extract_json` 取首个可解析值——弱模型输出以编号列表开头（`'[1] see {…}'`）时返回 list，真正的 JSON 对象被丢掉（计划/决策解析要的是 dict）；改为多候选时 **dict 优先**（只有 list 时行为不变，既有测试口径不受影响）。②`split_history` 的逐条丢弃循环每丢一条就对整个 kept 窗口重新 `count_tokens`——长历史 O(n²) 次 tiktoken 编码全在事件循环上（2000 条窗口实测单次 build 350ms）；改为逐消息计数 + 运行总和，语义等价（工具对不拆散、窗口入预算）。回归测试：list 前缀不再遮蔽 dict、纯 list 行为不变；split_history 等价性断言（预算内/无孤立请求/总数守恒）。

- **MCP reload 先重连后摘旧**（低）：`POST /mcp/{name}/reload` 原先先 `unregister` 全部旧工具再 `refresh`——远端暂时不可达时异常直接落 500，且该服务器的工具在重连成功前从注册表**全部消失**（schema 不可见、在途 run 的引用失效）。现在重连成功后才摘旧换新，失败时注册表原样、异常交由路由映射。回归测试：`command=false` 的必败连接下 reload 抛错后旧工具仍在注册表。

- **前端低项批**（低，一并提交；vitest 58→61）：①`EvalsView` 的 localStorage 形状校验被 `results ?? []` 架空——缺失/null 放行、元素缺 `scores/case_id` 渲染期 TypeError → ErrorBoundary 且"重试"再崩；现在校验元素形状，损坏即清存储。②`RunsView` 的 open 不比对 `activeIdRef`——慢响应晚到把面板回跳旧选中（期间批准/取消按钮作用于错误 run）。③api.ts SSE 解析四处规范偏差：仅按 `\n\n` 分帧（CRLF 流整条零事件）、不认无空格 `data:`、`type` 缺失时回退读已解包 payload 得 undefined、JSON.parse 在 runId 登记前抛（首帧损坏即无法续播）——分帧改 `\r?\n\r?\n`、progress 先登记、畸形帧跳过、type 三级回退。④422 恒显 "request validation failed"——错误信息附前两条校验明细。⑤storage 读写无 try/catch（禁 Cookie/沙箱 iframe 首帧 SecurityError 白屏）——`readApiKey`/`rememberKey` 初始化/`saveKey` 全部防御。⑥markdown 消毒仅禁 img/form/style——`<video src|poster>`/`<audio>`/`<source>`/`<track>`/`<picture>`/`<input type=image>`/`<svg><image href>`/`<table background>` 原样放行（生产靠 CSP 兜底，Vite dev/无 CSP 托管无纵深）；扩 FORBID_TAGS/FORBID_ATTR。⑦缓存命中/护栏拒绝的回答只有 `message.completed.content`——直播期气泡一直空白要等流结束回读；新增 `completeDelta`（仅在本 run 尚无已流出回答时补全，防正常流重复）。⑧`renameSession` 的 fire-and-forget `refreshSessions()` 无 catch。回归测试：markdown 外连向量断言（evil.example 零残留）、completeDelta 三态；RunsView/EvalsView/api.ts 为代码级修复（行为口径与第六轮审查实测一致），组件级由既有 61 用例守住回归面。

- **两处旧契约测试随修复迁移**（随第六轮批次）：①round2 `test_jail_bootstrap_uses_unique_temp_dir` 钉住"bootstrap 内 mktemp 唯一化"——低项修复把监狱目录创建移到父进程 mkdtemp（命名空间内创建的目录 pivot 后清不掉），唯一性不变、清理由父进程负责；②round5 `test_fallback_models_receive_metrics` 钉住"fallback 自持 metrics"——低项修复改裸 provider（单次尝试约定），metrics 由外层 ResilientLLM 对所有位置统一记录（/metrics 可见性不变）。

#### 2026-12-01 设计风险批次（第五轮 list.md「设计层面的风险」落地）

> 第五轮 list.md「设计层面的风险」落地：定价快照补型号 + 召回块降信任位（6a69ff7）、审批人与发起人分离 opt-in（6b2194b）、must_cite 收紧（06ae34d）、update_run 原子条件 UPDATE 与终态事件投递收口（c9652e5）。修复后基线：**395 用例全绿**（19 个测试文件）、ruff 全绿、前端 vitest **54 用例** + eslint + build 全绿、`make coverage` 禁网端到端通过（89.6% ≥ 78）。知识库按属主访问控制、记忆投毒防护、检索相关性阈值仍是建议项（见 list.md）。

- **定价快照补 GLM-5.3-Flash 官方刊例**（在线验证实证缺口的修复）：`lookup_pricing("glm-5.3-flash")` 原先 None——`run.usage.cost` 恒 0、`max_cost_per_run` 成本预算对该型号不触发（第一轮高-6 的流式计价接线对未收录型号空转）。现按官方 USD 刊例入库 `$0.15 in / $0.03 cached / $0.50 out`（docs.bigmodel.cn，2026-12-01 查证；人民币口径 0.8 / 0.23 / 2.8 元每百万 tokens）。`glm-4.5-flash` 在官方价格页已无条目，不编造、不入库。回归测试：定价命中 + 计价数学（含缓存分账）+ 前缀匹配；真实模型复验 `usage.cost = $0.000202 > 0`。

- **知识库/记忆召回块降信任位：SYSTEM → USER + "数据非指令"围栏**（安全）：召回内容原先以 SYSTEM 角色注入——检索到的 KB 文档或被投毒的记忆条目以模型最高信任位进入对话，一篇带指令的知识库文档即对所有 `use_knowledge` 代理构成提示注入（list.md 设计风险 R1/R2 的核心通道）。现在 `ContextBuilder` 把 memory/knowledge 块渲染为 USER 消息并加 `<<参考资料·数据非指令>>…<<参考资料结束>>` 围栏（记号刻意避开 `【x】` 形态——离线 DemoLLM 用 `r"【(\w+)】"` 识别专家报告块，同款记号会被误认，实测回归后更换）；SYSTEM 只保留不可被数据篡改的平台提示。plan_execute 步骤摘要与 supervisor 专家报告走同一通道，语义兼容。测试更新：builder/内核断言改 USER 位语义，全量 390 用例回绿。残余如实声明：KB 仍全局共享（无按属主 ACL），写入侧 `kb:write` 把守；围栏降低注入权威但无法根治文档内指令的语义欺骗。
- **审批人与发起人分离（opt-in）**：`approval:decide` 与危险工具执行权限默认同属 editor——单操作者部署是刻意的 HITL 模型，多租户下"发起人自己批准自己的退款"是越权面。新增 `MYAGENT_AGENT__APPROVAL_REQUIRE_DIFFERENT_SUBJECT`（默认 false 保持现行为）：开启后审批端点拒绝与 run 发起人相同 subject 的审批（403 permission_denied）。回归测试：开启后发起人审批 403、他人审批通过、默认关闭行为不变。
- **评测 must_cite 断言收紧**：原先只要求输出含任意 `[n]` 标记且存在引用——回答可以引用幻觉来源（`[7]` 而引用只有 2 条）照样通过。现在要求全部标记编号落在实际引用范围内。回归测试：越界标记判失败、合法标记通过。
- **`update_run` 改单语句条件 UPDATE——已删 run 不复活；终态事件不再因 DB 写失败而扣发**（中-11 回归追加）：中-11 初版用"SELECT 存在检查 + `session.merge`"两步，与 `delete_session` 的 DELETE 并发交错时（SELECT 读到存在、merge 落在删除之后）已删行照样被 UPSERT 回库——round-5 测试全文件跑高概率复现（单跑稳定，所以此前被判为"偶发"）。现在改为 `UPDATE … WHERE id=?` 单语句：行不存在则 rowcount=0 直接跳过（事件一并不写），复活窗口从根上消除。**修复过程自述**：条件 UPDATE 的第一版用 `getattr` 遍历全部列取值，把 `_run_to_row` 从不赋值的 `trace_json`（NOT NULL、靠 INSERT 默认值）写成 None——`IntegrityError: NOT NULL constraint failed: runs.trace_json`；而终态写入抛错时 `_fail_run` 的重写同样抛错、两次都没 `flush`，SSE 订阅者收不到终态帧只能等满 600s 空闲超时（表现为 test_api 每个 SSE 用例各挂 10 分钟，被 `timeout -k` + faulthandler 栈转储定位）。现按 merge 语义只写实例上实际设置的列；`_persist_terminal` 改为"DB 写失败也照样投递终态事件"——状态落库失败是存储故障，终态帧不依赖 DB，订阅者据此收场，残留 running 行由启动收口兜底。回归测试：`trace_json` 默认值保持 + 已删 run 的 `update_run` 不复活不抛错；round-5 文件连跑 5 轮全绿（此前偶发的两个测试随之稳定）。

#### 2026-12-01 真实模型在线验证（v0.3.0 tag 后，GLM glm-5.3-flash）

- **评测报告的 metric_failures 不再误计 judge 条目**（在线验证实测发现）：`aggregate` 用 `entry.get("pass")` 统计确定性断言失败——llm_judge 条目是 `{"score", "rationale"}`（是否通过由 runner 按阈值联动 result.passed），没有 "pass" 键，恒被计为失败：在线实测 5 用例 judge 0.7~0.9 全达标，`metric_failures` 却显示 `llm_judge: 5`。现在只统计带 "pass" 键且为 False 的条目。回归测试：达标 judge 不进失败计数、未达标 judge 同样不计（passed 联动才是其判定通道）。

### Changed

- **评测数据集两用例健壮性修正**（在线验证实测发现）：①`order-status` 的 `expected_contains: ["已发货"]`——模型回答"已经发货啦～"事实正确但不含连续子串，放宽为词根"发货"（断言强度不减：答对必含）；②`refund-needs-approval` 的查询不带确认语义时，模型按 persona 要求停下来请用户确认而不发起退款调用（judge 0.9 的正确谨慎行为，11-29 首跑时它选择了直接发起——属单次波动）——查询补"商品和金额我已确认无误，直接办理"，实测停车触发稳定（approval 断言命中、预期终态 waiting_approval）。两用例重放均 PASS。

### Docs

- **0.3.0 真实模型在线验证记录**（GLM glm-5.3-flash / coding 端点，数据全部写入临时目录、仓库运行态零改动）：①ReAct 工具链路 PASS（get_order、流式回答、routed_model 如实、token 计数正常）；②退款审批全链路 PASS（真实发起 → 停车 `pending=process_refund` 执行前零执行 → 批准 → 恰好执行一次 → completed，第五轮高-1 修复后的恢复路径在真实模型下工作正常）；③Supervisor 多智能体 PASS（两轮 handoff 交 customer_service，get_order + create_ticket 真实调用，8 步完成）；④KB 入库 + 引用问答 PASS（PDF 入库、混合检索、页码引用、[n] 标注）；⑤customer_service 数据集评测首跑 3/5 → 数据集修正后 **4/5（80%）**，唯一失败为模型"先请确认再退款"的行为波动（重放实证修正后查询可稳定停车）+ judge 单次未出分，非平台缺陷。**已知边界实证**：定价快照未收录 `glm-5.3-flash`/`glm-4.5-flash` → `run.usage.cost` 恒 0、`max_cost_per_run` 成本预算对该型号不触发（token 计数与步数预算正常；技术债备忘"定价快照会过期"的实证，可用 `MYAGENT_MODELS.pricing` 覆盖）；`.env` 弱凭据 + 非回环监听的配置期告警实测正确触发。验证脚本在 /tmp（`online_verify/v1`–`v5`），全程未打印密钥。

## [0.3.0] - 2026-12-01

### Security

#### 2026-11-30 全库核对批次·第一批（32 项全部修复，对应 todo.md「全库核对」节；基线 222→252 用例，覆盖率 86.1%）

- 部署默认值收口（高-4）：`.env.example` 的固定 admin key 示例改为注释并给出强随机指引——照抄示例即得"读过仓库的人都是 admin"的凭据；compose 端口映射改 `127.0.0.1:8000:8000`（README/注释一直声称回环，映射却绑全部网卡）；弱凭据 + 非回环监听的告警补两个盲区——`--host 0.0.0.0` 命令行覆盖（Settings.host 不感知 CLI 参数，Dockerfile 恰用此路径）与固定弱 key `change-me-admin-key`（原仅匹配 `dev-` 前缀），`Settings.weak_admin_key_names(host)` 供配置期与 CLI 生效地址两处复查。
- **沙箱文件系统监狱**（高-2，原"进程级隔离"实为宿主文件全可读——实测沙箱代码可读仓库 `.env`、任意宿主路径并以 uid=0 列出全盘）：`python_execute` 默认经 `unshare -r -n -m -p -f` 运行在四重命名空间里，bootstrap 以 tmpfs 为根建立监狱——只读绑定 /usr /lib /lib64 /bin /etc，venv 与工作区按原绝对路径镜像（chroot 后路径不变，numpy/pandas/matplotlib 正常可用），宿主其余路径（`.env`、数据库、其他目录）**彻底不可见**，独立 pidns 连宿主进程列表一并隐藏（子侧 setsid 孤儿清理依赖监狱内 /proc，不受影响）。自检失败按 auto 降级为仅网络隔离并告警、on 报错、off 关闭（`MYAGENT_TOOLS__SANDBOX_ISOLATE_FS`）。配套修复：pidns 的 1 号进程不投递无 handler 信号——SIGXCPU 软限制原先静默失效，子进程现显式安装 handler（exit 99），检测兼容直接信号/128+N/handler 三种死亡形态。回归测试：监狱内宿主敏感文件不可见 + 工作区可读写 + numpy 可用 + 根目录无宿主系统目录；off 模式对照（宿主文件可读）。已知残余：世界可读的系统配置（/etc 下）与只读绑定的系统目录仍可见——命名空间级不是 hypervisor 级，强对抗仍需容器/gVisor。
- HTTP 外围收口与 MCP 风险默认值（中-23）：CORS 通配 origins 不再同时允许凭据（实测任意 Origin 被反射且带 `ACAC=true` 的经典误配；本平台凭据走请求头，显式 origin 列表才启用 `allow_credentials`）；CSP 补 `frame-ancestors 'self'`（防点击劫持，原缺失）；`/health` 不再暴露 agent/tool/MCP 拓扑（公开的健康检查不该是探测面，拓扑走需认证端点）；MCP 无注解/无有效 hint 的远端工具风险默认 WRITE→**DANGEROUS**（默认审批策略只拦 dangerous 级，原默认等于无注解远端工具免审批执行）。回归测试：/health 无拓扑字段、注解映射断言收紧。
- 低优先级收口第二批（低-5/6/7/8）：README 的 JWT 表述如实化——"启用 JWT 登录"改为"启用 JWT **校验**（接受外部签发的 Bearer token，平台无签发端点）"；`MYAGENT_ENVIRONMENT` 补进 README 配置速查（production 护栏此前对没读到该变量的部署整体失效）；production 启动校验补 JWT secret 强度（<16 字符拒绝）；`HF_ENDPOINT` 默认值在嵌入模型加载完成后恢复——进程内后续 HuggingFace 下载不再被永久导向第三方镜像；HTTP 工具在每次响应后校验实际对端 IP 归属（check_host 与连接之间的 DNS rebinding 窗口收窄，命中私网即中止）。

### Fixed

> 第五轮核对（先读文档 → 实测基线 → 核心链路逐行读码 → 每条指控脚本亲手复现 / 真实服务黑盒验证）发现 高 3 / 中 11 / 低 14 项 + 死代码一批 + 文档漂移一批，当日全部修复，每项一笔提交（代码 + 回归测试 + 本 CHANGELOG 条目同笔，共 30 笔 + 低-8 追加 1 笔）；清单、证据与逐条修复 hash 见 **list.md**。修复后基线：**390 用例全绿**（361 + 第五轮回归 28）、ruff 全绿、前端 vitest **54 用例** + eslint + build 全绿、`make coverage` 禁网端到端通过（89.5% ≥ 78）。

#### 2026-12-01 全库核对第五轮（对应 list.md「第五轮」，条目编号即其 高/中/低-N）

- **审批恢复只放行本次人工批准的调用**（高-1）：`_execute_resumed` 原先把历史**全部** tool_call id 一并放进 `ctx.approved`，而审批门只按 `call.id not in ctx.approved` 判定——tool_call id 由兼容层/解析器生成的部署（弱模型、本地推理端点；本项目 DemoLLM 修复前每轮都从 `call_0_0` 起号）在停车→批准之后，模型下一轮复用旧 id 即可让**新的**危险调用免审批执行（离线复现：1 次审批、`process_refund` 执行 2 次、run completed、`approval.required` 只有 1 条；id 每轮唯一的对照桩则正确二次停车）。现在恢复后的 ctx 不预放行任何历史 id：已执行的调用本就带结果、循环不会重跑；模型复用旧 id 重发时按未审批停车（deny 后同 id 重发原先也会被静默执行，一并堵住）。回归测试：id 复用桩下批准后必须二次停车、真实执行恰好一次。
- **工具参数不是合法 JSON 时回传模型自纠错，而不是整个 run 失败**（高-2）：`registry.invoke` 对 `raw_arguments` 解析失败原先 `raise ValueError`——不在 except 元组（LookupError/ToolPermissionDeniedError/TimeoutError）里，穿透 `run_tools` 的控制流上抛让 run 直接 failed：`max_tokens` 截断参数（`finish_reason=length`）或弱模型吐非法 JSON 时模型零自纠错机会（离线复现：模型只被调用 1 次、0 条 tool.result），README「失败回传模型自纠错」与 invoke docstring 对该分支不成立。现在模型模式返回 failed 结果并附修正指引（"re-emit the complete call with a single valid JSON object"），模型可修正参数重发；strict（人工直调）仍抛 `ToolError`。回归测试：截断参数轮 → 自纠错轮 → 最终回答轮，首个 tool.result success=False 且含 JSON 指引。
- **子代理配置错误三处快速失败，不再留下挂起流与孤儿 run**（高-3）：①`start_run` 的子代理解析原先在 `create_run` 与用户消息落库**之后**——supervisor spec 引用不存在的子代理名（如热加载了坏 `agents.yaml`）时 KeyError 让后台任务无声死亡，留下永久 `running` 的孤儿 run（真实服务实测：`/chat` 200 开流后只有 keepalive，`cancel` 返回 false，连发 3 条后会话 429 且无 API 可救）；现在解析前置到任何持久化之前，配置错误抛 ValueError、不落 run 行也不落用户消息。②`POST /api/v1/chat` 入口补子代理引用预检——配置错误的 agent 统一 422 `invalid_input`（含未知子代理清单），不开流、不留 run（与三高-5 的 agent 名预检同口径）。③`AgentRegistry.apply_assets` 热加载时校验 `subagents` 引用：含未知名字的覆盖被拒绝并告警（保留旧值），静默注入会让该 agent 每次对话挂起的配置不再可能经热加载进入。回归测试：坏 spec 的 start_run 不留孤儿行/用户消息；refresh-assets 拒绝未知子代理并告警。
- **停车/取消窗口全量兜底：普通异常终态化、二次取消不打断终态写入**（中-1）：两处停车写入窗口（首轮 `_execute` 与恢复 `_execute_resumed`）原先只接 `CancelledError`——`_persist_session`/`update_run` 抛普通异常（SQLite database is locked、PG 断连、磁盘满）会穿出任务，DB 永远停在 `running`、无任务、`request_cancel` 恒 False（SQLite 仓储实测复现）；四个取消处理器自身的 await 也没有兜底——第二次 cancel（用户连点）命中第一次的慢 `update_run` 时任务带异常击落，DB 同样楔在 running。现在：停车窗口补 `except Exception → _fail_run`（run 终态化 failed）；终态写入统一走 `_persist_terminal_guarded`——`asyncio.shield` 让 update_run/flush 在取消信号下继续跑、协程吞掉后续 cancel 重入等待直至写入完成；恢复路径的普通异常失败块同步收敛到 `_fail_run`。实测口径：停车窗口 DB 写失败 → run=failed（error 含 database is locked）、槽释放；二次取消 → run=cancelled、finished_at 落库、再取消返回 False。
- **BM25 索引并发首建与重复 add 收口**（中-2）：`_ensure_index`/`_ensure_all_index` 对同一 KB 无互斥——重启后首批检索并发到达时 N 个协程各自全量 `add` 同一批块（离线实测：6 篇文档 3 并发首建，df 6→18、26 个词项中 20 个 IDF 转负、查询「XX3000 退货 运费」词法腿命中 0，单建为 6）；`_index_new_chunks` 的"查 already_kb → ensure → 增量 add"三步同样无锁，与并发首建交错时新块被 add 两次。第四轮中-12 的锁只防了 RuntimeError，没防重复构建。现在：per-KB `asyncio.Lock`（含全库合并视图），构建与增量维护同锁串行；`BM25Index.add` 对已存在 id 幂等（先 remove 再 add，df 不再累加）——重复构建/重入库路径从根上免疫。回归测试：3 并发首建后 df 与单建精确一致、词法腿 6/6 命中；同 id 重复 add 后 df 不变。
- **审计读取按属主收窄**（中-3）：`GET /audit` 只要 `audit:read`（默认 editor 持有）而 `list_audit` 无 actor 过滤——审计行含 run_id/session_id/工具与参数，editor 互见与会话属主私有（can_access_session）的隔离口径矛盾（真实服务实测：editor bob 读到 editor alice 的全部 9 条审计，同一 bob 访问 alice 的 run/session 却是 404/403）。现在 `list_audit` 增 `actor` 参数，非 admin 按调用者 subject 收窄，admin（`*` 通配）保留全平台视角。回归测试：两个 editor 各自只见自己的行、admin 全平台可见。
- **http_request 跨源重定向剥离敏感头**（中-4）：手工逐跳跟随重定向时 `request_headers` 每跳复用、跨源也不剥离——模型/用户配置的 `Authorization`/`Cookie`/`Proxy-Authorization` 被原样转发给跳转目标（本机靶机实测：A 源 302 → B 源，B 收到完整 `Authorization: Bearer sk-live-…`；httpx 原生 `follow_redirects` 会剥，手工跟随必须自己剥）。现在每跳计算源（scheme+host+port），跨源剥离三个敏感头、同源保留。回归测试：跨源 302 后目标侧无 Authorization/Cookie、普通自定义头照常转发。
- **run 收尾不再回滚 run 期间的改名/归档**（中-5）：`save_session` 写回 `title/archived/agent`，而这些字段取自 run 启动时的会话快照——run 进行中 `PATCH /sessions`（改名/归档）成功后，run 收尾的 `_persist_session` 用陈旧快照原样写回（SQLite 仓储实测：改名+归档成功 → run 结束后标题回空、`archived` 翻回 False）。现在 `_persist_session` 合并消息后以库内现行为准收养这三个元数据字段（内存版 store 的 fresh 即本对象，赋值为 no-op，行为不变）。回归测试：run 进行中 rename+archive，收尾后元数据保持、消息合并不受影响。
- **supervisor 不再把预算超限当"单专家失败"**（中-6）：fanout 的 `run_one` 用 `except Exception` 兜底，`LLMBudgetExceededError` 被吞成"（xx 执行失败）"错误报告——`_integrate` 接着再调一次模型、run 以 completed 收场（实测 max_steps=1 的双专家 fanout：steps=2 已超预算、模型被调 3 次、status=completed、error=None），README「预算（步数/成本/墙钟）硬约束」对 supervisor 路径失效；墙钟超限同理。现在预算/取消类异常从 `run_one` 原样上抛终态化，`_integrate` 开头补 `budget.check()`——预算耗尽不得再调模型。回归测试：max_steps=1 的 fanout run 以 failed 收场（error 含 budget）、无整合调用。
- **空标题入库生成唯一标题，不再静默替换**（中-7）：`ingest_text` 对空标题回退固定字面量「未命名文档」，叠加 `replace_existing` 默认 True 的"同库同标题视为更新"——控制台粘贴文本不填标题时，第二次入库把第一次**静默删除**（实测两段不同内容只剩一篇「未命名文档」，第一份永久丢失；KBView 还主动传 `pasteTitle || "未命名文档"` 把该路径变成默认行为）。现在后端对空标题生成 `未命名文档-<时间戳>-<短随机>` 唯一标题，前端不再代填固定字面量。回归测试：两次空标题入库 → 两篇文档共存、标题唯一、两份内容各自可召回。
- **MemoryStore 并发写串行化 + WAL**（中-8）：`MemoryStore` 共享 `sqlite3` 连接（`check_same_thread=False`）且 `upsert/delete/bump_hits` 经 `to_thread` 并发进入，无写锁、journal_mode 仍为 `delete`——execute 与 commit 两步互相收掉对方的事务（实测 8 线程一轮 17 次 `cannot commit - no transaction is active` / `cannot start a transaction within a transaction`，丢 42/2400 行；生产路径外层是 `contextlib.suppress(Exception)`，失败完全静默）。knowledge.db 的同款修复（全库核对二 中-14）当时漏掉了 memory.db。现在与 `VectorStore` 同款：`_write_lock` 串行化全部写方法 + `journal_mode=WAL` + `busy_timeout=5000`。回归测试：8 线程 × 40 次 upsert+bump 零异常、320/320 行、hits 全部为 1。
- **测试离线纪律堵住环境变量缺口**（中-9）：`config._KEY_FALLBACKS` 会在 Settings 校验期捡起 shell 导出的 `OPENAI_API_KEY`/`DASHSCOPE_API_KEY` 等厂商 key——`tests/conftest.py` 原先只在 `settings` 夹具里删 5 个变量（漏 `DASHSCOPE_API_KEY`），且 test_platform / test_evals_adapter / test_api 等自行构造 `Settings(_env_file=None)` 的用例完全不受保护（实测：导出两个假 key + `MYAGENT_TEST_NET_BLOCK=1` 后跑 `test_platform.py`，首个相关用例即 `LLMError: Connection error.` 失败——测试真的发起了外联；无禁网开关的 `make test` 在常见开发机上会真调厂商端点，key 有效时烧真实额度，违反黄金法则 1）。现在 conftest 增 autouse 夹具清空 `_KEY_FALLBACKS` 的全部变量，任何路径构造出的 Settings 都离线。回归测试：子进程导出假 key + 禁网重跑真实用例，修复后照常通过。
- **`extra_body` 厂商参数真正进入请求体**（中-10）：`openai_compat._request_kwargs` 原先 `kwargs.update(merged.extra_body)` 把它摊到 SDK `create()` 调用的顶层——openai SDK 签名不接受未知关键字（已核签名无 VAR_KEYWORD），GLM `thinking: {...}` 等厂商专属参数直接 `LLMError: AsyncCompletions.create() got an unexpected keyword argument 'thinking'`（实测），配置里这一档形同虚设。现在走 SDK 的 `extra_body` 参数（语义即并入请求体顶层，厂商文档要的形状）。回归测试：mock 传输捕获请求体，`thinking` 键出现在顶层且流式解析正常。
- **删会话先取消在途 run，已删行不再被写回**（中-11）：`DELETE /sessions` 原先直接删行——在途 run 继续调模型、执行带副作用的工具，收尾 `update_run` 的 `session.merge` 把已删的 run 行连同事件原样 INSERT 回库（SQLite 仓储实测：删除后 run 照常 completed，库里留下悬挂 run 行）。现在 `runner.delete_session` 先取消该会话全部非终态 run（锁外做——`_cancel_parked` 自身要拿会话锁，锁内调用会死锁），仓储 `update_run` 对已不存在的 run 跳过写入兜底并发窗口。回归测试：删会话后 runs 表 0 行、`get_run` 为 None、任务以 cancelled 收场。

#### 2026-12-01 全库核对第五轮·低优先级

- **`POST /sessions` 未知 agent 返回 422**（低-1）：路由不预检 agent 名，`runner.create_session` 的 KeyError 落成 500 internal_error（真实服务实测）——用户输入错误当内部错误，与 /chat 的同类修复（三高-5）口径不一致。现在入口预检，422 信封含可用清单。
- **被拒的手动直调落审计**（低-2）：`registry.invoke` strict 模式在权限拒绝/超时/未知工具时**先抛错**，而路由的审计调用在其后——安全上最该留痕的失败尝试（viewer 尝试直调 dangerous 工具）恰恰没有任何记录（实测 403 后审计 0 行）。现在 try/except 包裹，被拒落 `outcome=denied`、其他失败落 `error`，参数仍走仓储侧脱敏。回归测试：viewer 直调 `process_refund` 403 后审计恰好 1 行（actor/outcome 正确）。
- **带国家码前缀的手机号脱敏**（低-3）：`redact.py` 的手机号正则 `(?<!\d)(1[3-9]\d)…` 对 `+86`/`0086`/`86` 前缀整串漏网（实测 8/8 样本明文落库；13 位的 `8613812345678` 还可能碰巧过 Luhn 被错当卡号整段遮蔽），分组分隔的 `+86 138 1234 5678` 同样落到卡号正则被遮成 `+***-****-****-****`。现在前缀可选分组保留原样、号码段容许空格/连字符分隔，脱敏为 `+86 138****5678`；非 1[3-9] 段与更长数字串不受影响。回归测试：四种前缀形态正确遮蔽、无关数字串不变。
- **多智能体直播流按 agent 分段**（低-4）：子代理与主管共用同一条 SSE 流，`ChatView` 原先把所有 `message.delta` 拼进最后一个 assistant 气泡——黑盒实测事件序列 `delta(customer_service) → completed → delta(supervisor) → completed`，流式期间子代理中间回答与主管整合答案连成一整段、两次 message.completed 挂在同一气泡。现在 api.ts 把 AgentEvent 顶层的 `agent` 字段透传给 onEvent（直播与 after_seq 重放两条路径都补），新增纯函数 `appendDelta`（lib/chatStream.ts）按 agent 分段成独立气泡——同一 agent 合并、换 agent 换气泡、工具卡后新起、agent 未标注沿用原合并行为。回归测试：vitest 5 例（合并/分段/工具卡后新起/未标注兼容/reasoning 通道），前端 49→54 用例。
- **护栏 warn 模式与自定义规则可配置**（低-5）：`state.py` 固定 `Guardrail()` 默认构造——README 写「正则规则 + warn/block 两种模式」而 warn 从不可达，注入正则固定 5 条硬编码（对"讨论注入攻击"的正常提问误伤且无法放宽），自定义阻断规则无入口。现在 `AgentSettings` 新增 `guardrail_injection_action`（block/warn，默认 block 行为不变）、`guardrail_injection_patterns`（None=内置默认）、`guardrail_blocked_patterns`（`[{"name","pattern"}]`）并接线装配。回归测试：warn 放行注入并标注规则、自定义阻断规则命中。
- **422 明细截断回显**（低-6）：`RequestValidationError` 处理器把 pydantic `exc.errors()` 原样放进 `details`——24001 字符的非法 content 被完整反射回响应体（实测 details 回显 24155 字符；第四轮只在 `EvalDataset.load` 一处截了 200 字，请求校验这条路径没管）。现在超长字符串 input 统一截到 200 字符并附截断标记。回归测试：超长非法输入的 422 details 总长 <2000 字符、含截断标记。
- **复杂度路由拿到用户文本**（低-7）：循环构造 `RouteHint` 时不传 `text`，而 `routing.policy=complexity` 的 `reasoning_keywords` 只对 `hint.text` 匹配（`router.complexity_tier:205`）——该策略的推理关键词信号在真实循环里永不生效，只剩输入长度与历史轮数两个维度。现在 `_route` 把最后一条用户消息填进 `hint.text`。回归测试：捕获路由的桩断言 `hint.text == 用户消息`。
- **覆盖率门禁在 CI 真正执行**（低-8）：CI 的 test 作业名叫 "Offline tests + coverage" 却只跑 `make test-offline`（无 `--cov`）——pyproject 的 `fail_under=78` 从未在 CI 生效，删测试/跳测试导致的覆盖率回退在 CI 不可见。现在 CI 改跑 `make coverage`，Makefile 的 coverage 目标补 `MYAGENT_TEST_NET_BLOCK=1`（与 test-offline 同口径禁网）。追加：门禁接入后暴露 test_api 的知识链路依赖真实 fastembed 权重（缓存目录在 tmp data_dir，禁网冷缓存加载即 EmbeddingError 503、有网时静默联网下载）——按黄金法则换 FakeEmbedder，`make coverage` 离线端到端通过（本机 89.5% ≥ 78）。回归测试：配置一致性断言 + test_api 全量在 `MYAGENT_TEST_NET_BLOCK=1` 下通过。
- **上下文溢出误判收窄**（低-9）：`_CONTEXT_OVERFLOW_MARKERS` 含裸词 `"max_tokens"`——OpenAI 推理模型对 `max_tokens` 参数的 400 报错（"Use 'max_completion_tokens' instead of 'max_tokens'"）也含该词，被误分类为 `llm_context_length_exceeded`，调用方按"该压缩了"走无意义的重试。改用 vLLM 措辞 `"maximum model length"` 精确匹配，其余标记不变。回归测试：max_tokens 参数报错 → 普通 `llm_error`；真实溢出措辞 → 溢出分类。
- **fallback 模型接线 metrics/on_event**（低-10）：`build_llm` 的降级链递归不传 metrics——fallback 的调用在 `/metrics` 不可见（LLM 延迟/Token/成本指标漏统计）、熔断事件无人订阅。现在递归透传。回归测试：真实降级链构造后 `fallbacks[0].metrics` 为装配方传入的实例（修复前 None）。
- **热加载后应答缓存同批失效**（低-11）：`POST /agents/refresh-assets` 只刷新 persona——应答缓存键只含 subject+agent+query，TTL 窗口（默认 1h）内继续回放旧 persona 生成的回答，热加载对已问过的问题不生效。现在 refresh 成功后调用 `cache.invalidate()` 清空两级缓存。回归测试：预置缓存条目 → refresh-assets → stats entries==0。
- **审计/run_events 默认周期清理**（低-12）：`audit.purge_interval_hours` 原默认 None = 只在显式配置或手动触发时清理，默认部署的审计与运行事件无限增长且无任何提醒。默认改为 24h（lifespan 周期任务），显式设 0/None 关闭。回归测试：默认值断言 + 0 关闭路径。
- **纠正轮带上模型上一轮原文**（低-13）：`_make_plan` / `_decide` 的纠正消息原先只追加一条 user 纠正（"上面的输出不是合法的计划 JSON…"）——消息序列里根本没有"上面的输出"，弱模型无从对照修正，纠正轮退化为重复提问。现在先追加 `assistant` 消息携带上一轮原文，再追加纠正指令。回归测试：plan_execute 与 supervisor 两条路径的第二次调用消息序列都包含上一轮原文。
#### 文档对齐（第五轮）

- vitest 基线数字 48 → 54（README/AGENTS/todo.md；此前两轮已经漂移过一次 43→48，本轮随新增分段测试一并校正并补齐本轮前的 49 差值）；`pyproject.toml` 覆盖率注释的本机口径 84% → 89.0%（与 README 一致）；`context_engineering.py` 模块 docstring 的"cheap heuristic"表述更新为实际实现（tiktoken BPE 优先、启发式保守兜底）；AGENTS.md 的 agents.yaml"热加载"补注为手动触发（改文件后调 `POST /api/v1/agents/refresh-assets`，无文件监听）。

#### 死代码/死配置清理与离线 LLM 命名

- **死代码与死配置清点（第五轮）**：删除全仓零调用方——`builtin.check_host`（生产入口已是 `_resolve_pinned`，两个测试改打 `_resolve_pinned` 保持原断言语义）、`ToolRegistry.listener`/`ToolCallListener`（生产审计经 runner._attach_audit 订阅 TOOL_RESULT 落库，listener 无任何传参方，配套测试一并移除）、`AppServices.context_builder()`、`EmbeddingSettings.dim`（注释自认"预留"，零消费）。`_demo_llm` 的懒创建实例同步如实报 `demo-rules`（原先 `model=spec.model`——与两轮修过的"离线谎报 glm-4-flash"同源，只是这条路径不进事件流）。
- **KnowledgeService 补 aclose**（低-14）：`shutdown → AppServices.aclose` 对 knowledge `getattr(..., "aclose")` 拿到 None——SQLite 向量库连接永不显式关闭（句柄拖到进程退出；Qdrant 客户端同样不释放）。现在补 `aclose()`（store.close 离载调用）。回归测试：aclose 后 store 操作抛 ProgrammingError（连接已关）。

#### 2026-11-30 全库核对批次·第四轮

- **SSE 实时事件 payload 归一化（README 截图实测发现的真实缺陷，第四轮补遗）**：`streamChat` 的 SSE `data:` 帧是完整 AgentEvent dump（真实载荷嵌在 `.data` 里），而 api.ts 把整个事件当 payload 透传给 `onEvent`——对话页**实时**工具卡与审批卡全部显示 "undefined"（`data.tool` 取不到）；`after_seq` 重放路径却直接返回 `event.data`，两条路径不一致、重放好的实时坏的，第四轮审查漏网（测试帧用的是扁平形状，未对齐服务端真实形状）。现归一化为内层 payload（带 `type`+`data` 外壳时解包），测试帧改用服务端真实形状并补回归用例。vitest 48→49。（对应 todo.md「全库核对第四轮」节，条目编号即其 高/中/低-N；杂项-34 为小项合并；修复状态与逐条 hash 见该节头部）

> 第四轮核对（文档→代码逐项核对 + 5 路独立审查 + 离线黑盒复现）发现 33 项缺陷（高 4 / 中 14 / 低 15）+ 杂项一批，当日全部修复，共 20 笔提交（同一文件簇相邻项合并提交，代码+回归测试+CHANGELOG 同笔）。修复后基线：**361 用例全绿**（329 + 回归 32）、ruff 全绿、前端 vitest **48 用例** + eslint + build 全绿、覆盖率 **89.0%**；README/AGENTS 基线数字同步。前三轮 87 项修复经 5 路代理逐项抽查确认真实落地、未发现回归。

- **SSRF「钉住解析」改为校验与钉住同源**（高-1）：`http_request` 原先 `check_host` 校验解析#1 后，又**独立解析#2** 并直接把其首址钉进 TCP 连接——该地址从未过私网检查，TTL-0 DNS rebinding 可在两次解析之间切换应答（实测本地靶机收到完整请求；传输层取不到对端时响应体完整外泄），第二轮中-8「校验过的解析直接钉进 connect」的承诺失效。现在新增 `_resolve_pinned`：允许清单内主机返回 None 走系统解析，其余解析**一次**、校验全部地址、把同一份解析的首址钉进 connect；`check_host` 复用同一校验助手保持早退语义。回归测试：一跳恰好解析一次且钉住地址 == 通过校验解析的首址（修复前两次解析、钉住私网）；私网解析连接前拦截；公网解析 round-trip 正常；allowed 主机不解析。
- **评测集名路径穿越收口：`dataset` 只接受数据集名字符，422 明细不再回显文件内容**（高-2）：`POST /api/v1/evals/run` 把任意字符串经 `examples_dir / f"{dataset}.json"` 拼进路径，`resolve_asset` 对绝对路径直接放行、无包含性校验——持 `eval:run`（默认 editor 即有）可读宿主机任意可读 `.json`（`"../evil"`、`"/abs/path/evil"` 均实测命中），且文件顶层非 dict 时 pydantic 校验错误的 `input` 字段把**整个文件内容**经 422 `details` 原样回显，404/422/200 另构成存在性与格式预言机。现在 `EvalRunRequest.dataset` 加 `^[A-Za-z0-9_-]+$` 白名单（请求校验层即 422，不进入路径拼接），422 明细的 `input` 回显截断到 200 字符。修复落在端点输入边界而非 `resolve_asset` 内部：该函数另两个调用方是本地 CLI（操作者本就能读任意文件）与常量路径 `prompts/agents.yaml`，不跨信任边界，内部加包含性校验反而会破坏 CLI 传入任意路径数据集的合法用法。回归测试：穿越名/绝对路径/含分隔符名在模型层被拒；黑盒下穿越请求 422 且外部文件内容不出现在响应体、顶层非 dict 数据集 422 且哨兵不回显。
- **supervisor fanout 审批停车前先收敛兄弟子代理**（高-3）：`_run_fanout` 用裸 `asyncio.gather`——一个子代理抛 `ApprovalRequired` 时 gather 立即上抛使 run 停车，其余子任务按 asyncio 语义**不会被取消**：成为孤儿继续调模型、执行带副作用的工具（实测停车乃至取消后 +1.35s 兄弟工具执行完成、第二次 LLM 调用照常发生），且孤儿再次撞审批门时会以自己的快照**覆盖**停车 run 刚写入的恢复快照。改为 `asyncio.wait(FIRST_EXCEPTION)`：首个停车异常后先取消其余兄弟并等它们落地，再上抛；run 级取消命中等待段时同样收敛全部在途子任务；并发命中审批门的兄弟以首个停车者的快照为权威重写。回归测试：停车/取消后不得再有任何兄弟 LLM 调用（修复前孤儿消费第 4 轮）、快照 fanout 标记与转写完整；顺序无关的停车竞争构造（两个兄弟首轮分别为慢工具与退款）。
- **审批批准/拒绝的结果立即落会话**（高-4）：`decide_approval` 的 approve 路径把已执行的工具结果（deny 同款闭合消息）只追加进**内存** `state.messages`，会话持久化只发生在恢复 run 再次停车或成功收尾——恢复 run 在收尾前失败/被取消时历史留下悬空的 `assistant(tool_calls)` 请求，后续 run 的模型看到 sanitize 合成的 "(tool result unavailable)" 占位会**重新发起已执行的危险操作**（补遗-22 曾用真实 GLM 实证该机理导致二次退款；审计有 tool.invoke ok 而会话无结果）。现在 approve 成功、approve 执行异常（部分结果）、deny 三个分支都在返回前 `_persist_session`（失败不影响终态化语义）。回归测试：max_steps 停车 → 批准 → 恢复 run 预算失败后，退款结果消息按 call_id 在会话中；deny 同构。
- **`_persist_session` 的 scratchpad 改为基线感知按键合并**（中-5）：原实现用本 run 启动时的旧字典**整字典替换**库内现行——同会话并发 run 在停车 run 持久化恢复快照之后收尾时，快照被陈旧拷贝抹掉（实测：批准恢复后重新规划、以新 call id 二次请求同一退款、二次停车），「恢复续跑」语义（二高-5/三高-1）经并发窗口回归。现在以库内现行为基线按键合并，并给 `ConversationState` 增加 `scratchpad_baseline`（本 run 启动键集）区分两种「state 里没有」：基线里有（完成清理的 pop）→ 删除生效；基线里没有（陈旧拷贝未见过的并发写入）→ 保留库内值；citations 两级合并保留并发 run 各自的引用；state 自己写过的键仍覆盖。回归测试（`_persist_session` 直测 + DB 语义桩）：快照不被陈旧拷贝抹掉、citations 双方保留、显式 pop 不被合并复活、state 覆盖自己的键。
- **二次停车写入窗口补取消兜底，两处停车窗口全量覆盖**（中-6）：`_execute_resumed` 的二次停车持久化段整体位于 `except ApprovalRequired` 处理器内且无取消兜底——`except` 块内抛出的 CancelledError **不被同级处理器捕获**（Python 语义），取消命中 `_persist_session`/`update_run`/emit 任一 await 时任务带异常死亡，DB 永远停在 running（认领时 pending_call 已清、`request_cancel` 条件迁移不匹配返回 False，并发 slot 永久泄漏、3 次后整会话 429，实测复现）。首轮 `_execute` 的停车窗口原内层守卫也只盖 emit 段，`_persist_session`/首个 `update_run` 同样悬空。现在两处停车窗口整体纳入 `except asyncio.CancelledError` 兜底（按取消意图终态化），并补齐 `_clear_recovery_snapshots`（对齐三高-1 取消口径）。回归测试：慢 update_run 制造窗口，取消后 run 终态 cancelled、pending_call 清空、不再可取消。
- **fanout 停车快照携带前几轮累积的报告与 handoff**（中-7）：`_run_fanout` 停车快照的 `reports` 硬编码空表（对照顺序 handoff 路径传累积值）——第 1 轮顺序 handoff 已完成的专家报告与 handoff 记录在停车时全部丢弃（实测：恢复后的整合 prompt 只含本批专家报告），整合在缺失关键输入下作答；非 fanout 终止路径还会重复派发同一专家。现在 `_run_fanout` 接收调用方累积的 `reports`/`prior_handoffs`，停车快照按 `[前几轮累积, 本批]` 携带。回归测试：顺序 handoff 完成 → fanout 停车 → 快照含 kb_qa 报告与 handoff 记录、inflight.fanout 标记在位。
- **事件环形缓冲不再先于持久化截断**（中-8）：环形缓冲 keep=1000 在 run 的**首次持久化**（停车/终态 update_run）之前就从前端删事件——超长流式回答（1200 条 delta 实测）把开头的 agent.started/step.started/tool 事件挤出环，这些事件在任何存储里都不存在：`after_seq` 重放有永久缺口、评测 tool 计数与 OTel span 漏统计（DB 侧增量写只补内存里还存在的 seq，救不回已删的）。现在 runner 给每个 loop 挂缓冲 sink：订阅 emitter 同步记入缓冲、攒满 500 批量落库（sink 在 run 任务内联执行，与该任务的 update_run 天然串行，无状态覆盖竞态）；16 处 `run.events = list(loop.events.events)` 统一改为 `_collect_events`（环内+缓冲按 seq 合并），停车/终态时尾部一并落库。写放大可控（每 500 事件一次 update_run）。回归测试：1200+ delta 的两步 run 事件序列 1..N 完整连续、早期事件与 tool.result 在库。

- **`approval.required` 事件落库脱敏**（中-9）：停车事件携带待审批调用的**原始 arguments**，而 `update_run` 的脱敏白名单没有 approval.required——Bearer 凭证明文落 run_events（保留期默认 14 天）并进 DB 备份、经 `GET /runs/{id}/events` 回放可见（实测复现）；同一次停车的 tool.call 事件却是 `"Authorization": "***"`，两份持久化口径不一致，与「run_events 不带明文凭证」的自述契约（二低-19）直接矛盾。现在 approval.required 与 tool.call 同走 `redact_mapping` 键名脱敏。回归测试：带凭证参数的危险工具停车后，DB 读回的事件无明文凭证且两事件口径一致。

- **评测数据集非法 JSON 与未知 agent 统一 422**（中-10 + 低-28）：中-10——`EvalDataset.load` 的 `json.loads` 抛 `JSONDecodeError` 未映射，"文件存在但不是合法 JSON"的数据集实测 500 internal_error（3b8249d 只映射了 schema 非法的 ValidationError 半边），CLI eval 同样裸 traceback；现在 load 内统一映射 `InvalidInputError`（422 信封，schema 校验错误的回显改为截断的消息列表，不再携带 pydantic 的 input 字段）。低-28——数据集用例的 `agent` 字段未校验，未知 agent 直传 create_session → spec KeyError 未捕获 → 500（与三高-5 对 /chat 的同类修复不一致）；body 级未知 agent 原先返回 200 空报告（语义含糊）。现在 EvalRunner 用例级预检 + 路由 body 级预检均 422。回归测试：坏 JSON 文件 → 422 "not valid JSON"；ghost agent 用例 → 422；body 级未知 agent → 422（修复前分别 500/500/200）。

- **分句正则不再切割点式标识符 + BM25Index 并发防护 + 增量索引离载**（中-11/中-12/低-22，RAG 簇）。中-11——`chunking.py` 的分句正则 lookbehind 含 `.` 且 `\s*` 允许空匹配：长文本中 `192.168.1.1` 被切成 `192.\n168.\n1.\n1`（版本号/日期同碎），落库的块文本系统性偏离原文，嵌入、BM25 精确匹配（retriever 自述的 BM25 价值场景：订单号/型号/错误码）与引用展示三处同时失效；现中文句读零宽切分、ASCII 的 `.`/`;` 仅在后随空白时切分。中-12——`BM25Index.search` 迭代 `_tf.items()` 与 add/remove 的变异无锁：并发检索与构建/增量维护时 RuntimeError（dictionary changed size）落 500，或 df 读改写竞争双计（IDF 系统性低估、重启前不自愈）；现读侧锁内取快照（df 原地变异故拷贝）、锁外打分，写侧全量持锁。低-22——`service._index_new_chunks` 的增量 add 直跑在事件循环上（jieba 分词 CPU 密集；构建路径已离载而高-8 修复新增的增量路径漏了同样的 `_to_thread`），大文档入库阻塞并发请求，且该循环线程正是中-12 竞态窗口的变异源；现同样离载。回归测试：点式标识符完整保留且中文句读不失效；并发 add+search 无异常、df 精确、ORD5 精确命中（竞态复现为概率性，测试同时钉住功能不变量）。

- **沙箱 capability 降权 + 工作区配额前置检查 + fd 泄漏修复 + SQL 超时取消**（中-13/中-15/中-16/中-14，tools 簇）。中-13——`unshare -r` 的 userns 内进程保留全部 caps（含 CAP_SYS_ADMIN），tmpfs 属 FS_USERNS_MOUNT：沙箱代码一行 `mount -t tmpfs none /mnt2` 实测 rc=0，连续写 200MB 无 ENOSPC——绕过中-11 的内存配额（自挂 tmpfs 默认 size=物理内存一半）。现用户代码执行前经 `_CAPS_GUARD`（ctypes prctl 逐位 drop bounding set + PR_SET_NO_NEW_PRIVS + capset 清空三组）降权：mount/chroot 全部 EPERM（double-chroot 逃逸测试同步收紧为异常路径即 BLOCKED）。不采用 setpriv 外部方案：实测宿主 libcap-ng 过旧时报"libcap-ng 太旧"exit 127 使监狱路径整体失效。中-15——工作区 bind 挂载无内核总量配额而注释声称"受 RLIMIT_FSIZE 约束"（实际只限单文件）：`python_execute` 每次执行前统计工作区总量，超过 `MYAGENT_TOOLS__SANDBOX_WORKSPACE_QUOTA_MB`（默认 512）即 fail-closed 拒绝并提示清理；已知残余如实声明——检查在运行前，单次执行内敌意代码仍可写满磁盘，强对抗多租户需容器级隔离。中-16——`tempfile.mkstemp(...)[1]` 丢弃 fd：每次 python_execute 泄漏一个描述符（实测 4 次 16→20），约千次后主进程 EMFILE 全服务不可用；现立即 `os.close(fd)`。中-14——只读 SQL 超时后 daemon worker 带着连接把查询跑完（线程/CPU 无界累积 + 每次泄漏一个连接）：现超时即 `conn.interrupt()`（线程安全）并给 2s 落地窗口；顺带对巨型单元格（randomblob/group_concat 可造 GB 级单值）做 4096 字符截断。回归测试：监狱内自挂 tmpfs 被拒、超配额 fail-closed/配额关闭恢复、执行次数不影响进程 fd 数、慢查询超时后线程收敛。

- **控制台审批卡生命周期修复**（中-17）：审批状态原先只存在于 SSE `approval.required` 事件——切会话/刷新页面后卡片消失，待审批 run 在控制台**永远无法批准**（孤儿占满会话并发槽后新消息 429 且 UI 无处理入口）；「断开」按钮只清 UI 态不中止在途流，旧流闭包里的 pending 在后续事件到达时经 `if (pending) setApproval(pending)` 把已失效卡片复活（点批准必 409）；「运行」页对 waiting_approval 只有取消没有批准。现在：打开会话时经 `run.pending_call`（服务端早已持久化）恢复审批卡（新 `api.runsForSession` + 纯函数 `findParkedApproval`，3 个 vitest 用例钉住）；「断开」先 abort 在途流再清态（事件守卫随即丢弃旧流事件，服务端 run 不受影响、重开会话即恢复）；「运行」页对停车 run 增加「批准/拒绝」操作。回归：tsc/eslint 全绿，vitest 43→46。

- **`examples/data_analysis.py` 补 `await startup(state)`**（中-18）：五个示例中唯一漏调 startup 的——`build_state` 后直接 `create_session`，全新环境（无既有数据库）必崩 `no such table: sessions`（实测复现）；仓库根能跑只是因为 data/myagent.db 已存在，README「五个开箱即用的场景（examples/，离线可跑）」对 fresh clone 不成立（三低-15 只修了演示模型行为）。实测全新 CWD 下示例完整跑通（sql_query 真实执行）。

- **评测集「必须停车审批」断言落地**（低-21）：`refund-needs-approval` 用例对「必须审批」零断言——只有 `expected_tools=[get_order]`（notes 里写了审批要求但不检查），审批门完全失效（如三高-3 的 zip 吞异常回归：危险工具直接执行、run 正常完成）时该用例照样通过，评测守护不了审批语义。`EvalCase` 新增 `expect_approval`：score_case 断言 run 事件含 `approval.required`，且该类用例的预期终态为 waiting_approval（completed 门感知预期终态——否则停车即判失败、断言形同虚设）；数据集用例已置位。兼容旧模型/测试桩（getattr 鸭子类型，AGENTS 约定）。回归测试：停车 run 通过、审批门失效（直接执行）run 失败。

- **CI web 作业补 vitest 与 eslint**（低-20）：web 作业原先只跑 `npm run build`——43 个 vitest 用例与 eslint 只在本地生效，CI 对前端逻辑回归零保障（历史上「评测对比把数据集名当 ID」「运算符优先级」类 bug 恰是 tsc 抓不住的类型）。现在 web 作业依次跑 `npm test`、`npm run lint`、`npm run build`。

- **RAG 收尾簇：损坏 DOCX 领域异常 / Qdrant recreate 离载 / OCR 完整性收口 / 死代码清理**（低-23/低-25/低-27 + 杂项）。低-23——损坏 DOCX 上传裸 `PackageNotFoundError`（非 AppError）落 500（PDF 路径早有同款包裹），现统一为 `RetrievalError`。低-25——Qdrant reembed 的 `recreate_collection_for_dim` 直跑事件循环（远程模式是 timeout=10s 的阻塞 HTTP），现 `_to_thread` 离载。低-27——TOFU 哈希旁车只覆盖下载路径：本地预置权重（AGENTS「已知坑」的主部署形态）既不校验也永不写旁车，首次加载即补记指纹；并发首下载的 `.part` 交错写窗口加进程内锁（跨进程残余由哈希大声失败兜底）。杂项——删除全仓零调用的 `store.cosine_matrix` 与 `ocr_ppocrv6.ocr_pdf` 包装、`parse_bytes` 非 pdf/docx 分支透传被丢弃的 `ocr` 参数。回归测试：损坏 DOCX → RetrievalError；CTC 越界时间步跳过不再 IndexError。

- **server/tools 杂簇六项**（低-24/29/30/31/32/33）。低-29——tool.call 参数值与 tool.result 输出不脱敏：用户消息里的手机号经模型进参数（`order_id`）或回显在结果里时原样落 run_events，同一数据在 message.* 中已被遮蔽（口径不一致）；现持久化层对 tool.call/approval.required 参数与 tool.result 输出递归 PII 扫描。低-30——配 `MYAGENT_RATE_LIMIT__REDIS_URL` 但未装 redis 包时裸 ImportError 使 create_app 直接崩溃（运行期不可达反而能优雅退避）：ImportError 降级为进程内令牌桶并告警，`hit` 恒走兜底。低-31——fastembed 缓存目录硬编码 CWD 相对 `data/models`（注释自称与数据目录一致）：迁移 data_dir 的部署把模型缓存在 CWD、容器只读 CWD 时嵌入加载失败；现跟随 `settings.data_dir`。低-32——production 校验报错指引不存在的 `MYAGENT_SANDBOX_DIR`（按提示设置后仍拒绝启动，`extra="ignore"` 吞掉顶层字段）：改为真实变量 `MYAGENT_TOOLS__SANDBOX_DIR`。低-33——手动工具直调（`POST /tools/{name}/invoke`）不带 session_id 全部落共享 `default` 工作区：viewer 持 `tool:invoke:read` 可读其他用户直调写入的文件（认证内跨用户读写）；现无会话时按 `subject-<属主>` 隔离。低-24——README「更大规模接 Qdrant 后端」如实收窄：Qdrant 后端只把向量存储外置，检索路径仍是全量拉取后本地打分（无服务端检索下推），不改变千块级规模上限。回归测试：tool 事件 PII 落库即脱敏、缺 redis 包优雅降级、直调工作区按属主隔离、报错指引真实变量名。

- **后端杂项收口**（杂项-34 后端部分）。calculator 幂运算基数上限笔误 `10_6`（=106，应为 `10**6`）——`200**3`、`1234**2` 等常规输入全被误拒。production 关闭内置认证（`MYAGENT_AUTH__ENABLED=false`，网关后部署形态）原先无任何告警、严格度与 CORS `*`/审计关/限流关的"一律拒绝"不一致——现大声告警（不硬拒，网关后是合法形态）。记忆抽取解析器拒绝自己 few-shot 示例教的格式（示例行带 `→ ` 前缀，真实小模型照抄或加列表序号 `- `/`1. ` 时精确匹配静默零抽取）——现剥离装饰前缀再解析。失败/被取消的 run 不落 usage——失败路径成本/Token 漏账（评测成本断言对 failed run 空过、成本面板漏账）：`_fail_run` 与恢复路径各失败分支统一落 usage 快照。停车快照新增 `wall_clock_left` 且恢复时续算——原实现恢复即全额重置 deadline，反复停车-批准可无限延长墙钟。上下文紧急丢弃第一刀恰好切掉滚动摘要消息（与注释"shed the oldest kept messages"不符）——丢弃起点跳过 summary。无 usage 回报时的 token 估算 `len(content)//3` 对中文低估约 3 倍（不用现成 estimate_tokens，成本预算在该降级路径迟迟不收紧）——改用 `estimate_tokens`。metrics 关闭时 /metrics 的 404 信封缺 `details/retryable` 两键——补齐。删除死模型 `MemorySaveRequest`。`KBSearch.top_k` 加下界钳制（负数使 `hits[:top_k]` 倒切）。回归测试：幂运算常规输入通过且上限护栏不失效；三种前缀格式的记忆抽取全部解析。

- **前端/安全杂项收口**（杂项-34 前端部分）。CSP 补 `form-action 'self'`——form-action 不回落到 default-src（CSP3），缺省即允许任意目标外域表单提交；renderMarkdown 补 `FORBID_ATTR: ["style"]`——style 属性可携带 `background:url(...)` CSS 背景图外连，FORBID_TAGS 管不到（两层纵深此前在 vite dev/静态托管路径单层依赖响应头）。主题固化回归（f4b808d 引入）：首帧 effect 无条件 `applyTheme` 写 localStorage，把"跟随系统偏好"固化成显式选择——`applyTheme` 增加 `persist` 参数，首帧不落盘、用户切换才持久化。`run.failed`/`run.cancelled` 对话页零呈现（流正常收尾、无错误条，用户以为成功）——事件分支补失败原因展示与错误条。一批 fire-and-forget 异步处理器无错误处理（openSession 体内/新建/删除会话/decide 定时器回调/RunsView open/cancel）——统一 catch 并反馈错误条；decide 定时器回调失败原先审批卡永挂且不刷新。`api.ts` lastSeq 在 onEvent **之后**推进（先推进后投递会把投递失败的事件标记已消费、续播时跳过）；`health()` 死类型字段 `agents` 移除（服务端有意不返回拓扑）；API key 每键击触发 agents+tools 两请求——300ms 防抖 + 清理；EvalsView 的 localStorage 报告加形状校验（损坏/旧版数据原先把评测页打进 ErrorBoundary 且"重试"后再崩）；`.markdown-body` 不继承 `.msg` 的 `pre-wrap`（块级输出的源码换行叠加成多余空行）。回归：vitest 46→48（theme persist 语义、style 属性剔除）。

#### 2026-11-30 全库核对批次·第三轮（对应 todo.md「全库核对第三轮」节，条目编号即其 高/中/低-N；补遗-N 为真实 API 回归发现）

- **非法评测数据集返回 422 而非 500**（真实回归发现）：`EvalDataset.load` 的 pydantic ValidationError 未映射——格式错误的评测集请求实测 500 internal_error（用户输入错误当内部错误）。现映射为 422 `invalid_input` 信封（含校验明细，最多 5 条）。回归测试：坏 schema 数据集 → 422。

- **停车 run 取消后为待审批调用补工具结果闭合消息**（补遗-22，真实 GLM 回归发现）：高-1 只清了 scratchpad 恢复快照，而停车时已持久化的 `assistant(tool_calls)` 请求在取消后没有结果闭合——后续 run 的模型看到 sanitize 合成的 "(tool result unavailable)" 占位，会把被用户**取消**的危险操作重新发起（实测：supervisor 退款停车→取消→问"259/7 等于几"，真实 GLM 重新发起同一退款并二次停车）。现在 `_cancel_parked` 与 deny 同款补 `tool_message("该操作已被用户取消…")`（经每会话锁，失败不影响终态化）。回归测试：取消后闭合消息在会话中、sanitize 无占位合成、新 run 不再请求同一审批。

> 第三轮核对 21 项（高 5 / 中 7 / 低 9）+ 真实 API 回归补遗 2 项当日全部修复，每项一笔提交（代码 + 回归测试 + 本 CHANGELOG 条目同笔），hash 回填至 todo.md「全库核对第三轮」节。修复后基线：**329 用例全绿**（299 + 回归 30）、ruff 全绿、vitest 43 用例 + eslint + build 全绿、覆盖率 **88.5%**（cli.py 0%→54.4%）；README/AGENTS 基线数字同步。真实 GLM（glm-5.3-flash）端到端回归通过：审批链路（stale id 409 无审计残留、退款恰好执行一次、审计恰好一条 ok）、缓存不落动作型回答、editor 只读 SQL（plan_execute 21 次 sql_query）、评测端点默认配置可用、PII 落库脱敏、流式中途取消、预算硬约束。

- **run 归属校验改 fail-closed**（低-21）：`GET /runs/{id}`、`/runs/{id}/events`、cancel、approval 四端点均为 `if session and not can_access_session(...)`——会话查不到即**跳过属主检查**（fail-open）。DB 后端删会话级联删 run 使该窗口平时不可达（实测 404），但内存版 `SessionStore.delete_session` 只删会话不删 run：换用内存存储的部署（CLI/测试/嵌入场景）里"删会话后任意登录用户可读他人 run 全文（含待审批参数）"。现在会话缺失一律 404。回归测试：裸 SQL 删会话行绕过级联后，他人访问 run 详情/事件重放均 404 且不泄漏内容。
- **懒创建 DemoLLM 工厂如实报 `demo-rules`**（低-19）：`_install_demo_models` 预填实例已如实改名（低-3/中-17），但 `router._factory` 仍 `DemoLLM(model=spec.model)`——当前预填覆盖全部 specs 时工厂不可达，热加载新增 spec 即复发"离线事件谎报 glm-4-flash"且无测试钉住。现在工厂与预填同口径。回归测试：直接调用工厂断言 `model == "demo-rules"`。
- **cli.py 离线测试补齐**（低-18）：309 语句此前 0% 覆盖——README 三条入门命令（serve/chat/demo）与 eval/eval-compare/audit-purge/kb-reembed/mcp 子命令无任何测试，第二轮在其中修出过三个 bug 后同类回归仍无网。新增 `tests/test_round3_cli.py` 7 例（全离线）：无命令打印帮助、--help 列全九个子命令、audit-purge 未传参回落配置值（">None 天"回归钉）、eval 冒烟 + 报告落盘、eval-compare 趋势判定与缺失 ID 退出码、mcp probe 未配置指引、demo 四场景离线（带真实 key 也强制演示模型的低-1 语义一并钉住）。`cli.py` 覆盖 0%→54.4%（serve/chat REPL 两个交互入口除外），总覆盖率 88.6%。
- **接线会话工作区清理 `clean_workspace`**（低-17）：函数定义后全仓零调用——每会话一个工作区目录（含上传文件/图表/脚本）随会话数无界累积。现在 `python_execute` 每次执行前顺手清理：工作区数超过 keep_last=50 时删除最旧的（活动会话目录 mtime 最新，天然保留；失败静默不影响执行）。回归测试：52 个工作区下执行一次，最旧两个被删、活动会话保留。
- **editor 角色补 `sql:readonly`**（低-16）：`sql_query` 工具声明该权限而内置 editor 角色没有——默认部署里 data_analyst 场景的 SQL 腿对 editor 必被 `hide_unauthorized` 隐藏（模型看不到工具）或权限拒绝（实测 editor 直调 sql_query → tool_permission_denied），README「数据分析…只读 SQL」只对 admin 成立。现在 editor 持有 `sql:readonly`（viewer 仍不持有）。回归测试：与低-15 同款离线场景改由 editor 发起，SQL 腿真实执行；viewer 权限断言不放宽。
- **离线 DemoLLM 支撑 plan_execute，data_analysis 示例离线跑通**（低-15）：原先规划环节 echo 兜底——`_parse_plan` 从修正提示词里捞出 `{"title": "…"}` 占位模板当计划（实测离线运行计划标题全是"…"）、步骤零工具调用、综合报"专家结果为空，无法汇总"——README「五个场景离线可跑」对 data_analysis 不成立。现在：DemoLLM 识别 PLAN_PROMPT 规划调用并输出可执行的单步计划（目标即步骤），步骤执行按既有意图规则真实调工具（data_analysis 实测发起 sql_query），综合环节从历史工具结果生成摘要（原先无论是否执行过工具都报空）；`examples/data_analysis.py` 的演示库键名改为 `default`（与工具默认参数一致）。回归测试：离线 plan_execute 全链路（真实计划标题 → sql_query 真实执行 → 综合含查询结果行）。
- **`prompts/agents.yaml` 头注如实描述失效机制**（低-14，"修复无效"清单 +1）：文件头注仍写"缓存按文件 mtime 失效"（实现为内容 blake2b 指纹）——第二轮低-32⑪ 声称已随文档提交更正，实际未改。现更正并加测试钉住（头注禁再出现 mtime 字样）。
- **死配置与死权限清理（收尾第一批「死代码与死配置清点」的未清完项）**（低-13）：删除四个定义后从未被读取的配置项——`observability.traces_enabled`、`audit.log_prompts`、`context.summary_trigger_ratio`（ContextBuilder 收下后从未读，压缩实际只由 keep_last/预算驱动）、`agent.parallel_tool_calls`（循环只读 AgentSpec 同名属性）及其装配透传。权限面：`agent:read`/`trace:read`/`memory:own` 三个从未被 require 的定义从角色集移除；`feedback:write` 保留并**接线**到 `POST /runs/{id}/feedback`——零权限自定义 key 不再能对可读 run 打分。回归测试：Settings 无四个死字段、角色集无三个死权限、反馈端点零权限 403/viewer 200。
- **http_request 改流式读取响应体并设字节上限**（中-12）：`response.text` 无上限地读完整个 body 之后才 `truncate_text`——模型诱导访问大文件（合法公网 URL）即服务端 OOM 面。改为 `client.stream` 按块读取，有效上限取 `max_chars×4` 与 5MB 硬上限的较小值，达到上限给截断标记；每跳重定向的逐跳复检语义不变。顺带修正：流式上下文里传输层对端复核（DNS rebinding 纵深防御）第一次真实可取到 server_addr——回环对端会被拦（原 `client.request()` 组合下恒 None，复核形同虚设；"钉住解析"测试相应隔离该独立防线并注明）。回归测试：2MB 响应体在 max_chars=4000 下输出远小于响应体且带截断标记。
- **沙箱监狱 tmpfs 挂载加显式 size 配额**（中-11）：三个 tmpfs（根/`/tmp`/`/dev/shm`）原先用默认大小（物理内存一半），而 RLIMIT_AS 只约束子进程地址空间、tmpfs 页计入 shmem/页缓存、RLIMIT_FSIZE 只限单文件 50MB——沙箱代码可以写任意多个 50MB 文件把宿主内存耗尽，四重命名空间与 rlimits 都拦不住。现在根 16m、`/tmp` 与 `/dev/shm` 各 32m（大产物走宿主盘工作区 bind，受 FSIZE 约束）。回归测试（监狱自检通过的环境）：33MB 写入 `/tmp` 被 ENOSPC 拒绝且沙箱正常返回。
- **会话写路径统一纳入每会话锁**（中-10）：`_persist_session` 有锁而其余三个写方无锁——`start_run` 的用户消息追加写并发时各持陈旧副本互相整表覆盖（用户消息丢失）；`rename_session`/`archive_session` 持调用时读出的陈旧全量消息落库，触发 `save_session` 前缀不符的整表重写，可抹掉并发 run（含停车 run）刚持久化的协议消息。现在四个写方（start_run/rename/archive/delete）统一走每会话锁，且锁内**重读**最新消息再写。回归测试：并发 start_run 用户消息齐全、rename/archive 后消息不丢。
- **审批审计移到原子认领成功之后**（中-9）：路由原先先落审计再调 `decide_approval`——stale `tool_call_id` 的审批返回 409，却已留下一行 `outcome=ok` 的"批准"记录；随后真正批准又落一行，同一 run 出现两次成功批准（实测复现）。现在 pending（工具名/参数，live-approval-259 的认领前快照语义保持）先捕获、审计在认领成功后落库；认领失败的 409 不留审计行。回归测试：409 后无审计行、成功审批恰好一条且带工具名与参数。
- **工具调用过的回答不再落应答缓存**（中-8）：缓存原先对所有成功回答落条目——同一动作型请求（"帮我创建工单"）第二次发送时 exact 命中、跳过全部工具执行，却把上次的"工单 T2000 已创建"回放成事实（实测复现：第二次零工具调用、usage 全 0）。现在 `_finalize_success` 只缓存零工具调用的纯模型回答（`budget.tool_calls == 0` 门），README 缓存条目同步注明。回归测试：带工具的 run 不落缓存且二次发送真实执行工具；纯模型回答仍正常缓存。
- **run_events 持久化对 `message.*`/`run.completed` 事件做 PII 脱敏 + 流式护栏边界如实声明**（中-7）：输出护栏的 block/脱敏改写只发生在收尾时的 `run.output`/会话历史，而 `message.completed`/`message.delta` 事件先于护栏实时产生并持久化——模型输出里的手机号原样落 run_events 并经 `GET /runs/{id}/events` 重放可见（实测复现；4c478ef 只覆盖了 tool.call）。现在持久化层对这几类事件的 text/content/reasoning/output 字段按审计同口径 `redact_text`。README「安全设计」补流式边界如实声明：block 无法撤回已流出的 delta，重放/历史以 run.output 为权威口径。已知边界（测试注明）：delta 逐帧脱敏对跨 chunk 切开的 PII 不可靠（流式通道本身同理）。回归测试：DB 级 run 落库后逐事件无原手机号、message.completed 脱敏、非敏感文本保留。
- **`sanitize_for_provider` 改按 tool_call_id 全历史配对结果**（中-6）：原实现只认"请求后紧邻"的那条结果——同会话并发 run 交错后，审批恢复追加的真实工具结果落在历史尾部，被当"孤儿"整条丢弃并在请求旁合成 "(tool result unavailable)" 假结果，模型被告知调用未完成（已批准的退款极可能被再次发起，实测复现了该消息序列）。现在先把全部结果按 id 索引、重排到各自请求的紧随位置；全程找不到请求的结果仍按孤儿丢弃，找不到结果的请求才补合成占位（原有 sanitize 测试语义不变）。回归测试：交错历史中真实结果保留且紧跟请求、无假结果合成、无请求孤儿仍丢弃。
- **chat 端点对非法 agent 名快速失败**（高-5）：agent 合法性原先只在 `create_session`/`build_loop` 里校验——新会话路径 KeyError 落成 500 internal_error（用户输入错误当内部错误）、已有会话路径 SSE 流 200 开启后无任何事件无 run 记录，客户端挂到 600s 空闲超时（实测复现，服务端仅 "Task exception was never retrieved" 留痕）。现在入口先查注册表，未知 agent 统一 422 `invalid_input` 信封（含可用清单），不开流、不留 run。回归测试：新会话/已有会话两条路径均 422 且无 run 残留。
- **`POST /api/v1/evals/run` 默认配置必 500 的回归修复**（高-4）：75bba97 把 `Path(...)` 包裹弄丢——`examples_dir` 默认 None 时 `"datasets" / f"{x}.json"` 对 str 做除法直接 TypeError，任何未设 `MYAGENT_EXAMPLES_DIR` 的部署（含控制台评测页）评测端点全挂。恢复 Path 包裹。原有测试夹具全部显式传 `examples_dir` 故零覆盖——回归测试改用默认配置（不设 examples_dir）直接打端点断言 200。
- **顺序工具路径审批门失效修复**（高-3）：`run_tools` 顺序路径（`parallel_tool_calls=false`）遇 dangerous 调用停车时，`zip(calls, results, strict=True)` 先于 `raise approval` 触发 `ValueError: zip() argument 2 is shorter`，被 runner 按普通异常收成 failed——审批门完全失效，危险调用永远等不到人工审批（实测：一批「退款+查订单」顺序执行 run 直接 failed）。改 `strict=False`：未执行的尾部调用本就没有结果，配对到哪算哪，已执行的 safe 结果照常落历史再停车。回归测试：顺序批含 dangerous 调用必须 `waiting_approval`（error 为空）→ 批准 → 恰好执行被批准的调用。
- **已交付的 completed 终态不再被收尾窗口二次改写**（高-2）：`run.completed` 帧交付后的收尾窗口（记忆抽取/缓存写入/OTel）被取消或失败时，原实现经外层兜底把 run 翻成 cancelled、output 抹成 "(run cancelled)" 并在 completed 帧之后向订阅者补推 run.cancelled（实测：客户端已收到完整回答后点"停止"，终态被二次改写）。现在 `_finalize_success` 把交付后的收尾显式标记为 best-effort——取消/失败只记日志、completed 终态与已交付 output 保持不变；flush 中断（状态此刻已落库 completed）同样按已交付收场。顺带收口：审批恢复分支的 `_finalize_success` 原先裸调，收尾故障会让任务带异常终止、run 永久 running——与首轮路径同款兜底。语义边界：交付**前**的失败/取消仍按原契约终态化（第二轮中-10 的回归测试保持通过）。回归测试：completed 帧后取消→状态/输出/事件流均不变、无 run.cancelled 帧。
- **停车 run 取消/失败后清理恢复快照**（高-1）：plan_execute/supervisor 把续跑快照写进会话 scratchpad，但取消（`_cancel_parked`）与失败终态（`_fail_run`、`_execute_resumed` 各分支）原先不清理——同会话下一个不相关问题会误入恢复分支，用旧计划/旧子代理转写劫持新任务（实测：取消停车后发"你好"仍续跑旧退款计划，恢复提示词还谎称"工具调用已获批准并执行完毕"）。现在所有终态化路径统一清 `plan_execute`/`supervisor` 快照（经每会话锁）；恢复路径再次停车时循环会先刷新快照，不受影响。回归测试：plan_execute 与 supervisor 两变体的"取消→新问题必须重新规划/重新决策"。

#### 2026-11-30 全库核对批次·第二批（32 项当日全部修复，对应 todo.md「全库核对第二轮」节；基线 252→299 用例）

- **沙箱文件监狱两处高危收口**（高-1/高-2）：`unshare -r` 命名空间内 CAP_SYS_CHROOT 始终可用，chroot 监狱被经典 double-chroot 逃逸（实测逃逸后列宿主根、读仓库 `.env`）——监狱改 pivot_root：tmpfs 提升为命名空间根挂载、旧根立即卸载，向上爬在根挂载处被内核钉住（729c6f4）；venv/系统目录 bind 挂载无 `-o ro`，沙箱可写真实 venv 的 site-packages（实测写入宿主可见，`.pth` 即宿主持久化代码执行）——全部改只读绑定、失败跳过不回退可写（3629cc3）。
- **审批与 run 生命周期**（高-3/中-9/中-10/高-5）：审批校验前置到原子认领之前、认领后准备失败回滚到 waiting_approval、approve 执行阶段失败终态化 failed——一次 stale `tool_call_id` 不再永久楔死 run（1a6b5ae）；deny 路径补写 tool_call 请求前去重，不再产生同 id 双请求+合成假工具结果（f980504）；`_finalize_success` 纳入异常/取消兜底，收尾故障把 run 终态化而非永久 running（f653194）；plan_execute/supervisor 审批恢复从停车点续跑——计划/进度/子代理转写随会话 scratchpad 持久化，不重新规划、不重复派发、已批准的退款不再二次请求审批（cf2b0da、4eb163a，fanout 路径被 `except Exception` 吞掉的审批停车一并上抛）。
- **熔断与流式**（高-4/低-32 usage）：half-open 探针在"首包等待窗口"被取消同样释放闸门（原修复只盖首包之后，`_probing` 永不复位致模型被永久跳过）（329873b）；逐 chunk 回报 usage 的兼容层不再把 token/成本按 chunk 数成倍计入预算，每次模型调用只计终帧一次（246ff18）。
- **PostgreSQL 与列迁移**（高-6/低-32b）：列迁移的 `PRAGMA table_info` 加方言守卫——PG 部署启动不再崩溃，非 SQLite 方言告警跳过（f071092）；callable default 列迁移先取值再字面量化，不再生成非法 DDL（d69f26b）。
- **Qdrant reembed 全库语义**（高-7/低-32④）：集合全库共享且维度固定，重建后回填必须全库全量、维度失配块一律重嵌（不受 kb 过滤限制）——按 KB 过滤的 reembed 不再静默清空其他 KB 向量；Qdrant 分支补 `kb_reembed_total` 指标（5362d09）；换嵌入维度后新入库抛可操作领域错误并指路 kb-reembed，不再透出裸 ValueError（6d64b10）。
- **SSRF rebinding 防护根治**（中-8）：低-8 修复读的 `peer_addr` 在 httpx2/httpcore2 中不存在（复检是死代码），且常用组合下传输层 server_addr 返回 None——改为把校验过的解析结果钉进 TCP connect（连接不再二次解析，TOCTOU 窗口关闭；TLS SNI/证书仍按域名），传输层可取到对端时的复核保留为纵深防御（c682e98）；私网黑名单补 CGNAT 100.64.0.0/10（c78db96）。
- **RAG 数据质量**（中-13/中-14/低-25）：引用页码按块主内容的原文起点判定（标题前缀与 overlap 尾巴不再参与偏移累计，尾块不再丢页码），PDF 页码映射改逐页清洗后建图（dbf7ea6）；SQLite 向量库五个写方法经线程锁串行化——并发入库不再随机 `cannot commit` 崩溃（b464719）；knowledge.db 配 WAL+busy_timeout 对齐主库（921f38d）。
- **核心层正确性**（中-11/中-12/中-15/中-17）：会话持久化读-合并-写经每会话锁串行化，并发收尾不再互相抹除尾部消息（7647142）；银行卡 PII 脱敏改 Luhn 校验——16/19 位真实卡号漏脱敏与 13 位时间戳误改写同时纠正（d6b5c57）；滚动摘要改前缀匹配增量复用，`summarized_ids` 语义修正为"摘要实际覆盖的基线"——真实 ReAct 循环零重复调用、增量消息保留原文（d66e7fe）；路由决策如实报告实际服务的模型名，离线 `agent.started` 不再谎报 glm-4-flash（d12bcd9）。
- **权限与数据边界**（中-16/低-18/低-19/低-24）：chat 端点补 `agent:run` 权限门——零权限自定义 key 不再能发起 LLM run（3191797）；`/kb/documents`、`/evals` 补权限门与兄弟端点同口径（362412a）；run_events 持久化对 TOOL_CALL 参数按审计同口径脱敏（4c478ef）；发起者角色随 run 持久化——重启后审批恢复不再统一回落 editor（df66968）。
- **Redis 与杂项可靠性**（中-20/低-21/低-32）：Redis 应答缓存 pickle 改 JSON 序列化、故障退避 30s 后自动恢复不再永久降级（570cf5b）；fastembed 加载失败也恢复 `HF_ENDPOINT`（90139df）；rag 检索/分块/BM25 首建索引离载事件循环（c6ac91a）；LLM 重排候选经围栏包裹并声明不可信数据，缓解候选内嵌指令操纵排序（3f7926b）；OCR 检测框外扩随框高自适应（4px 下限、10px 封顶），大字号首字符不再截断（aabe35e）；沙箱监狱临时目录 mktemp 唯一化——pidns 下 `$$` 恒 1 的并发同名拆台消除（6bbb524）；plan_execute 步内迭代上限的 getattr 兜底与 config 默认对齐（a018e2b）；评测工具计数改用 TOOL_RESULT——审批停车/被拒的调用不再虚高（e5d5ff6）。
- **配置与部署**（低-22/低-23/低-30/低-31）：列表端点 limit 下界钳 0，负数不再绕过上限/全表返回（52f60e2）；production 默认沙箱目录护栏改派生路径比较（d039e2a，既有用例适配 01a2788）；`--host` 覆盖回环时补 info 行纠正弱凭据告警与实际监听不符（89a4659）；`MYAGENT_DATA_DIR` 显式配置时默认 SQLite 库跟随、make_engine 预建库文件父目录（f0949ec）。
- **server/db 杂项收口**（低-32a/低-32c）：shutdown 释放 DB engine、OTelBridge 复用实例不再双建、会话并发超限走限流语义（code=rate_limited）带 Retry-After、后台任务持强引用、删 `ChatRequest.create_session` 死字段（5516431）；`save_session` 前缀行比对扩展到 content/metadata——同 id 原地改写执行 UPDATE（ffd53fa）。
- **控制台四项**（中-26/低-27/低-28/低-29）：流式切会话串屏——openSession 先 abort 旧流并按会话 id ref 校验事件归属，decide 定时器统一清理（ffff410）；补 `.session-list.collapsed` 收起态规则与 `--panel/--panel-2` 悬空设计令牌（539ff53）；会话项/评测历史/run 行键盘可达（role+tabIndex+Enter/Space、语义化 button、焦点环）（d8ff43c）；深色主题渲染前同步初始化并跟随 `prefers-color-scheme`，SSE 断线按 seq 水位调 after_seq 重放续播、未终态限 2 次重试（f4b808d）。vitest 用例 13→43。

#### 2026-11-30 live-approval-259 复盘与审计收口批次

- 客服退款链路加固（live-approval-259 事故复盘）：`process_refund` 新增必填 `confirmed_item` 参数（用户明确选定要退的商品名，不得代推断），与订单商品不符时确定性拒绝——「商品不一致」从提示词软约束升级为工具硬防线（通俗叫法按包含关系归一，兼容离线演示模型）；工具描述改为「调用即完成退款，不是提交申请」消除"调用后另有审批"的误读；客服 persona（agents.yaml 与内置默认）补商品不一致拒绝规则、确认语义与 confirmed_item 要求；评测集新增商品不一致拒绝用例；离线演示模型退款 intent 同步传商品词。真实模型回归实测：事故原话两轮均拒绝且不发起退款，商品一致后正常走审批。
- 审计链两处失真修复：agent 循环内的 `tool.invoke` 审计改为只在真实执行（TOOL_RESULT）后落行——原实现订阅 TOOL_CALL，审批停车/被拒的调用从未执行却记成 ok，审批恢复还会让同一次执行落双行（审计表看似"先执行后审批"）；`run.approval` 审计先于执行落库并带上工具名与参数（原实现读 decide_approval 返回后已置空的 pending_call，tool 恒为 null）。
- 启动孤儿收口只处理 running：`waiting_approval` 是合法停车（pending_call 与会话历史已持久化，可跨进程审批/取消），重启不再把它收口成 failed——此前进程重启会静默取消所有待审批 run；卡死的停车仍可显式取消。

#### 2026-11-30 全库核对批次·第一批续（按提交时间正序）

- 循环层三项修复真正落地（高-1：todo.md 原勾选引用的 e1544b5 并不包含 loops.py，属虚假勾选）：ReAct 的记忆/知识召回提升到循环外——每 run 一次替代每步重复检索，citations 不再逐步重复追加；memory/knowledge 裸 except 补 WARNING 日志（检索故障留痕，"严格引用"代理静默无知识作答可排查）；plan_execute 步骤提示词的 `"（无）"` 空进度兜底修复运算符优先级（原 f-string 前缀恒非空，兜底永不触发）。回归测试：召回次数、故障日志、空进度占位符三例。
- 混合检索的 BM25 词法腿接线（高-8）：KnowledgeService 构造 HybridRetriever 时从不传 `bm25`，检索的词法腿恒为空索引——"BM25+向量 RRF 融合"名存实亡、精确词（订单号/型号/错误码）无法命中、"异维块降级 BM25"实为彻底丢失。现在单库检索传每 KB 索引、跨库检索传全库合并视图（新增 `_ensure_all_index`，入库/删除同步维护）；顺带修复首次入库把新块 df 翻倍的双重 add。回归测试：异维块经词法腿召回、跨库合并视图、同标题替换与删除后的索引一致性。
- 流式路径的成本计价补齐（高-6）：`Usage.from_openai` 只填 token 不填 cost，而生产路径走流式——`max_cost_per_run` 成本预算对真实 Provider 恒不触发、`run.usage.cost` 与评测 `total_cost_usd` 恒 0（离线 `ScriptedLLM` 自带计价，测试全绿掩盖了缺陷）。现在 provider 流式 usage 落地时即按定价快照计价（`openai_compat.stream`），Provider 不回报 usage 的估算兜底路径同样计价（`loops.call_model`）。测试加强：流式断言从"外部计算正确"收紧为"usage 自带 cost"，新增估算兜底计价用例。
- run 终态原子持久化（高-5）：原实现先落状态、事件等记忆抽取/缓存写完再落——轮询客户端（examples/CLI demo）看到 completed 即退出并 `aclose()` 取消收尾任务，事件永久丢失（运行态库 50 个 run 中 5 个经审批的 completed run 无终结事件、9 个完全无事件）。`EventEmitter` 新增 `stage`/`flush`（`emit` 重构为二者组合），全部终态路径（成功/护栏拦截/缓存命中/失败/取消）改为 **stage → 状态与全部事件同一事务落库 → flush 通知订阅者**："轮询看到终态即事件完整"与"收到终态帧即状态可见"两个契约同时成立；停车窗口被取消的路径补发此前缺失的 `run.cancelled` 事件；审批恢复的失败路径补齐 OTel 导出。回归测试：终态落库必须携带 `run.completed`。
- 同会话并发 run 不再互相覆盖历史（高-7）：原实现各 run 收尾用各自的 state 快照整体替换会话消息（A 收尾抹掉 B 的、B 收尾再抹掉 A 的），与"每会话并发 3 个 run"组合即静默丢历史。新增 `AgentRunner._persist_session`：以库内现行为基线按消息 id 合并、只追加本 run 新增消息——无并发时与原行为一致，有并发时互不覆盖（顺序可能交错但不丢数据）。回归测试：并发写入互不抹除、重复持久化不产生重复消息。
- 审批原子认领（高-3，危险工具双执行窗口）：`decide_approval` 原先在内存改状态、工具执行之后才落库——两个并发/重复的审批请求都能通过 waiting_approval 检查，退款等危险工具会**执行两次**；停车取消与批准交叠时"已取消"也会被覆盖。新增 `transition_run_status`（DB 条件 UPDATE / 内存存储等价原子操作），审批认领与停车取消都改为原子认领，失败方得到 409（路由把认领失败的 ValueError 映射为 ConflictError）；`_cancel_parked` 同时改为先持久化后通知（对齐高-5 的终态契约）。回归测试：并发双审批恰好一次生效且危险工具只执行一次、重复取消第二次返回 False。
- 熔断 half-open 探针被消费者取消后永久卡死（高-9）：探针在途时用户"停止"/断连，`record_success`/`record_failure` 都不会被调用，`_probing` 永不复位——该模型被永久跳过，单模型部署从此全部报 `no model available` 且无任何日志。`CircuitBreaker` 新增 `record_aborted()`（仅释放闸门、不计成功/失败），chat 与 stream 两条路径的消费者取消分支都调用它（stream 在 `finally` 里按 aborted 标记分派）。回归测试：breaker 级闸门释放 + ResilientLLM.stream 探针取消后再放行。
- 启动孤儿收口开关化（高-10）：`reconcile_orphan_runs` 是全局收口，多 worker/多副本滚动发布会把**其他存活进程**正在跑的 run 误标 failed。新增 `MYAGENT_RECONCILE_RUNS_ON_STARTUP`（默认 true 不改变单副本行为），README 配置速查注明多副本必须置 false。
- 演示模型 tool_call id 跨请求唯一（中-16）：`DemoLLM.stream` 每个请求新建内部 ScriptedLLM、游标恒从 0 起——同一会话多步工具调用的 id 全是 `call_0_0`，前端按 call_id 配对工具卡、审计按 id 关联参数全部错乱。ScriptedLLM 新增 `call_no_offset`，DemoLLM 维持实例级递增偏移。回归测试：两次请求的 tool_call id 互不相同。
- 输出护栏的截断/PII 脱敏不再短路 block 规则（中-13）：`check_output` 的超长截断与 PII 脱敏两处提前 return，让命中 block 规则的内容以 `allowed=True` 放行。现在软修复照做、block 规则照查——命中规则的输出仍被拦截，仅 PII/超长的正常输出行为不变。回归测试：PII+规则→block、超长+规则→block、仅 PII→脱敏放行。
- 停车取消的终态事件推送给在等 SSE 的订阅者（中-12）：`_cancel_parked` 的新 emitter 无任何 sink——用户取消停车 run 后，控制台/SSE 流只能等 600s 空闲超时才断。现在 fanout 接线到取消 emitter（与高-5 的"先落库后通知"一致）。回归测试：订阅者能在取消后收到 `run.cancelled`。
- 滚动摘要按压缩窗口缓存复用（中-14）：`ContextBuilder.build` 每次调用都重新生成摘要，而 ReAct 循环每步 build——长会话里摘要 LLM 调用翻倍且不计入任何预算。`build` 现返回被压缩消息的 id 序列，调用方缓存 (窗口 id, 摘要) 并经新 `prior` 参数传回——窗口未变化直接复用（notes 记 "summary reused"），变化才重新生成；ReAct 循环接线每 run 缓存。回归测试：同窗口复用零调用、窗口变化重新生成。
- plan_execute 的步数预算接线（中-21）：计划循环从不调用 `budget.next_step`，`budget.steps` 恒 0——`max_steps` 对计划循环完全不生效（最多 12 步计划全跑完）。现在每个计划步骤消耗一步预算；步骤内模型迭代上限接通 `config.agent.step_max_iterations`（原硬编码 3）；计划步骤 id 为非数字值（弱模型输出 "step1"）时回退序号，不再让整个 run 失败。回归测试：3 步计划在 max_steps=2 下按预算失败、非数字 id 容错解析。
- Supervisor 转交指令真正送达子代理（中-11）：`instruction` 原先只进事件与 handoffs 记录——顺序转交与并行 fan-out 的子代理拿到的都是原会话副本、直接回答原始问题，"分类转交专家"名存实亡。现在指令并入子代理消息副本的最后一条用户消息（召回 query、缓存 key、工具决策都能看到；只改副本不污染父会话）。回归测试：顺序与 fan-out 两条路径的子代理输入含指令、父会话历史不含。
- 办公写工具纳入人工审批（中-15）：README 声称办公场景"写操作先确认"，但默认审批策略只拦 dangerous 级——`send_email`/`create_calendar_event` 是 write 级，实测未确认直接执行、示例脚本的审批分支是死代码。审批注册表新增逐工具覆盖（`BaseTool.approval=True` 优先于全局策略），两个办公工具显式标注需审批（HITL 停车→批准→执行，examples/office.py 的审批循环随之真正生效）。回归测试：未审批调用抛 ApprovalRequired、批准后放行、其他 write 级工具不受影响。
- 文件上传的页码引用透传（中-20）：`ingest_bytes` 取到了解析器的页码映射却无法传给 `ingest_text`（后者硬编码 `page_map=None`）——API 上传 PDF 的引用全部丢页码。`ingest_text` 新增 `page_map` 参数并透传。回归测试：两页文本分块后页码覆盖 1、2 两页（修复前恒 None）。
- 审批恢复续算预算并保留原发起者权限（中-22）：恢复时新建 LoopBudget 全归零——多次审批的 run 实际预算 N 倍、`run.usage` 低报；恢复分支硬编码 editor——任何角色发起的 run 被批准后都以 editor 权限继续。现在停车时把已消耗步数/成本随 `run.usage` 持久化，恢复时接回继续累计；发起者 principal 经进程内登记表保留（重启回退 session 属主 editor 并告警），非停车终态显式回收。回归测试：max_steps=1 的 run 停车后恢复按预算失败（续算生效）、admin 发起的 run 恢复后登记表仍为 admin。
- OCR 权重下载原子落盘 + TOFU 哈希固定（中-17）：`_download` 原先直写最终路径——断连留下的半截文件"存在且非空"即被永久当作有效模型；下载无任何完整性校验（供应链面）。现在先写 `.part` 再原子 rename；首次成功下载即把 sha256 写入旁车 `.sha256` 文件，后续加载逐一校验，不一致给出可操作报错（删除文件重试）。回归测试：无 .part 残留、旁车 64 位哈希、同文件不重复下载、篡改后可操作报错。
- 控制台 API key 默认改存 sessionStorage（中-24）：原实现明文落 localStorage 持久保存（XSS 可读且长期驻留）。现在默认仅存 sessionStorage（关标签页即清除），顶栏新增"记住"勾选框——显式勾选才落 localStorage；`readApiKey()` 两处兼容读取（旧数据不丢）。前端构建 + vitest 13 用例 + eslint 全绿。
- Qdrant 后端三处修正（中-19）：chunks 集合维度原硬编码 512（任何非 512 维嵌入入库即失败，测试显式传 128 掩盖了缺陷）——现在集合延迟到首个真实向量、按其实际维度创建；scroll 原单页 limit（文档 1000/块 10000 条上限，超出部分静默不可见）——改为带偏移翻页取全；换嵌入模型后集合维度固定使 update_embedding 必然失败、kb-reembed 无法迁移——新增 `recreate_collection_for_dim`，reembed 流程对 Qdrant 存储改为重建集合 + 以内存中的全部块整批回填（SQLite 侧仍是权威数据）。回归测试：25 块 64 维向量在 page_size=10 下翻页全可见、按 64 维入库成功、迁移到 32 维后直方图生效。
- 轻量列迁移（中-18）：`init_db` 只有 `create_all`——升级加列后旧库 SELECT/INSERT 直接报 OperationalError（且无任何迁移基建）。启动迁移现在对每个 ORM 表做 `PRAGMA table_info` 对照、`ADD COLUMN` 补缺列（带默认值回填），非空无默认值的新列显式拒绝并提示人工迁移；改类型/改名/删列仍需人工或 alembic，如实写入实现注释。回归测试：旧 schema 库（缺 reasoning 列、含旧行）经 init_db 后列补齐且数据保留。
- 低优先级收口第一批（低-1/2/3/4）：`myagent demo` 强制离线——仓库根 `.env` 恰配真实 key 时不再悄悄烧真实额度（README 承诺"离线一键演示"）；CI 测试作业改 `make test-offline`（禁网机制接入 CI，黄金法则 1 由本机纪律变 CI 门禁）；演示模型名如实报 `demo-rules`（离线 `agent.started` 事件此前谎报 `glm-4-flash`）；`build_knowledge` 接收装配方传入的 metrics——检索延迟/检索计数指标此前在生产装配下永不产生（模块内 `self.metrics is None`）。全量 252 用例回归通过。

### Changed

#### 2026-11-30 控制台视觉改版

- 控制台视觉改版：顶部 tab 布局改为左侧边栏（分组导航 + 线性图标 + 活动态灰底、底部版本号），深色单主题改为浅色默认 + `.dark` 类切换（顶栏月亮/太阳按钮，localStorage 持久化）；设计令牌整体迁移到 shadcn/oklch 语义（近黑主按钮、0.625rem 圆角、白色卡片 + 浅边框 + 极浅投影、彩色浅底状态徽章）；对话页改双卡片布局（会话列表卡 + 会话卡）；全部视图组件零改动——仅换 CSS 令牌与 App 骨架（视图颜色本就全走 CSS 变量）；经浏览器实测浅色/深色、对话/工具/评测三视图（含真实数据）。

### Docs
- 全库核对缺点清单第二批（32 项，当日全部修复并附 hash）并入 todo.md 末尾「全库核对第二轮」节，独立清单文件移除；两批编号互相独立，CHANGELOG 中的「高/中/低-N」编号按所在批次指向 todo.md 对应节。
- 全库核对缺点清单第一批（高 10 / 中 14 / 低 8，共 32 项，全部已修复并附提交 hash）并入 todo.md 末尾「全库核对」节；条目编号保持原样——CHANGELOG 历史条目中的「高/中/低-N」编号引用继续可追溯（c6ca9b9）。

## [0.2.0] - 2026-11-29

### Added

- AGENTS.md：AI 编码代理工作指南（离线测试纪律、架构约定、已知坑）。
- OCR 增强：det 短边按页面文字密度自适应（736→1280）；扫描件倾斜校正 deskew（二阶矩主轴估计角度，0.3°–15° 旋回水平，`MYAGENT_OCR__DESKEW` 可关）（b0222b6）。
- 控制台：历史消息渲染工具调用卡片——tool 成功状态随消息 metadata 持久化，前端把 assistant 的 `tool_calls` 与结果按 `call_id` 合并成卡（b6236a7）。
- 控制台：评测报告持久化——上次报告落 localStorage 刷新不丢，点击历史行可回看任意一次报告；PDF 上传改 XHR 带进度条（6002e56）。
- Supervisor 弱模型兜底：handoff 决策 JSON 两次解析失败后从原文中捞子代理名转交（单一命中标记 `salvaged`，多/零命中保守降级 `final:true`）（ffd4999）。

#### 2026-11-29 第二轮

- 审计链闭环：agent 循环内的工具调用（含审批后执行的 dangerous 调用）经事件 sink 落审计表（参数仓储侧脱敏）；对话发起审计 `chat.send`；周期审计清理任务 `MYAGENT_AUDIT__PURGE_INTERVAL_HOURS`（cab0967）。
- 测试禁网机制：`make test-offline`（`MYAGENT_TEST_NET_BLOCK=1` 阻断非本机连接，下载尝试大声失败走离线回退）——黄金法则 1 由纪律变机制（e3f96e8）。

#### 2026-11-29 外审②

- 控制台测试与 lint：vitest + jsdom 11 用例（markdown XSS/外域 img 过滤、ErrorBoundary 白屏兜底与恢复、api 客户端错误信封/请求头/URL 编码）+ eslint 9 平面配置（react-hooks/react-refresh/typescript-eslint）；`renderMarkdown` 抽为纯模块 `web/src/lib/markdown.ts`（构建产物 hash 不变）；Makefile 增 `web-test`/`web-lint`（d5ab1b6）。

### Changed

- run 生命周期收口：停车（waiting_approval）的 run 可直接取消并向订阅者推终态事件；删除只写不读的 `_cancel_requested`；`_tasks` 由 done_callback 清理；启动时把崩溃遗留的非终态 run 收口为 failed（2acdb3d）。
- 限流：未认证请求按来源 IP 消耗匿名桶（此前对匿名流量完全不生效）；429 带 `Retry-After`；CORS 中间件移至最外层（预检不消耗预算、429 亦带 CORS 头）（cacc79d）。
- 错误响应统一为 `{"error": {code, message, details, retryable}}` 信封：路由内 HTTPException、未知路由、405 全部覆盖；对非停车 run 提交审批返回 409 而非 500（331de5b）。
- 事件持久化增量写：`update_run` 只插入未持久化的 seq——内存环形截断（keep=1000）挤掉的早期 `tool.call` 不再被终态全量重写从 DB 一并抹掉，断线重放/评测 tool_recall 不再受损（fa22356）。
- 评测：延迟预算改用 run 墙钟耗时（原读不存在的 `usage.latency_ms` 恒为 0，断言永远通过）；LLM judge 分数夹取 [0,1]；及格线提为共享常量；eval 会话 try/finally 清理（3f1762d）。
- Docker/compose：`ARG INSTALL_EXTRAS` 注释移出行内（原被并入参数值）；`env_file` 缺 `.env` 不报错（compose v2.24+）并纠正 `--env-file` 语义说明；INSTALL_EXTRAS 预装 postgres/redis 使 profile 开箱即用；postgres 口令参数化 + 健康检查（750b06a）。

### Fixed

- PromptAssets 热加载指纹由 `mtime_ns+size` 改为文件内容 blake2b——同一时钟粒度内的同长度重写此前检测不到，热加载静默失效（46a4fb2）。
- lint 残留清理（E501/I001/F401/F841/B018，11 处）（77e37e0）。
- 测试警告清零：移除 `test_rate_limit.py` 误标同步测试的模块级 `pytest.mark.asyncio`；显式设置 `asyncio_default_fixture_loop_scope` 消除 pytest-asyncio 弃用告警；OCR 的 PyMuPDF 导入优先用 `pymupdf` 模块名（≥2 的 `fitz` 别名触发 FutureWarning）。
- 补上 pyproject 的 `ocr` extra 定义（onnxruntime/pymupdf/opencv-python-headless）——README 与 parsers.py 报错文案引用的 `pip install 'myagent[ocr]'` 此前实际不可用。

#### 2026-11-29 全库审计批次

- 消费者提前放弃流（用户"停止"/SSE 断开）不再计入熔断失败——CancelledError/GeneratorExit 与上游故障区分，避免 5 次取消误开 60s 熔断（b6b94b0）。
- `registry.metrics` 接线：`/metrics` 的工具调用指标真实产生（原恒为 None 永不产生）；LangGraph 未安装时报可操作错误而非裸 ModuleNotFoundError（3f1762d）。
- 离线环境知识库链路报错可操作：嵌入模型加载失败抛 `EmbeddingError`(503) 含预下载/配置指引，CLI ingest/kb-reembed 不再裸 traceback；tiktoken 编码加载移入后台线程——慢网首次请求不再冻结事件循环（3b0540a）。
- CLI：`audit-purge` 未传参回落配置值（原打印 ">None 天"）；`mcp probe` 按配置装配连接（原 `services.mcp` 恒 None 永远"找不到服务器"）；修复 `mcp` 子命令组未绑入口导致的一执行就 AttributeError（3792477）。
- 控制台九处缺陷：评测对比改用报告的评测 ID（原传数据集名必 404，功能不可用）；"停止"按钮取消后清空 runIdRef（原从第二条消息起取消旧 run）；轮询不再重置选中 run；RunsView 改走 api.ts；流式工具卡按 `tool_call_id` 配对；新会话匹配运算符优先级；API key 输入改 password 且填入后即时刷新平台信息；全局 ErrorBoundary；外链 noopener（8c11eaa）。
- pyproject 显式声明 `httpx2`（MCP Streamable HTTP 传输与测试直用，此前仅为传递依赖）（82002c3）。
- 可选依赖测试补 skipif：cv2×4 / opentelemetry-sdk / langgraph 未安装时跳过而非 ImportError——CI 不装 extras 也能全绿（0fd62d1）。

#### 2026-11-29 第二轮

- 审批恢复分支与首轮对齐：提取 `_finalize_success` 共享收尾——恢复路径此前缺输出护栏/PII 脱敏/记忆抽取/应答缓存/OTel；并行工具批内 safe 结果先落历史再停车并持久化会话，恢复不再丢结果（40b5f02）。
- 限流与应答缓存的 Redis 调用经 `asyncio.to_thread` 离载，socket 往返不再阻塞事件循环；`SemanticCache.invalidate`/`check_general`/`check_chat` 改 async（49d1948）。
- 循环层：memory/knowledge 裸 except 加日志（检索故障不再静默）；ReAct 记忆/知识召回提升到循环外（每 run 一次而非每步）；并行批内 safe 结果保留（40b5f02、e1544b5）。
- 控制台加固：index/SPA 加 CSP/nosniff/Referrer-Policy；模型输出剔除外域 `<img>`/表单；`myagent serve` 入口日志格式尊重 `log_format`（JSON 此前永不生效）（e1544b5）。
- 死代码与注释漂移清理：require_admin/kbIngestFile 移除；config.py PaddleOCR/minAreaRect、EmbeddingSettings.dim、metrics docstring、SSE 600s 语义注释修正（e1544b5）。
- 测试套件卫生：熔断测试余量放大、matplotlib rcParams 自恢复 fixture、MCP clash 连接回收、`pass_rate >= 0.5` 收紧为 `== 1.0`（e1544b5）。
- examples：五脚本轮询加 180s 上限；`.env.example` 嵌入 provider 改 auto（openai 直填绕过离线回退）（e1544b5）。

#### 2026-11-29 外审②

- LLM 流式 idle 超时：`asyncio.timeout` 此前只护首 chunk，provider 首包后挂起会无限悬挂 run（loop 预算只在步骤间检查）。逐 chunk 设 idle 超时（`MYAGENT_LLM__STREAM_IDLE_TIMEOUT` / `MYAGENT_MODELS.*.stream_idle_timeout`，默认 120s，`None` 关闭恢复旧行为）；挂起按提供方故障计入熔断、`mid_stream` 标记上抛（fc97138）。
- 运维端点收口：`/metrics` `/docs` `/redoc` `/openapi.json` 默认需认证（此前仅 /agents 收口，三个端点对匿名暴露模型清单/成本指标/schema/拓扑）。OpsAuthGateMiddleware 纯 ASGI 门卫居 CORS 内侧、限流外侧，401 统一信封；auth 关闭的零配置演示放行；可信边界 `MYAGENT_OPS_PUBLIC=true` 豁免；`/health` 保持公开（0196e64）。
- 韧性层：熔断 half-open 改单探针闸门（docstring 声称 one probe 但 `allow()` 曾并发全放行）；`is_retryable` 传输异常改真实类型匹配（类名字符串匹配对 SDK 重命名脆弱、同名业务异常曾误判可重试）；stream 跳过打开的熔断器补 LOG 事件并与 chat 措辞统一（4fa77d7）。
- HTTP 栈统一：builtin HTTP 工具与 OCR 权重下载改用 httpx2（与 openai/mcp SDK 同款，API 兼容 fork）；httpx 移出一等依赖（退为 RAG 传递依赖：qdrant-client/huggingface_hub）（ee6a960）。
- evals 事件类型比较改用 `EventType.TOOL_CALL` 枚举——与 loops/runner 发射点同源（字符串字面量此前仅因 str-Enum 相等性碰巧成立）（52a46ef）。
- 运行时资产随包分发：`prompts/agents.yaml` 与评测数据集进 wheel（hatch force-include 至 `myagent/assets/`）与 sdist；`utils.resolve_asset` 按 CWD 相对优先 → 包内副本兜底接线 state/routers/cli——此前 wheel 安装缺热加载资产与数据集，且 prompts 为纯 CWD 相对路径、非仓库根启动即静默缺失；临时 venv 实装验证（75bba97）。

### Fixed（2026-11-29 真实模型回归）

- LLM judge 单条 system 消息数组被 provider 拒绝：GLM 实测 400 "messages 参数非法"，真实模型下 judge 100% 失败而离线 `ScriptedLLM` 不校验消息形状故测试全绿——评审消息拆为 system（评分规则）+ user（待评内容），并补消息形状断言测试（097ed40）。
- LLM judge `max_tokens=200` 被推理模型的思考 token 计入输出预算吃光，JSON 截断在半截（实测 `finish=length`，`content='{"score": 0.'`）评分丢失——提至 1024，完整输出仅 ~275 tok（5d3147b）。

### Security（2026-11-29 全库审计修复）

- 沙箱网络隔离：`python_execute` 默认经 `unshare -r -n` 在独立网络命名空间运行（`MYAGENT_TOOLS__SANDBOX_ISOLATE_NET=auto/on/off`）——沙箱代码无法再绕过 SSRF 防护外联/访问云元数据；unshare 不可用降级告警（009119f）。
- 沙箱进程治理：子进程退出时 atexit 清理 setsid 孤儿；超时路径先杀 /proc 后代再杀进程组、二次 `communicate` 加超时并兜底关闭管道——`timeout=3` 被拖到 15s+ 的组合攻击不再成立，且不留后台进程（138dae9）。
- RBAC 收紧：editor 不再借 `session:*` 跨属主读/改/删他人会话或审批他人 run；`GET /runs` 不带 session_id 时按 subject 过滤；feedback 校验属主；`GET /agents` 需登录；`audit/purge` 与 `cache/invalidate` 改独立写权限（69762d9）。
- 开发默认凭据：dev admin key 每进程随机生成（`myagent serve` 打印到 stdout），默认监听收紧为 127.0.0.1；production 强制显式 `MYAGENT_AUTH__API_KEYS`；非回环监听 + dev key 组合启动告警（bddf35d）。
- 密钥外发：环境变量兜底 key 与厂商端点配对——`OPENAI_API_KEY` 不再被发往默认智谱端点；显式配置过的 base_url 永远尊重用户（aaeba99）。
- 应答缓存隔离：exact key 含 subject、语义层按 subject+agent 过滤——A 用户/其他 agent 的答案不再外借；`invalidate` 透传 Redis 共享层（f125c81）。
- production 配置核查不再被 `auth.enabled` 短路：debug/CORS `*`/审计关/限流关/默认沙箱检查对网关后部署同样生效（aaeba99）。

### Docs

- todo.md 整合全库审计发现 29 条（P1 安全 11 / P2 质量 12 / P3 1 / 技术债 5，条目附 文件:行 证据并标【实测】/【读码】）（84804a4），修复后逐条回勾（fd8b466、ba40916）。
- README/AGENTS 与实现对齐：断线重放改为 `GET /runs/{id}/events?after_seq=N` 真实语义并删除 chat 不可达的 Last-Event-ID 分支；评测集如实为 JSON；追踪描述按实际（OTel run/tool span）；CLI 9 个子命令；demo 4 个场景；测试 12 文件 200+；PII 脱敏范围收窄；`make dev` 补齐全部 extras（05dbb8d）。
- 外审②收尾：todo.md 增外审②区块 8 条（7 修 1 评估不改）、勾选修复后漏回勾的注释漂移条、发布完整性条残余收窄为仅 git tag；README 补 `MYAGENT_LLM__STREAM_IDLE_TIMEOUT`/`MYAGENT_OPS_PUBLIC` 配置速查、运维端点认证与资产随包分发说明，测试基线更新为 216 + 控制台 11；AGENTS 增 `web-test`/`web-lint` 命令与基线同步（12aa7e4）。
- 真实模型回归：配置真实 GLM（glm-5.3-flash）后全链路实测——直连 chat/流式、SSE 真流式（毫秒级逐帧）、工具调用、审批停车（approval.required 实时帧）→ 同流批准恢复、业务守卫（金额不符拒退）、fastembed 检索、评测真实回归（smoke 3/3，customer_service 3/4，唯一失败项为 judge 对幻觉风险的合理严格判定）；LLM judge 校准完成（4/4 出分带理由，阈值联动正常），两个 judge 缺陷见上方 Fixed；todo.md 两项"需真实 API Key"条目闭环（12aa7e4 后续批次）。

## [0.1.0] - 2026-11-29

### 平台初版（1b5a490 起）

- Agent 内核：ReAct / Plan-and-Execute / Supervisor(Handoff) 三种循环，Runner 支持 SSE 事件流、人工审批暂停恢复、预算硬约束、协作取消。
- LLM 层：OpenAI 兼容流式 Provider、错误分类感知重试、熔断器、模型 fallback 链、模型路由（static/complexity/cost/quality）、fastembed 本地 BGE 嵌入（b2e6b8c）。
- 工具层：RBAC + 风险分级审批门、SSRF 防护 HTTP、进程隔离 Python 沙箱、只读 SQL、业务工具、MCP 双向桥。
- RAG：多格式解析、结构感知分块、混合检索（BM25+向量 RRF）、LLM 重排、引用溯源、知识库控制台页（3d6684b）。
- 平台：FastAPI（SSE 对话/审批同流）、SQLAlchemy 异步仓储、审计脱敏、评测框架、Prometheus 指标、Trace、TS/React 控制台、CLI。
- 扫描版 PDF 自动 OCR 回退：官方 PP-OCRv6 small ONNX 权重，纯 CPU 无 paddle 运行时（002187c）。

### P1 生产可用性

- embedding 维度迁移：按维度过滤异构历史块 + 一键 re-ingest（reembed_mismatched / CLI kb-reembed / POST /kb/reembed）（ee72151）。
- SQLite 并发锁：WAL + busy_timeout，修复读写并发瞬时 500（fc5d06a）。
- 会话历史增量写入：前缀比对只追加尾部新行，替代整段重写（3d43190）。
- 限流与配额：按 subject 令牌桶 + 每会话并发 run 上限（acaa358）。
- 审计保留期：purge_expired + CLI + API + 启动清理开关（bd3c22e）。
- 生产配置核查：production 构造时逐项拒绝不安全配置（3a0ca96）。

### P2 质量与体验

- 多智能体并行 fan-out：Supervisor 并行派发 + 单失败降级（31c6641）。
- LangGraph 多智能体拓扑：LangGraphSupervisorAgent 对照实现（9d5611b）。
- OCR rec 整页批量推理：pad 对齐 + 有效宽度截断，20 行 15s→1s（a218193）。
- 评测趋势对比：compare_reports + GET /evals/{id}、/evals/compare + CLI eval-compare（71d951f）。
- 控制台补全：评测对比面板、会话重命名、历史工具卡片入口（02146c4）。
- Prompt 资产化：prompts/agents.yaml 热加载 + refresh-assets API（f3e1535）。

### P3 与技术债

- 知识库文档更新去重：同 kb+title 入库即更新（aa45961）。
- token 计数升级 tiktoken 精确 BPE（142a3d6）。
- Redis 二级缓存（d903914）。
- OTel 导出链路接线与端到端验证（f94de19）。
- Qdrant 向量库后端（local/remote 双模式 + build_vector_store 工厂）（905d6f4）。
- FastEmbedEmbedder 单例共享修复（2f7f6da）；langgraph_adapter ctx 赋值恢复（b401407）。

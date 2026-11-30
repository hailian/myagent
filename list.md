# 全库核对缺点清单（2026-11-30 第三轮）

> 方法与口径沿用前两轮：先读文档（README / AGENTS / todo.md / CHANGELOG）→ 实际执行基线 → 隔离环境离线起服务黑盒实测 → 核心模块逐行读码 → 对每条指控用 ScriptedLLM/HTTP 亲手复现。标注说明：**【实测】**=亲手执行复现（隔离 CWD `/tmp`，显式配置 admin/editor/viewer/零权限四个主体，离线 DemoLLM，端口 18200）；**【读码】**=逐行读码确认机理。本轮只收缺点；优点与总体判断见评估对话记录。
>
> **基线复核（全部属实）**：`make lint` 全绿；pytest **299 用例全绿**；vitest **43 用例全绿**；eslint 全绿；`tsc -b && vite build` 成功；覆盖率 **86.43%**（文档口径 86.4%，一致）。上两轮 64 项修复逐项抽查（审批原子认领与回滚、终态 stage→update_run→flush 契约、会话合并锁、BM25 接线、页码映射、流式计价、Luhn 卡号脱敏、熔断两条取消路径、Redis JSON+退避、缓存 subject 键控、SSRF 钉住解析、沙箱 pivot_root+ro 绑定、PG 方言守卫、列迁移 callable default、控制台 SSE 续播等）确认真实落地；以下是仍存在、新发现或修复未生效的缺陷。
>
> 编号独立于前两批（高 1-5 / 中 6-12 / 低 13-21）。
>
> **修复状态（2026-11-30 当日）**：以下 21 项已全部修复并逐项提交（每项一笔提交，同一项的代码+回归测试+CHANGELOG 同笔），每条末尾附修复提交 hash。修复后全量测试 **327 用例全绿**（基线 299 + 本轮回归 28）、ruff 全绿、前端 vitest 43 用例 + eslint + build 全绿；覆盖率 86.4%→**88.5%**（cli.py 0%→54.4%）。基线数字已同步 README/AGENTS。

## 🔴 高（安全 / 生产可用性）

1. **plan_execute / supervisor 停车 run 被取消后 —— 已修复（6041aab），scratchpad 恢复快照残留并劫持同会话下一个 run**【实测】。停车时恢复快照写入会话 scratchpad（`loops.py:497-517`、`loops.py:786-793`），但取消（`runner.py:943-971 _cancel_parked`）与失败终态（`runner.py:577-595 _fail_run`）都不清理它；只有"恢复后正常完成"路径会 pop（`loops.py:491-493`、`:772-773`）。实测两例：① supervisor 会话停车→取消→发"你好，请介绍一下你自己"，新 run **跳过主管决策**，直接续跑旧 customer_service 子代理，检索词仍是旧任务的"我要退款，订单号 ORD-1001…[主管指令] 查询订单状态"；② plan_execute 会话同样复现，模型收到"继续步骤 [1] 退款ORD-1——之前的工具调用已获批准并执行完毕"（实际从未批准、从未执行）。用户取消的任务阴魂不散、新问题被旧任务劫持。修复方向：取消/失败终态时清理会话 scratchpad 中本 run 的恢复快照；或恢复入口校验快照 goal 与本轮输入一致。

2. **收尾窗口被取消会把已交付的 completed run 二次改写为 cancelled** —— 已修复（263b363）【实测】。客户端收到 `run.completed` 帧后，`_finalize_success` 仍在进行记忆抽取/缓存写入（`runner.py:651-663`）；此时 `request_cancel` 的 `task.cancel()` 命中收尾 await，`_execute` 的 `except asyncio.CancelledError`（`runner.py:568-572`）无条件调 `_fail_run(cancelled=True)`，而 `_fail_run`（`:577-595`）不检查 run 是否已终态。实测：run 从 completed+完整回答 变为 cancelled、`output="(run cancelled)"`、error 置位，并向订阅者**在 completed 帧之后补推 `run.cancelled` 帧**；会话历史仍是完整回答——终态契约（stage→update_run→flush 一次性落库）被破坏，审计/历史/前端三处状态互相矛盾。修复：`_fail_run` 对 `finished_at` 非空（已终态）的 run 不再改写。

3. **顺序工具路径审批门失效 —— 已修复（ddbf0c4）：`zip(strict=True)` 把 ApprovalRequired 吞成 ValueError，run 直接 failed**【实测】。`loops.py:224-238` 顺序路径遇审批抛出后 `results.append(exc); break`，`results` 短于 `calls`；`:240` 的 `zip(calls, results, strict=True)` 先于 `:260-261` 的 `raise approval` 触发 `ValueError: zip() argument 2 is shorter than argument 1`，被 runner 按普通异常收成 failed。实测：`parallel_tool_calls=False` 的一批「process_refund + get_order」调用，run 以 failed 收场、**永远不进入人工审批**（危险工具未执行，但审批流程坏死）。触发条件是 AgentSpec/agents.yaml 配 `parallel_tool_calls: false`（注意 `config.agent.parallel_tool_calls` 本身是从未接线的死配置，见低-13）。修复：顺序路径对齐并行语义（收集 exc 后统一处理），或 zip 前截断。

4. **`POST /api/v1/evals/run` 默认配置必 500（回归）** —— 已修复（12f13a5）【实测】。`routers.py:501` `resolve_asset((state.settings.examples_dir or "datasets") / f"{body.dataset}.json")`——`examples_dir` 默认 None 时 `"datasets" / str` 对字符串做除法抛 TypeError → 500 internal_error。75bba97（外审②"资产随包分发"）把原 `Path(...)` 包裹弄丢引入；tests 夹具全部显式传 `examples_dir=Path(...)`（test_api.py:32、test_evals_adapter.py:91），默认分支零覆盖。实测四种请求（含合法 `smoke`）全部 500；控制台评测页与任何未设 `MYAGENT_EXAMPLES_DIR` 的部署都无法发起评测，README「评测…报告持久化+控制台可视化」在默认部署不成立。修复：恢复 `Path(...)` 包裹。

5. **chat 端点对非法 agent 名：新会话 500、已有会话 SSE 流挂 10 分钟** —— 已修复（c98090b）【实测】。agent 合法性只在 `runner.create_session`/`build_loop` 里校验（`runner.py:292`、`spec.py:201`），chat 路由不预检（`routers.py:149-171`）。实测：① 无 session_id → 500 internal_error（用户输入错误落成内部错误，违反自家 4xx 信封语义）；② 有 session_id → 200 开流后**无任何事件、无 run 记录**（`start_run` 在后台任务里抛 KeyError，仅 asyncio "Task exception was never retrieved" 留痕），客户端一直收 keepalive 到 600s 空闲超时。修复：路由入口 `agents.get(agent)` 预检并返回 422。

## 🟡 中

6. **同会话并发 run 的审批恢复：真实工具结果被 sanitize 丢弃 —— 已修复（1adb757），模型被告知"调用未完成"**【实测+读码】。停车 run 与另一 run 并发后批准恢复，pending 的真实 tool 结果被追加在会话历史**尾部**（`runner.py:795-802`），与它的请求消息不相邻；`sanitize_for_provider`（`base.py:259-268`）只认紧邻配对——非紧邻结果按"孤儿"**整条丢弃**（`:264`），并在请求旁合成 `"(tool result unavailable: the run was interrupted…)"` 假结果。实测恢复后模型收到的序列：`assistant(tool_calls) → tool(假结果) → user(另一问题) → assistant(另一回答)`，真实退款结果消失。真实模型大概率按工具规则"修正重试"再次发起同一危险调用（双重退款）。修复：resume 时把 pending 结果插到其请求紧邻位置；或 sanitize 按 tool_call_id 全历史匹配。

7. **输出护栏晚于流式输出——第一批中-13 的核心指控仍未修复** —— 已修复（c0daab5）【实测】。命中 block 规则的回答先经 `message.delta` 实时推送（`loops.py:175-176`）、`message.completed` 携带完整原文（`loops.py:354-364`），`check_output` 在收尾才跑且只改写 `run.output`（`runner.py:615-623`）。脚本实测：触发词、手机号、口令全部实时到达客户端并**原样落 run_events**（`GET /runs/{id}/events` 重放与控制台历史可见明文；4c478ef 只对 TOOL_CALL 事件脱敏，`repository.py:174`）。03c8dda 只修了 `check_output` 内部"截断/脱敏短路 block 规则"的问题，todo.md 中-13 的标题指控（被拦截内容客户端已收完）原样成立。修复方向：delta 通道接入流式过滤/缓冲，或如实收窄文档声明"流式内容不可拦回"。

8. **应答缓存回放"动作型"回答，副作用陈述失真** —— 已修复（0e9c58c）【实测】。缓存对所有成功回答落条目（`runner.py:655-663`），命中跳过全部工具执行。实测：同一 subject 新会话重复发送"创建工单"请求，第二次 `cache.hit(exact)` 直接返回首次的"工单 T2000 已创建"——实际第二次**未创建任何工单**。客服/办公等含写操作的场景里，缓存命中=对用户的失实陈述（usage 全 0 掩盖了这一点）。修复：发生过工具调用的 run 不落应答缓存，或由工具标记 no_replay。

9. **失败的审批请求也落一条 outcome=ok 的审批审计** —— 已修复（27d8cfc）【实测】。审批审计在调用 `decide_approval` **之前**落库且 outcome 按请求参数写 `"ok"`（`routers.py:304-316`）。实测：stale `tool_call_id` 的 approve → 409 conflict，但审计表已留下一条 `(ok, approve, process_refund)`；随后真正批准又落一条——同一 run 出现两次"成功批准"。修复：审计移到原子认领成功后，outcome 按实际结果。

10. **会话写路径未全部纳入 `_session_locks`，并发时仍可整表重写** —— 已修复（9f2f24c）【读码】。`_persist_session` 有锁（`runner.py:387-415`），但 `start_run` 的追加写（`:354-355`）与 `rename_session`/`archive_session` 的全量写（`:301-315`）都直接 `save_session` 无锁；后两者持有的是**调用时读出的陈旧全量消息**，与并发 run 交错时触发 `repository.save_session` 前缀不符 → 全表 delete+重写（`repository.py:136-138`），可能把停车 run 刚持久化的协议消息（assistant(tool_calls)/tool 结果）从库里抹掉，直到该 run 收尾合并才恢复——审批恢复/事件重放在窗口期读到残缺协议。修复：所有 `save_session` 调用统一走每会话锁，rename/archive 只更新元数据列。

11. **沙箱监狱 tmpfs 无容量上限，沙箱可耗尽宿主内存** —— 已修复（1166347）【读码】。`sandbox.py:192-198` 三个 tmpfs 挂载（根、/tmp、/dev/shm）均未设 `size=`（默认物理内存一半）。RLIMIT_AS 只约束子进程**地址空间**，tmpfs 页计入 shmem/页缓存；RLIMIT_FSIZE 只限单文件 50MB——沙箱代码可写任意多个 50MB 文件把宿主内存/磁盘耗尽，四重命名空间与 rlimits 都拦不住。修复：`mount -t tmpfs -o size=…`。

12. **http_request 全量读响应体入内存后才截断** —— 已修复（3055c15）【读码】。`builtin.py:270-273`：`response.text` 无大小上限地读完整个 body，`truncate_text(…, max_chars)` 在其后——模型诱导访问大文件（合法公网 URL）即服务端 OOM 面；每跳还各建一个新 client（`:246`），重定向链放大。修复：流式读取 + 字节上限（Content-Length 预检 + 读侧截断）。

## 🟢 低

13. **死配置/死权限残留，第一批「死代码与死配置清点」条目未清完** —— 已修复（8275459）【读码】。grep 证实零消费方：`observability.traces_enabled`（config.py:292）、`audit.log_prompts`（:282）；`context.summary_trigger_ratio` 存进 ContextBuilder 后 `build()` 从未读取（context_engineering.py:125,131——压缩实际只由 keep_last/预算驱动，配置项名不副实）；`agent.parallel_tool_calls`（config.py:187）从未被循环读取（loops.py:224 只读 spec 同名属性）。`permissions.py` 中 `feedback:write`、`trace:read`、`session:own`、`agent:read` 仍定义后无任何 `require` 检查点。todo.md「死代码与死配置清点」条目已勾选完成。

14. **`prompts/agents.yaml` 头注仍写"缓存按文件 mtime 失效"** —— 已修复（1a88ffc）【实测】。文件第 2 行 vs 实现 spec.py:123-139（blake2b 内容指纹）。第二轮低-32⑪ 声称已随文档提交更正，实际未改——"修复无效"清单 +1。

15. **离线 Plan-and-Execute 场景不可用 —— 已修复（ba8f365）：examples/data_analysis.py 输出"专家结果为空，无法汇总，请换个问法或转人工"**【实测】。隔离环境离线运行：DemoLLM 对 plan_execute 步骤消息只回显占位（计划步骤标题全是"…"），步骤内零工具调用（无 SQL、无 Python），`_synthesize` 报专家结果为空。README「五个开箱即用的场景…离线可跑」与 AGENTS「零配置…完整走通全链路」对 data_analysis 不成立（其余四例可跑）。

16. **默认角色无法使用只读 SQL 工具，data_analysis 只对 admin 真实可用** —— 已修复（fad5c1c）【实测+读码】。`sql.py:137` 声明 `permissions=("sql:readonly",)`，而内置 editor/viewer 角色均不含该权限（permissions.py:20-53）。实测 editor 经 API 直调 sql_query → `tool_permission_denied`；黑盒下 data_analyst 的 plan_execute 全程不碰 SQL（演示模型行为）掩盖了这一点。真实模型下 editor 发起的数据分析 run 的 SQL 腿必 403。

17. **`clean_workspace` 零调用方，会话工作区永不清理** —— 已修复（f5cc9ed）【读码】。`sandbox.py:501-510` 定义后全仓无调用（shutdown 也不调）。每会话一个工作区目录 + 上传文件/图表/脚本长期累积，长运行磁盘无界增长。

18. **cli.py 309 语句 0% 覆盖** —— 已修复（a50b65e）【实测】。coverage 报告 `src/myagent/cli.py 309/309 0.0%`——README 三条入门命令（serve/chat/demo）与 eval/eval-compare/audit-purge/kb-reembed/mcp 七个子命令无任何测试。第二轮修过其中三个 bug（audit-purge ">None 天"、mcp probe、子命令组未绑 func），同类回归无网。

19. **`_install_demo_models` 的懒创建工厂仍用 `spec.model` 命名** —— 已修复（312917c）【读码】。`state.py:225` 预填实例如实报 `demo-rules`，但 `:226` 的 `router._factory` 仍 `DemoLLM(model=spec.model)`——当前预填覆盖全部 specs 时工厂不可达；一旦路由表新增 spec（如 refresh-assets 扩展）即复发"离线事件谎报 glm-4-flash"（第二轮中-17 同源，无测试钉住）。

20. **RAG 检索为全库暴力扫描，规模边界未文档化** —— 已修复（391489a）【读码】。`service.search` 每次查询把 KB 全部 chunk（文本+向量）读进内存做 NumPy 余弦（service.py:286-295），无 ANN、无 top-k 下推、无缓存；SQLite 后端本就无向量索引。README 定位"生产级"但「已知边界」一节未提该规模上限（千块级 KB 每查询全量载入）。

21. **run 归属校验 fail-open 模式** —— 已修复（8de1b0c）【读码】。`get_run`/`events`/`cancel`/`approval`/`feedback` 五处均为 `if session and not can_access_session(...)`（如 routers.py:250-252）——session 查不到即**跳过属主检查**。当前 DB 后端 `delete_session` 级联删 run 使该窗口不可达（实测 404），但内存版 `SessionStore.delete_session` 只删会话不删 run（runner.py:158-159），任何换用内存存储的部署（CLI/测试/未来嵌入场景）里"删会话后任意登录用户可读他人 run 全文"。修复：改为 `session is None` 即拒绝，或按 run 记录的 subject 校验。

## 修复优先级建议（已全部完成，每项独立提交）

1. ~~终态不可改写 + 停车取消清理 scratchpad（高-1/2）~~ → 6041aab / 263b363（各自独立成笔并各带"取消后发新消息"/"completed 帧后取消"回归测试）
2. ~~evals 500 回归 + chat 非法 agent 预检（高-4/5）~~ → 12f13a5 / c98090b（默认配置测试与 422 断言均已钉住）
3. ~~审批门 zip 修复 + sanitize 按 id 全历史匹配（高-3/中-6）~~ → ddbf0c4 / 1adb757（"dangerous 调用必须停车"断言已补）
4. ~~输出护栏与流式的次序（中-7）~~ → c0daab5（message.* / run.completed 落库脱敏 + README 流式边界如实声明；todo 第一批中-13 的表述以本条 CHANGELOG 为准）
5. ~~其余中低项~~ → 中-8 0e9c58c、中-9 27d8cfc、中-10 9f2f24c、中-11 1166347、中-12 3055c15、低-13 8275459、低-14 1a88ffc、低-15 ba8f365、低-16 fad5c1c、低-17 f5cc9ed、低-18 a50b65e、低-19 312917c、低-20 391489a、低-21 8de1b0c

## 补遗（2026-11-30 真实 API 回归发现，当日修复）

22. **取消停车 run 后历史留下未闭合的待审批 tool_call，后续 run 的真实模型会把被取消的危险操作重新发起**【实测】。高-1 修复清掉了 scratchpad 恢复快照（真实回归确认生效：新 run 重新走主管决策，`handoffs=[]`），但停车时随会话持久化的 `assistant(tool_calls)` 请求在取消后没有任何结果闭合——后续 run 的模型看到 sanitize 合成的 "(tool result unavailable)" 占位，把被用户取消的退款重新发起并二次停车（实测：supervisor 退款停车→取消→问"259/7 等于几"，真实 GLM 重新发起同参数退款）。deny 路径有闭合消息，cancel 路径没有。修复：`_cancel_parked` 与 deny 同款补 `tool_message("该操作已被用户取消…")`（经每会话锁，失败不影响终态化）。—— 已修复（ff61d8f）
23. **非法评测数据集返回 500 而非 4xx**【实测】。`EvalDataset.load` 的 pydantic ValidationError 未映射——格式错误的评测集请求（真实回归实测）500 internal_error，用户输入错误被当成服务器内部错误。修复：映射为 422 `invalid_input` 信封（含校验明细）。 —— 已修复（3b8249d）

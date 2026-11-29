# myagent 待办清单

> 更新日期：2026-11-29。已完成的核心能力见 README「功能地图」，本文件只记录待办与已知边界。
> 优先级：P1 = 影响生产可用性，P2 = 明显提升质量/体验，P3 = 锦上添花。

## 已完成概览

- LLM 层：OpenAI 兼容流式 Provider、重试/熔断/降级链、模型路由、Embedding（fastembed 本地 BGE / openai 可切换，hash 方案已移除）
- Agent 内核：ReAct / Plan-and-Execute / Supervisor(Handoff) 三种循环，Runner 支持 SSE 事件流、人工审批暂停恢复、预算硬约束、协作取消
- 工具层：RBAC + 风险分级审批门、SSRF 防护 HTTP、沙箱内文件工具、进程隔离 Python 沙箱、只读 SQL、业务工具、MCP 双向桥
- RAG：多格式解析（含扫描版 PDF 自动 OCR）、结构感知分块、混合检索（BM25+向量 RRF）、LLM 重排、引用溯源
- 平台：FastAPI（SSE 对话/审批同流）、SQLAlchemy 异步仓储、审计脱敏、评测框架、Prometheus 指标、Trace、TS/React 控制台、CLI
- 测试：159 离线测试全绿，lint 全绿（覆盖率门槛 78，CI 口径基线 80.2%）

## P1 生产可用性

- [x] **embedding 维度迁移**：检索已按维度过滤异构历史块（降级 BM25），需要提供"一键 re-ingest 受影响文档"的迁移命令，避免模型切换后向量召回静默缺失 —— 已完成：reembed_mismatched + CLI kb-reembed + POST /kb/reembed（ee72151）
- [x] **SQLite 并发锁**：入库（写）与列表/检索（读）并发时可能出现瞬时 500，需要配置 busy_timeout + WAL 模式，或文档明确生产用 PostgreSQL —— 已完成：WAL + busy_timeout=5000 + synchronous=OFF（fc5d06a）
- [x] **会话历史治理**：runner 的 save_session 目前整段重写消息行，长会话下应改为增量 append/裁剪 —— 已完成：save_session 增量写（前缀比对，仅追加尾部新行）（3d43190）
- [x] **限流与配额**：API 层无速率限制，需按 subject 加令牌桶（内存/Redis 两档）与每会话并发 run 上限 —— 已完成：令牌桶中间件 + 每会话并发 run 上限（按非终态 run 数）（acaa358）
- [x] **审计保留期**：audit_log / run_events 只有写入没有清理，需要按 `audit.retention_days` 定期清理任务 —— 已完成：purge_expired + audit-purge CLI + POST /admin/audit/purge + 启动清理开关（bd3c22e）
- [x] **生产配置核查**：production 环境强制非默认 API Key 已有，补：CORS 白名单提醒、DEBUG 禁用、Trace 采样率配置 —— 已完成：production 构造时逐项拒绝不安全配置（弱 key/debug/CORS */审计关/限流关/默认沙箱）（3a0ca96）

## P2 质量与体验

- [x] **多智能体并行 fan-out** —— 已完成：SupervisorLoop fanout 决策 + asyncio.gather 并发 + 单失败降级（31c6641）：主管当前一次只转交一个子代理（最多 3 轮），增加并行派发（如同时问 kb_qa + data_analyst）+ 汇总竞争结果
- [x] **LangGraph 多智能体拓扑** —— 已完成：LangGraphSupervisorAgent（decide→experts→integrate 拓扑）（9d5611b）：适配层目前只有单代理 ReAct 图，补 Supervisor/Handoff 的 LangGraph 对照实现
- [x] **OCR 增强** —— 已完成：rec 整页批量推理（pad 对齐 + 有效宽度截断，20 行 15s→1s）（a218193）+ det 短边按文字密度自适应（缩略图墨迹占比线性插值 736→1280，稀疏页不增开销）+ 扫描件倾斜校正（二阶矩主轴估计角度，0.3°-15° 旋回水平，minAreaRect 语义跨版本漂移故弃用）：
  - [ ] 手写体/艺术字精度有限——评估 PP-OCRv6 larger 档或后接 LLM 纠错（离线无法评估，需真实扫描样本）
  - [x] rec 批量推理（当前逐行调用，一页 20 行约 15s，可合并 batch）
  - [x] det 输入尺寸按页面文字密度自适应（当前固定短边 736）
  - [x] 扫描件倾斜校正（deskew）提升检出率
- [x] **评测扩展** —— 已完成：compare_reports 趋势对比 + GET /evals/{id}、/evals/compare + CLI eval-compare（71d951f）：
  - [ ] customer_service 数据集接入真实模型回归（当前主要离线冒烟；离线无法完成，需真实 API Key + 网络）
  - [x] 评测历史趋势对比 —— 已完成：evals/metrics.py::compare_reports + GET /evals/compare + CLI eval-compare（71d951f，与父项同一提交，子项漏勾）
  - [ ] LLM judge 在真实模型下跑通并校准阈值（当前仅离线验证解析逻辑；离线无法校准，需真实 API Key + 网络）
- [x] **控制台** —— 已完成：评测对比面板、会话重命名、历史工具卡片（02146c4）+ 历史消息工具卡片（assistant(tool_calls) 与 tool 结果按 call_id 合并成卡，success 随消息 metadata 持久化）+ 评测报告持久化（localStorage 保留上次报告 + 点击历史行回看任意一次报告）+ PDF 上传进度条（XHR onprogress）：
  - [x] 历史消息的工具调用卡片渲染（当前工具卡片仅流式阶段显示）
  - [x] 会话重命名入口（后端已有 PATCH，前端缺）
  - [x] 评测报告在页面刷新后保留（当前仅内存态）
  - [x] PDF 上传进度条（fetch 不给上传进度，可改 XHR）
- [x] **Prompt 资产化** —— 已完成：prompts/agents.yaml + 内容指纹热加载 + refresh-assets API（f3e1535；同时钟粒度内同长度重写 mtime/size 均不变，指纹改为文件内容 blake2b）：persona/工具规则当前硬编码在 spec.py，抽到 YAML 可热加载，便于业务调整与评测对比
- [x] **低覆盖模块补测** —— 已完成：tools/business.py 46%→**100%**（订单/退款守卫/工单/邮件/日程/演示库直测）、utils.py 54%→**100%**（extract_json 平衡扫描与修复边界/token 兜底/截断）、server/routers.py 73%→**91.8%**（会话 404/归档、runs 过滤/取消/404、平台信息/记忆、KB 重嵌入/上限、评测详情/对比、运维端点）；测试基线 159→**188**，覆盖率 CI 口径 80.2%→**82.8%**、本机含 OCR 83.6%→**86.2%**；补测顺带揪出并修复两个真实缺陷（/evals/compare 路由遮蔽、停车取消竞态）
- [x] **限流多副本** —— 已完成：`MYAGENT_RATE_LIMIT__REDIS_URL` 启用 Redis 自然分钟固定窗口（SET NX EX 原子建窗 + INCR 原子计数，跨副本共享无需 Lua），不可达 30s 退避回退进程内令牌桶（护栏不承担正确性）；fake redis 双副本共享/降级测试（8b9e768）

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

## 技术债备忘

- [ ] `AgentRunner._cancel_requested` 标志只写不读——"协作式取消"实际只有 task.cancel 一条路径；停车 run 的取消是无声 no-op（只能 approve/deny 收场，测试已钉住该契约），运行中 run 在循环步骤间也不消费该标志。要么接线（循环步骤间检查）要么删除，二选一
- [x] `RateLimiter.snapshot()` 引用不存在的 `_active_runs`（会话并发上限已移到 chat 路由统计非终态 run，本方法成悬空引用，调用即 AttributeError）—— 已完成：改为如实报告各桶 subject 数并补测试（00b0e98）
- [x] pytest `filterwarnings` 全局忽略 DeprecationWarning，会掩盖依赖库废弃信号（当前主要为 jieba→pkg_resources），应收窄为按来源忽略 —— 已完成：改为仅按消息忽略 pkg_resources 一条，其余 DeprecationWarning 重新可见（套件内已验证无其他来源）（8059536）
- [x] token 计数为启发式估算（utils.estimate_tokens），长上下文场景与真实 tokenizer 偏差需量化 —— 已完成：tiktoken o200k_base 精确 BPE 优先，未安装/编码文件不可下载时回退启发式（偏高约 25-45%，保守方向对上下文裁剪安全；偏差量化记录在 utils.py docstring）（142a3d6）
- [x] Supervisor 的 handoff 决策依赖模型输出合法 JSON——已有两次修正重试（纠正模板 + extract_json 修复），弱模型兜底再进一步：两次失败后从原文捞子代理名（单一命中即转交并标记 salvaged，多/零命中保持保守 final:true 降级）
- [ ] 沙箱为进程级隔离（rlimits + 超时 + 环境清洗），强对抗多租户场景需容器/gVisor 加固 —— 依赖部署环境提供容器运行时，代码内无法离线完成
- [ ] `default_models.yaml` 类的模型元数据（定价快照）会过期，考虑定期校准任务

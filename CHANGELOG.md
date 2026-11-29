# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式；条目中的 hash 对应 git 提交。

## [Unreleased]

### Added

- AGENTS.md：AI 编码代理工作指南（离线测试纪律、架构约定、已知坑）。
- OCR 增强：det 短边按页面文字密度自适应（736→1280）；扫描件倾斜校正 deskew（二阶矩主轴估计角度，0.3°–15° 旋回水平，`MYAGENT_OCR__DESKEW` 可关）（b0222b6）。
- 控制台：历史消息渲染工具调用卡片——tool 成功状态随消息 metadata 持久化，前端把 assistant 的 `tool_calls` 与结果按 `call_id` 合并成卡（b6236a7）。
- 控制台：评测报告持久化——上次报告落 localStorage 刷新不丢，点击历史行可回看任意一次报告；PDF 上传改 XHR 带进度条（6002e56）。
- Supervisor 弱模型兜底：handoff 决策 JSON 两次解析失败后从原文中捞子代理名转交（单一命中标记 `salvaged`，多/零命中保守降级 `final:true`）（ffd4999）。

### Fixed

- PromptAssets 热加载指纹由 `mtime_ns+size` 改为文件内容 blake2b——同一时钟粒度内的同长度重写此前检测不到，热加载静默失效（46a4fb2）。
- lint 残留清理（E501/I001/F401/F841/B018，11 处）（77e37e0）。
- 测试警告清零：移除 `test_rate_limit.py` 误标同步测试的模块级 `pytest.mark.asyncio`；显式设置 `asyncio_default_fixture_loop_scope` 消除 pytest-asyncio 弃用告警；OCR 的 PyMuPDF 导入优先用 `pymupdf` 模块名（≥2 的 `fitz` 别名触发 FutureWarning）。
- 补上 pyproject 的 `ocr` extra 定义（onnxruntime/pymupdf/opencv-python-headless）——README 与 parsers.py 报错文案引用的 `pip install 'myagent[ocr]'` 此前实际不可用。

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

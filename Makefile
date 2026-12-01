.PHONY: install dev test test-offline coverage lint format run demo eval clean web-dev web-build web-test web-lint chat

PYTHON ?= .venv/bin/python

install: ## 创建 venv 并安装依赖
	python3 -m venv .venv && .venv/bin/pip install -U pip -i https://pypi.tuna.tsinghua.edu.cn/simple
	.venv/bin/pip install -e ".[dev,rag,data]" -i https://pypi.tuna.tsinghua.edu.cn/simple

dev: ## 安装全部可选依赖（ocr 需另装：权重较大且仅本地可用）
	.venv/bin/pip install -e ".[dev,rag,data,postgres,otel,qdrant,redis,langgraph]" -i https://pypi.tuna.tsinghua.edu.cn/simple

test: ## 全量测试（离线）
	$(PYTHON) -m pytest tests/ -q

test-offline: ## 禁网跑全量测试——阻断非本机连接（黄金法则 1 的机制保障；进程级，见 tests/conftest.py）
	MYAGENT_TEST_NET_BLOCK=1 $(PYTHON) -m pytest tests/ -q

coverage: ## 测试 + 覆盖率报告（来源统一由 pyproject [tool.coverage.run] 提供；fail_under 门禁）
	MYAGENT_TEST_NET_BLOCK=1 $(PYTHON) -m pytest tests/ --cov --cov-report=term-missing -q

lint: ## 代码检查
	$(PYTHON) -m ruff check src tests

format: ## 自动修复
	$(PYTHON) -m ruff check --fix src tests

run: ## 启动 API + 控制台 (127.0.0.1:8000，配置默认监听回环)
	$(PYTHON) -m myagent.cli serve --port 8000

web-dev: ## 控制台前端开发模式 (5173, 代理到 8000)
	cd web && npm run dev

web-build: ## 构建控制台静态资源
	cd web && npm run build

web-test: ## 控制台前端测试（vitest + jsdom）
	cd web && npm test

web-lint: ## 控制台前端检查（eslint）
	cd web && npm run lint

demo: ## 离线一键演示
	$(PYTHON) -m myagent.cli demo

chat: ## 终端对话（默认 general）
	$(PYTHON) -m myagent.cli chat --agent general

eval: ## 运行离线冒烟评测
	$(PYTHON) -m myagent.cli eval datasets/smoke.json --output eval_report.json

clean: ## 清理缓存
	rm -rf .pytest_cache .ruff_cache **/__pycache__ htmlcov .coverage

# ── Stage 1: 控制台前端构建（tsc + vite）─────────────────────────
FROM node:20-slim AS web-builder
WORKDIR /build
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# ── Stage 2: 运行时 ──────────────────────────────────────────────
# 布局约定：app.py 按 parents[3]/web/dist 解析控制台资源、state.py 按 CWD 加载
# prompts/agents.yaml——因此 WORKDIR 必须保持 src/ + prompts/ + web/dist/ 布局并用可编辑安装。
FROM python:3.11-slim
# 追加 OCR 用 rag,data,ocr（权重首次运行按需下载）。
# 注意：注释不能写在 ARG 行内——Dockerfile 会把行内 # 后文本并入参数值
# （审计 P2：不带 build-arg 构建时会装出带注释文本的 extras）
ARG INSTALL_EXTRAS=rag,data
# 与 Makefile 同一约定走清华镜像；海外构建可 --build-arg PIP_INDEX_URL=https://pypi.org/simple 覆盖
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ENV PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY prompts/ ./prompts/
COPY datasets/ ./datasets/
COPY examples/ ./examples/
RUN pip install -i "${PIP_INDEX_URL}" -e ".[${INSTALL_EXTRAS}]"
COPY --from=web-builder /build/dist/ ./web/dist/
# 非 root 运行；只有挂载点 data/ 可写
RUN useradd -m app && mkdir -p /app/data && chown -R app:app /app/data
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"
CMD ["python", "-m", "myagent.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]

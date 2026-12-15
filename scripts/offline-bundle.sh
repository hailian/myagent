#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# 离线交付包（list.md 面试缺口 #16）：docker save 镜像 + 预下载模型权重 +
# compose 打包成 tar——客户环境（无外网/GPU 驱动老旧/存储选型奇怪）一键交付。
#
# 用法（有网机器上执行）：
#   scripts/offline-bundle.sh                          # 默认 tag myagent:latest
#   scripts/offline-bundle.sh myagent:1.2.3            # 指定镜像 tag
#   EXTRAS=rag,data,ocr scripts/offline-bundle.sh     # 含 OCR 权重（体积大）
#
# 产物：dist/myagent-offline_<tag>.tar.gz 内含：
#   myagent.tar            docker save 的镜像（all-in-one，离线 import/load）
#   docker-compose.yml    部署清单（app + 可选 postgres/redis profile）
#   .env.offline          离线默认配置（离线演示模型，零 API Key 可跑）
#   data/                 运行时状态目录（启动即挂），按需预置语料
#   README-offline.md     客户环境差异排查指引
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

IMAGE_TAG="${1:-myagent:latest}"
EXTRAS="${EXTRAS:-rag,data,postgres,redis}"
OUT_DIR="dist"
STAGE="dist/.bundle-stage"

# 权重目录（与 embeddings.py / ocr_ppocrv6.py 的 data/models 约定一致）
MODELS_DIR="data/models"
WEIGHTS=(
  "$MODELS_DIR/fastembed"          # BGE 嵌入（默认嵌入器）
  "$MODELS_DIR/ppocrv6"            # PP-OCRv6 检测/识别权重（OCR 启用时）
  "$MODELS_DIR/reranker"           # cross-encoder 重排权重（rerank=cross_encoder 时）
)

echo "=== 离线交付包：$IMAGE_TAG（extras: $EXTRAS）==="

# ── 0. 前置检查 ─────────────────────────────────────────────────────────────
command -v docker >/dev/null || { echo "✗ 需要 docker（镜像导出）"; exit 1; }
[ -f docker-compose.yml ] || { echo "✗ 缺 docker-compose.yml"; exit 1; }
[ -f Dockerfile ] || { echo "✗ 缺 Dockerfile"; exit 1; }

# ── 1. 构建镜像（INSTALL_EXTRAS 与可选组件 profile 对齐，开箱即用）──────────
echo "→ 构建镜像 $IMAGE_TAG"
docker build --build-arg INSTALL_EXTRAS="$EXTRAS" -t "$IMAGE_TAG" .

# ── 2. 预下载模型权重（README「已知边界」：OCR/重排权重首次运行需联网）──────
echo "→ 收集模型权重（缺的按需生成占位说明，不联网下载——体积与许可由部署方决定）"
mkdir -p "$STAGE/data/models"
for target in "${WEIGHTS[@]}"; do
  name="$(basename "$target")"
  if [ -d "$target" ] && [ -n "$(ls -A "$target" 2>/dev/null)" ]; then
    mkdir -p "$STAGE/data/models/$name"
    cp -r "$target"/. "$STAGE/data/models/$name/"
    echo "  ✓ $name（$(du -sh "$target" | cut -f1)）"
  else
    echo "  · $name 未预置——客户环境启用对应功能时按 README 指引下载（ hf-mirror.com）"
    mkdir -p "$STAGE/data/models/$name"
    printf '该功能权重未随包预置。启用时在联网机器执行：\n  myagent kb-reembed / pip install -e ".[ocr]"\n权重落 data/models/%s/ 后重打包。\n' "$name" > "$STAGE/data/models/$name/README.txt"
  fi
done

# ── 3. 镜像导出 ─────────────────────────────────────────────────────────────
echo "→ docker save $IMAGE_TAG"
docker save "$IMAGE_TAG" -o "$STAGE/myagent.tar"

# ── 4. compose / 配置 / 排查指引 ────────────────────────────────────────────
cp docker-compose.yml "$STAGE/"
cat > "$STAGE/.env.offline" <<'EOF'
# 离线交付默认配置：零 API Key（内置演示模型）即可验证全链路
MYAGENT_ENVIRONMENT=test
# 生产部署覆盖：MYAGENT_ENVIRONMENT=production + MYAGENT_AUTH__API_KEYS='["..."]'
# 数据库：默认 SQLite（data/ 卷内）；生产切 PostgreSQL（先起 postgres profile）
# 沙箱：容器默认 seccomp 下 unshare 不可用，python_execute 退化——
#   外层有 gVisor/Firecracker 时放开；本包显式接受降级：
MYAGENT_TOOLS__SANDBOX_ALLOW_DEGRADED=true
EOF
cat > "$STAGE/README-offline.md" <<'EOF'
# MyAgent 离线部署（客户环境差异排查）

## 一分钟启动
    docker load -i myagent.tar
    docker compose --env-file .env.offline up -d
    # 打开 http://<宿主IP>:8000（compose 默认绑 127.0.0.1，局域网访问改 ports）

## 客户环境三大坑与对策
1. **网络不通**（拉不到公网镜像/权重）→ 本包已含镜像 tar；权重缺的在联网机器
   预下载到 data/models/ 对应目录后重打包，或按各目录 README.txt 指引。
2. **GPU 驱动老旧** → 模型推理走远端 API（配置 MYAGENT_LLM__BASE_URL），本地不
   需要 GPU；OCR 权重是 CPU 推理，无驱动要求。
3. **存储选型奇怪** → 默认 SQLite（data/ 卷内，零依赖）；数据量大或高并发切
   PostgreSQL（compose --profile postgres，先建库再配 MYAGENT_DATABASE_URL）。

## 验证
    curl http://127.0.0.1:8000/health        # → {"status":"ok",...}
    myagent demo                             # 离线演示链路（无需任何 Key）
EOF

# ── 5. 打包 ─────────────────────────────────────────────────────────────────
mkdir -p "$OUT_DIR"
TAG_SAFE="$(echo "$IMAGE_TAG" | tr ':' '-')"
ARCHIVE="$OUT_DIR/myagent-offline_${TAG_SAFE}.tar.gz"
echo "→ 打包 $ARCHIVE"
tar -czf "$ARCHIVE" -C "$STAGE" .
rm -rf "$STAGE"
echo "✓ 完成：$ARCHIVE（$(du -sh "$ARCHIVE" | cut -f1)）"
echo "  交付：docker load -i <包内>/myagent.tar && docker compose --env-file .env.offline up -d"
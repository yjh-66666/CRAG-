#!/usr/bin/env bash
# 拉取代码并滚动重启；健康检查失败自动回滚到上一版
set -euo pipefail

cd "$(dirname "$0")/.."

PREV="$(git rev-parse HEAD)"
echo "[deploy] 当前版本: $PREV"

echo "[deploy] 拉取最新代码..."
git pull --ff-only

echo "[deploy] 构建镜像..."
docker compose build

echo "[deploy] 启动（滚动重启）..."
docker compose up -d

echo "[deploy] 等待健康检查（最多 90 秒）..."
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8080/health >/dev/null 2>&1; then
    echo "[deploy] 健康检查通过，部署完成: $(git rev-parse --short HEAD)"
    exit 0
  fi
  sleep 3
done

echo "[deploy] 健康检查失败，回滚到 $PREV" >&2
git checkout "$PREV"
docker compose build
docker compose up -d
exit 1

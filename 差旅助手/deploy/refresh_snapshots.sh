#!/usr/bin/env bash
# 每日重抓快照：未来 7 天 × 3 条线路
# 用法：./deploy/refresh_snapshots.sh [天数]
# 建议用 cron 每天凌晨执行一次（见 deploy/README.md）
set -euo pipefail

cd "$(dirname "$0")/.."

DAYS="${1:-7}"
ROUTES="${SNAPSHOT_ROUTES:-上海:杭州,南京:长沙,深圳:长沙}"

echo "[$(date -Iseconds)] refresh snapshots: days=${DAYS} routes=${ROUTES}"
docker compose exec -T app python tools/capture_snapshot.py --days "${DAYS}" --routes "${ROUTES}"

echo "[$(date -Iseconds)] done; available dates:"
docker compose exec -T app python -c "import snapshot; print(sorted(snapshot.available_dates()))"

# 重抓后立刻自检：当天仍无快照则返回非零，让 cron 日志能看出失败
if ! docker compose exec -T app python -c "import sys,snapshot; sys.exit(0 if snapshot.warn_if_missing() else 1)"; then
  echo "[$(date -Iseconds)] ERROR: 当天仍无可用快照" >&2
  exit 1
fi
echo "[$(date -Iseconds)] check ok: 当天快照存在"

#!/usr/bin/env bash
# 每日清理 Text-to-SQL（dataengineer）运行数据：删除 N 天前的 trajectory / sessions / save 文件
# 用法：/opt/dataengineer/deploy/dataengineer-cleanup.sh [天数，默认 7]
# 建议 cron 每天凌晨执行一次（crontab 见 deploy/DEPLOY_LOG.md）。需要 root 运行（文件属主是容器内用户）。
# 原理：agent.home=/data/.dataengineer，运行时会话/轨迹都写在它下面，用久了会把磁盘写满。
set -euo pipefail

DAYS="${1:-7}"
ROOT="/opt/dataengineer/data/.dataengineer"

if [ ! -d "$ROOT" ]; then
    echo "[$(date -Iseconds)] ERROR: 目录不存在: $ROOT（挂载点变了？先核对再改脚本）" >&2
    exit 1
fi

RETENTION_MIN=$(( DAYS * 24 * 60 ))
total=0
for name in trajectory sessions save; do
    dir="$ROOT/$name"
    [ -d "$dir" ] || continue
    # 先只列出数量再删：一行一个文件，统计后删除，日志里能看到删了多少
    deleted=$(find "$dir" -type f -mmin +"$RETENTION_MIN" -print -delete | wc -l)
    total=$(( total + deleted ))
    echo "[$(date -Iseconds)] $name: deleted ${deleted} file(s) older than ${DAYS}d"
done

echo "[$(date -Iseconds)] done: ${total} file(s) deleted, data dir now $(du -sh /opt/dataengineer/data | cut -f1)"

#!/usr/bin/env bash
# 一次性写入线上模型密钥，并启用 nginx 站点（:8081，公开访问，无网页密码）。
#
# 密钥由管理员在服务器上交互输入（不回显），不经过聊天记录，也不写任何日志。
# 用法：bash /opt/dataengineer/deploy/setup_secrets.sh
#   - .env 已存在时不会覆盖（换密钥：先 rm .env 再运行）
#   - 重复运行安全
# 前提：腾讯云控制台已放行 TCP 8081。nginx 只 reload 不 restart，不影响另一个站点（:80）。
set -euo pipefail

cd /opt/dataengineer
SITE=/etc/nginx/sites-available/dataengineer
LINK=/etc/nginx/sites-enabled/dataengineer
key_changed=0

if [ -s .env ]; then
    echo ".env 已存在，保持不变（换密钥请先 rm .env 再运行）"
else
    read -r -p "粘贴 DEEPSEEK_API_KEY（输入不回显，回车结束）: " -s key; echo
    [ -n "$key" ] || { echo "密钥为空，退出"; exit 1; }
    ( umask 077; printf 'DEEPSEEK_API_KEY=%s\n' "$key" > .env )
    unset key
    echo "已写入 /opt/dataengineer/.env，权限 $(stat -c %a .env)"
    key_changed=1
fi

# 密钥是启动时注入的，换了 .env 要重建容器才会生效
if [ "$key_changed" = 1 ]; then
    docker compose up -d --no-build
    for _ in $(seq 1 18); do
        [ "$(docker inspect -f '{{.State.Health.Status}}' dataengineer-app-1 2>/dev/null)" = healthy ] && break
        sleep 5
    done
    docker ps --filter name=dataengineer-app-1 --format '容器：{{.Status}}'
fi

# 启用站点：先建软链，配置检查不过就撤掉软链，不 reload
[ -L "$LINK" ] || sudo -n ln -s "$SITE" "$LINK"
if sudo -n nginx -t 2>&1; then
    sudo -n systemctl reload nginx
    echo "nginx 已 reload（未 restart），站点已启用：http://<公网IP>:8081/（公开访问，无需密码）"
else
    sudo -n rm -f "$LINK"
    echo "nginx 配置检查失败，已撤回站点启用，线上服务未受影响" >&2
    exit 1
fi

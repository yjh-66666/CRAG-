# 部署说明（从零到上线）

> 目标：一台 2 核 2G 的云服务器，`docker compose up -d` 一条命令跑通。
> 所有命令可直接复制执行；路径以 `/opt/travel-agent` 为例。

## 0. 买服务器

| 项 | 建议 |
|---|---|
| 配置 | 2 核 2G 起，系统盘 20G+ |
| 系统 | Ubuntu 22.04 / 24.04 |
| 地域 | **国内节点即可**；纯 IP 访问不需要 ICP 备案（备案只与域名绑定） |
| 安全组 | 只开 **22 / 80 / 443**；8080 不对公网开放 |

## 1. 安装 Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER   # 重新登录后生效
docker version && docker compose version
```

### 如果拉取镜像失败（Docker Hub 超时）

```bash
# 方式 A：配置镜像加速（/etc/docker/daemon.json）
sudo tee /etc/docker/daemon.json >/dev/null <<'EOF'
{ "registry-mirrors": ["https://docker.m.daocloud.io"] }
EOF
sudo systemctl restart docker

# 方式 B：拉镜像后打回原名（不改全局配置）
docker pull docker.m.daocloud.io/library/python:3.12-slim
docker tag  docker.m.daocloud.io/library/python:3.12-slim python:3.12-slim
```

## 2. 拉取代码

```bash
sudo mkdir -p /opt && cd /opt
git clone <你的仓库地址> travel-agent
cd travel-agent
```

如果服务器访问 GitHub 不通：在本地打包 `git archive HEAD | gzip > app.tar.gz` 后 `scp` 上传解压，后续升级仍走 `git pull` 时再处理网络。

解压后**必须先修正快照目录属主**，否则容器内的非 root 用户无法写入，启动时快照回填会静默失败（`/health` 的 `snapshot_today` 会是 false）：

```bash
# app 镜像内运行用户是 10001
sudo chown -R 10001:10001 /opt/travel-agent/snapshots
mkdir -p /opt/travel-agent/logs
```

## 3. 配置 `.env`

```bash
cp .env.example .env
chmod 600 .env
vi .env
```

必填项：

| 变量 | 说明 |
|---|---|
| `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` | 模型接口 |
| `AMAP_MAPS_API_KEY` | 高德 Web 服务 key |
| `TOKEN_SECRET` | 登录令牌签名密钥，**生产必填**（`openssl rand -hex 32` 生成） |
| `API_KEY_VALUE` | `/admin/stats` 的访问 Key，务必设置随机值 |
| `MCP_12306_HTTP_URL` | 容器内保持 `http://mcp:8000/mcp` |
| `MCP_AUTOSTART` | 容器内保持 `0`（由 compose 管理 MCP） |
| `RATE_LIMIT_ENABLED` | 生产建议 `1` |
| `FEISHU_WEBHOOK_URL` | 可选，告警 webhook |
| `LLM_INPUT_PRICE_PER_1K` / `LLM_OUTPUT_PRICE_PER_1K` | 成本估算单价 |

> `APP_ENV=prod` 时，缺 `LLM_API_KEY` 或 `AMAP_MAPS_API_KEY` 会**直接启动失败**，这是故意的。

## 4. 启动

```bash
docker compose up -d
docker compose ps                 # app / mcp 都应为 healthy
curl -fsS http://127.0.0.1:8080/health
```

`/health` 关注三项：`mcp_ticket_ping`、`snapshot_today`、`version`。

## 5. 安全组与端口

- 入站只放行 22（限制来源 IP）、80、443
- 8080 只监听 `127.0.0.1`，由 nginx 转发

## 6. 反向代理（纯 IP，无需域名）

```bash
sudo apt install -y nginx
# 若已有默认站点占用 80，先停用：sudo rm -f /etc/nginx/sites-enabled/default
sudo cp deploy/nginx.conf /etc/nginx/sites-available/travel-agent
sudo ln -sf /etc/nginx/sites-available/travel-agent /etc/nginx/sites-enabled/travel-agent
sudo nginx -t && sudo systemctl reload nginx
```

访问 `http://服务器公网IP/` 即可。要点：

- `proxy_buffering off`：否则 SSE 不流式；
- `X-Forwarded-For $remote_addr`：**覆盖**客户端自带的值，防止伪造第一段绕过限流；
- `X-Proxy-Trust: nginx`：应用只在该标记存在时才信任 XFF；
- 读取超时 180 秒，覆盖流式与 LLM 生成。

域名与 HTTPS 属于后续可选项，配置模板见 `deploy/nginx.conf` 末尾附录。

## 7. 快照滚动窗口与定时重抓

快照由真实查询生成，默认覆盖「今天起 7 天 × 3 条线路」，用于实时数据源不可用时兜底。

仓库自带的 `snapshots.seed/` 只是**初始数据**；运行时快照写在 `snapshots/`（已在 `.gitignore`），
**每日重抓结果留在服务器上，不要提交到仓库**。容器启动时若 `snapshots/` 为空会自动从 seed 回填。

```bash
chmod +x deploy/refresh_snapshots.sh
crontab -e
# 每天 04:10 重抓；失败会以非零退出码写进日志
10 4 * * * cd /opt/travel-agent && ./deploy/refresh_snapshots.sh >> /var/log/snapshot-refresh.log 2>&1
```

检查：

```bash
docker compose exec -T app python -c "import snapshot; print(sorted(snapshot.available_dates()))"
docker compose logs app | grep snapshot_missing   # 应为空
```

## 8. 日志、升级、回滚

```bash
docker compose logs -f app --tail 100     # JSON 日志
curl -H "X-API-Key: $API_KEY" http://127.0.0.1:8080/admin/stats

./deploy/deploy.sh    # 拉取 + 构建 + 重启，健康检查失败自动回滚
```

手动回滚：

```bash
git log --oneline -5
git checkout <上一个提交>
docker compose build && docker compose up -d
```

## 9. 常见故障

| 现象 | 排查 |
|---|---|
| `docker compose build` 拉基础镜像超时 | 见第 1 节镜像源方案 |
| app 起不来，日志提示缺少配置 | `APP_ENV=prod` 强校验，补 `.env` |
| 502 / 503 | `docker compose ps` 是否 healthy；`ss -lntp \| grep 8080` |
| 前端不逐字输出 | nginx 是否关闭 `proxy_buffering`；响应头是否有 `X-Accel-Buffering: no` |
| 所有请求 429 | 限流生效；本地调试可把 IP 加入 `RATE_LIMIT_WHITELIST` |
| `/admin/stats` 一直 401 | `API_KEY_VALUE` 未配置或请求头不一致 |
| 告警不触发 | 未配置 `FEISHU_WEBHOOK_URL` 时只打日志：`grep alert_no_webhook` |

## 10. 上线检查

逐项打勾见 [checklist.md](checklist.md)。

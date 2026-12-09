# 上线检查清单

> 在服务器上逐项打勾。命令默认在项目根目录执行。

## 启动前

- [ ] `.env` 已配置：`LLM_API_KEY`、`LLM_BASE_URL`、`AMAP_MAPS_API_KEY`
- [ ] `.env` 权限：`chmod 600 .env`，且确认未被提交（`git status` 不显示）
- [ ] 端口未被占用：`ss -lntp | grep 8080`
- [ ] 磁盘余量：`df -h /` 至少 5 GB

## 快照（降级兜底的前提）

- [ ] 快照目录非空：`ls snapshots | head`，应看到 `出发_到达_日期.json`
- [ ] **当天有可用快照**：
      `docker compose exec -T app python -c "import snapshot; print(snapshot.available_dates())"`
      输出里应包含今天；**不包含则先执行** `./deploy/refresh_snapshots.sh`
- [ ] 启动日志无 `snapshot_missing` 警告：
      `docker compose logs app | grep snapshot_missing`（应为空）
- [ ] 定时任务已配置：`crontab -l | grep refresh_snapshots`

## 启动

- [ ] `docker compose up -d` 两个服务均为 `healthy`：`docker compose ps`
- [ ] `curl -fsS http://127.0.0.1:8080/health` 返回 `"ok":true`
- [ ] `mcp_ticket_ping` 为 `true`
- [ ] 端口只绑本机：`ss -lntp | grep 8080` 显示 `127.0.0.1:8080`

## 功能

- [ ] 首页可直接"游客试用"，无需注册
- [ ] 提问"明天上海到杭州"能返回真实车次
- [ ] 页面显示票价与余票
- [ ] 高德 POI 正常返回，附跳转链接

## 降级

- [ ] 停掉 MCP（`docker compose stop mcp`），同一乘车日查询返回快照，页面显示"抓取于 X / 乘车日 Y"
- [ ] 换一个没有快照的日期，提示"车次数据源暂不可用"，**没有任何伪造车次**
- [ ] 恢复：`docker compose start mcp`，`/health` 的 ping 恢复 `true`

## 安全与暴露

- [ ] 公网只开 80/443（nginx），8080 不对公网开放
- [ ] nginx 已关闭 `proxy_buffering`（否则 SSE 不流式）
- [ ] API Key 未出现在前端代码中（`grep -r "sk-" static/` 应为空）

## 流式与限流（上线必测）

- [ ] 浏览器提问时文字逐段出现（可在 DevTools 看到 `text/event-stream`）
- [ ] 中途刷新页面，`docker compose logs app | grep stream_client_disconnected` 有记录
- [ ] 连续点击 6 次「发送」，第 6 次返回 429
- [ ] `/register` 连点 11 次，第 11 次返回 429
- [ ] `/admin/stats` 带 `X-API-Key` 返回 200，无 Key 返回 401
- [ ] 同一线路 1 分钟内问两次，第二次明显更快（命中缓存，`ticket_cached_at` 有值）

## 改过页面（static/index.html）之后必查

> 2026-12-06 教训：页面脚本里一处字符串被写成跨行，JS 语法错误让整段脚本不执行，登录、注册、游客按钮全部“点了没反应”，全站无法登录。后端接口、健康检查、评测当时全部正常，所以没有被发现。

- [ ] 本机跑 `pytest tests/test_static_page.py`（检查脚本语法、元素引用、按钮是否绑定事件）
- [ ] 浏览器打开首页，**实际点一次**登录或游客试用，确认进入应用（只看 `/health` 不算）
- [ ] 发一句“明天从上海到杭州的高铁，下午出发”，确认文字逐段出现，且出现“推荐班次 Top 5”卡片
- [ ] 点侧栏三个入口，确认页面切换；点“出行记录”里一条，确认能回到那次对话
- [ ] 浏览器控制台（F12）没有红色报错

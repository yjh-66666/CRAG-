# 部署记录

> 服务器：腾讯云 CVM 140.143.132.78，2 核 2G，Ubuntu 24.04（北京），纯 IP 80 端口。
> 本地仓库：`最终版multi agent`，分支 `feat/deploy`，起点 HEAD `2d28ef7`。
> 规则：不读取/不打印 `.env`；每条命令核对输出；卡住即停并记录。

## 第 1 步：推送 GitHub

**目标**：修复失效的 git 代理 → 添加 remote → 推送 `feat/deploy`。

**执行记录**

1. 检查全局代理配置：
   ```
   http.proxy  = http://127.0.0.1:65532
   https.proxy = http://127.0.0.1:65532
   ```
2. 探测常见代理端口 7890 / 7897 / 10809 / 1080 / 8080：
   - 只有 8080 通，但那是本项目的 app 容器，不是代理；
   - 其余端口均未监听。
3. 检查代理进程（clash / v2ray / verge / sing-box / xray / mihomo / nekoray / shadowsocks）：**未运行**。
4. 禁用代理直连测试：
   ```
   git -c http.proxy= -c https.proxy= ls-remote https://github.com/yjh-66666/-Multi-agent.git
   → Failed to connect to github.com port 443 after 2292 ms
   ```

**结论**：代理软件未启动，直连也不通，无法推送。

**卡点**：需要用户打开代理软件（或提供当前代理端口）。

**待办（用户操作后继续）**：
- 重新探测端口 → 设置 `git config --global http.proxy http://127.0.0.1:<端口>`（https 同理）
- `git remote add origin https://github.com/yjh-66666/-Multi-agent.git`
- `git push -u origin feat/deploy`（仅此分支，不动 main，不 force）
- 在 GitHub 上确认分支可见

## 第 2 步：服务器免密登录（待开始）

## 第 3 步：服务器装环境（待开始）

## 第 4 步：上传代码并启动（待开始）

## 第 5 步：nginx（待开始）

## 第 6 步：定时任务（待开始）

## 第 7 步：公网验收（待开始）

## 第 8 步：收尾（待开始）

### 构建卡住：容器内 DNS 失败（2026-12-05 23:xx）

**现象**：`docker compose build` 运行 19 分钟，停在 MCP 镜像的 `pip install mcp-server-12306`，进程 CPU 为 0。

**定位**：构建容器内 DNS 解析失败——该网络命名空间里 `getent hosts pypi.org` 无结果；容器 `resolv.conf` 指向宿主机的 `127.0.0.53` stub，而 stub 在容器内不可达。宿主机解析正常，上游 DNS 为 `183.60.83.19` / `183.60.82.98`。

**处理**：
1. 中断当前构建；
2. `docker-compose.yml` 的 app、mcp 两个 `build:` 下增加 `network: host`，让 RUN 步骤使用宿主机网络；
3. 两个 Dockerfile 的 pip 命令加 `--timeout 30 --retries 2`；
4. 镜像源改为 `ARG PIP_INDEX_URL`（默认官方源，不写死），compose 的 `build.args` 传腾讯云内网源 `http://mirrors.tencentyun.com/pypi/simple`。

**规则**：重建时任何一步超过 5 分钟无日志增长即停下报告。

### 重建：HTTP 源被 pip 拒绝 → 改 HTTPS 源

- 首次重建报 `No matching distribution found for mcp-server-12306==0.5.0.post20261201`。
- 排查：腾讯内网源页面里**确实有**该版本；真实原因是 pip 拒绝从 **HTTP** 源安装（视为不可信）。
- 处理：`PIP_INDEX_URL` 改为 `https://mirrors.tencentyun.com/pypi/simple`（HTTPS 可用）。
- 结果：`travel-agent-mcp` 255MB、`travel-agent-app` 338MB 均构建成功。

### 第 4 步进度：等待用户上传 .env

- 代码已解压到 `/opt/travel-agent`，两个镜像已构建。
- 服务器上 `.env` **不存在**（ENV_MISSING），按约定需由用户 scp 上传，我不读取/不打印。
- 待 `.env` 到位后：追加 `TOKEN_SECRET`、`API_KEY_VALUE`、`APP_ENV=prod`（只输出变量名），再 `docker compose up -d`。

### 快照目录权限坑（2026-12-06 00:35）

- **现象**：容器 healthy，但 `/health` 的 `snapshot_today=false`、`snapshot_dates=0`，日志 `snapshot_missing`。
- **原因**：`snapshots/` 由宿主机 `ubuntu(1000)` 创建，权限 `775`；容器内应用用户 `appuser(10001)` 不在该组，**无写权限**。启动时 `ensure_seed()` 把 `snapshots.seed/` 回填到 `snapshots/` 全部失败，且逐文件失败被静默跳过，只留下 `snapshot_missing` 警告。
- **修复**：`sudo chown -R 10001:10001 /opt/travel-agent/snapshots` 后 `docker compose restart app`。
- **结果**：`snapshot_today=true`、`snapshot_dates=7`。
- **已写进 `deploy/README.md`**：解压后必须先 chown，再启动。

### 页面脚本语法错误导致全站无法登录（2026-12-06 12:41 – 17:25）

- **现象**：登录、注册、游客按钮点击无反应；nginx 日志里浏览器加载首页后没有任何 POST 请求。
- **原因**：提交 `908ccad` 改 Top 5 展示时，`static/index.html` 内联脚本有 3 处单引号字符串被写成跨行，整段脚本语法错误而不执行，事件绑定没有运行。之后三次部署都只验收了后端，没有检查页面。
- **修复**（`7684126`、`9d43fa2`）：重做页面为侧栏结构（行程规划 / 出行记录 / 个人中心），改用流式接口逐字输出；新增启动自检横幅和统一的交互入口，任何点击出错都有提示。
- **配套后端改动**：`/api/plan/stream` 的 `data` 事件补充 `top_trains`、`depart_window`、`window_relaxed`、`ticket_note`。
- **防止复发**：新增 `tests/test_static_page.py`（脚本语法检查、`$id()` 引用的元素必须存在、每个按钮必须绑定事件）。全量测试 62 passed。
- **验证方式**：先用新镜像起一个临时数据库的预发布容器，在真实浏览器里逐项点击 39 项全部通过，再切换线上；线上再发一次真实流式请求确认。
- **部署细节**：`/opt` 对 ubuntu 不可写，压缩包先传到家目录再解压；`snapshots/` 属主是 10001，解压要用 `sudo tar`。

### 输出版面重排：推荐置顶、车次进表格（2026-12-06 17:40 – 18:40）

- **改动**：页面上半区为推荐班次 Top5 + 推荐住宿，中间是短正文，下方是其余车次表格（默认 15 行，“再看 15 条”分页展开）、美食景点、数据说明；不再有“查看全部 N 趟”。
- **配套后端**：`/api/plan/stream` 在 `plan_assemble_agent` 完成时即推送 `data`（只推一次），推荐卡片先于正文到达；`summarize()` 只向模型发送精简数据（Top5 + 前 15 条），提示词改为“结论/住宿/提醒”三段、禁止逐条罗列；`messages` 表增量增加 `meta` 列（老库自动迁移），助手消息携带方案，重新打开会话仍能看到卡片和车次表。
- **验收中额外修掉两个问题**：手机窄屏下顶栏把页面撑宽 14px（≤480px 隐藏品牌文字与头像）；游客登录后立刻发送，会话加载完成时会把正在输出的消息清掉。
- **提交**：`5d36027` → `9458a3f` → `19e0b5e`（线上）。
- **测试**：容器内全量 65 passed、1 skipped（node 语法检查在容器里跳过，已在本机执行）；真实浏览器预发布验收 50 项全部通过（含刷新后卡片仍在、输出中点“停止”、390/360 两种手机宽度）。
- **线上验证**：经 nginx 的真实流式请求——`data` 1.86s、首字 2.23s、结束 2.83s，Top5 带票价，正文 164 字，助手消息落库 `meta.plan`（车次留前 60 条）。
- **遗留**：线上有一个本次验收用的临时账号 `guest_verify_81ff03a5`，7 天后应用重启时由游客清理逻辑自动删除；此前遗留的 `uitest_`/`uiverify_` 账号仍需手动清理。

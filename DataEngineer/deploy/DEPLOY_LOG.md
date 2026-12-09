# Text-to-SQL（data_engineer）线上部署记录

- 站点：`http://140.143.182.78:8081/`，**公开访问、无网页密码**（站长决定）。
- 上线时间：2026-12-07 00:35（北京时间），代码版本 `feat/deploy` 分支（提交链见文末），未 push。
- 同机另一个站点（差旅助手，:80）全程未受影响；nginx 只做过 reload，没有 restart。

## 1. 结构

```
浏览器 ──:8081──> nginx（限速 /api/v1/ 20 次/分钟/IP，直接提供前端静态文件）
                      │ 127.0.0.1:8082
                      └──> 容器 dataengineer-app-1（FastAPI，dataengineer --web，内存上限 1GB）
                               │ 挂载（只读）
                               ├── /opt/dataengineer/conf/agent.yml            模型/数据源配置（密钥用 ${DEEPSEEK_API_KEY} 占位）
                               ├── /opt/dataengineer/conf/project-config.yml   “当前模型”= deepseek / deepseek-chat
                               ├── /opt/dataengineer/web_assets/               前端 4 个文件（nginx 同目录对外提供）
                               └── /opt/dataengineer/data/                     向量模型(data/hf)、向量索引、SQLite 样本库(444 root，只读)
```

密钥只存在于 `/opt/dataengineer/.env`（权限 600），由 compose 在启动时注入容器，不进镜像、不进仓库、不写日志。

## 2. 日常操作（都在服务器上执行，先 `cd /opt/dataengineer`）

| 要做的事 | 命令 |
|---|---|
| 看状态 | `docker compose ps`（应为 healthy） |
| 看日志 | `docker compose logs --tail 200` |
| 重启 | `docker compose restart`（或 `docker restart dataengineer-app-1`），约 25–35 秒恢复 |
| 停 / 起 | `docker compose down` / `docker compose up -d --no-build` |
| 改配置（agent.yml、当前模型） | 改 `conf/` 下文件后 `docker compose up -d --no-build`（会重建容器） |
| 换密钥 | `rm .env` 后运行 `bash deploy/setup_secrets.sh` 重新输入 |
| 改代码后上线 | 新代码包解压到本目录 → `docker compose build`（依赖层有缓存时约 20 秒，全量 4–6 分钟）→ `docker compose up -d --no-build` |
| 回滚 | 解压上一版代码包，重复上一行 |
| 验收 | 本机：`node deploy/browser_check.js http://140.143.182.78:8081/ <profile目录> <截图路径> "<问题>"`，全部 PASS 才算通过 |

服务器重启后容器会自动拉起（`restart: always`）；nginx 已是 enabled，站点配置在 `/etc/nginx/sites-available/dataengineer`（软链在 sites-enabled）。

## 3. 文件位置

- `/opt/dataengineer/`：代码（git archive 解压）、`conf/`、`web_assets/`、`data/`、`.env`、`docker-compose.yml`。
- `/etc/nginx/sites-available/dataengineer`：站点配置，源文件是仓库里的 `deploy/nginx.conf`；改完 `sudo nginx -t && sudo systemctl reload nginx`。
- `/etc/cron.d/dataengineer-cleanup`：每天 03:50 以 root 运行 `deploy/dataengineer-cleanup.sh`，删除 7 天前的 trajectory/sessions/save，日志 `/var/log/dataengineer-cleanup.log`。
- nginx 日志：`/var/log/nginx/dataengineer.{access,error}.log`。

## 4. 上线时实际修掉的问题（本机看不出来、上线才暴露）

| 现象 | 原因 | 修法 |
|---|---|---|
| 镜像缺网页模板，web 模式启动即报错 | `pyproject` 的 package-data 没列 `*.html`，本机是可编辑安装所以没暴露 | 补声明（ef5fe17） |
| 密钥到位后仍报 `No active LLM model configured` | “当前模型”记在项目目录的 `.dataengineer/config.yml` 里，镜像里没有 | 仓库加 `deploy/project-config.yml`，compose 只读挂到 `/app/.dataengineer/config.yml`（5d4a7fb） |
| 第一次模型调用后整轮失败：`InputTokensDetails ... cache_write_tokens Field required` | 本机 site-packages 里 `openai/types/responses/response_usage.py` **被手工改过**（把必填改成默认 0），干净安装没有这个改动；`openai`/`openai-agents`/`litellm` 共 3,334 个文件只有这一个和本机不同 | 在 `dataengineer/models/sdk_patches.py` 加运行时补丁 `patch_openai_usage_details()`，不依赖手改 site-packages（ed36f44） |
| 页面把接口请求发到 `:80`（另一个站点），全部 404 | nginx 用 `$host` 透传，丢了 `:8081` 端口，页面按它拼接口地址 | 改成 `$http_host`（eafe7e8） |
| 提问返回 422，页面报“请求失败” | 仓库引用的 unpkg 地址不带版本号，下到的是 `@datus/web-chatbot` 2.0.0（10 月发布），请求体格式比本后端新 | 固定为与本后端匹配的 **1.1.4**，哈希记在 `deploy/web_assets.sha256`（eafe7e8 / 8a97255） |
| 回复下方“执行结果”页签报 `You can only execute one statement at a time` | 页面把代码块里的 SQL（结尾带换行）原样再执行，SQLite 拒绝 `;\n` | `/sql/execute` 执行前 `strip()`（eafe7e8） |

## 5. 验收结果（2026-12-07 00:30–00:35）

- 真实浏览器（无头 Chrome，屏蔽全部外网域名）11 项全部 PASS：页面 200、0 个外部依赖、无 4xx/5xx、无脚本异常、4 个前端文件本站提供、提问 → 回复含 SQL 与结果表、结果区无报错。截图：`D:\yang\界面截图\dataengineer_线上首页_含提问{,_顶部}.png`。
- 提问耗时约 10 秒，一次提问约 5 次模型调用、输入约 5 万 token（其中约 4 万命中缓存）。
- 限速：连续 30 次请求，前 11 次 200，后 19 次 429。
- 只读：容器内对样本库 `UPDATE` 被拒绝（`attempt to write a readonly database`）。
- 重启：`docker restart` 后约 25 秒恢复 healthy；`restart=always`，内存上限 1GB，空闲约 270MB。
- 隐藏文件：`/.env` 经 nginx 访问返回 403。
- 差旅助手：全程 80 端口 200，两个容器 healthy，nginx 主进程未重启。

## 6. 已知事项 / 遗留

- **网页聊天走的是 `chat_agentic` 通用 Agent 链路，不是 CLI 里的 planA 判官工作流**（上线前未选，按“先按现状上线”处理）。要在网页上用判官链路需要另行开发。
- 站点无密码、纯 HTTP：任何人都能提问并消耗 DeepSeek 额度，唯一的闸门是每 IP 每分钟 20 次的限速。想收紧时在 `deploy/nginx.conf` 加回 `auth_basic` 两行并建密码文件即可。
- 换前端版本必须同时改 `deploy/web_assets.sha256` 并核对版本与本后端匹配；浏览器会缓存前端文件 7 天，换版本后验收要用新的 profile 目录。
- 前端资源 URL 不要用无版本号的 unpkg `latest`。
- 本机 `site-packages/openai/.../response_usage.py` 仍是手改状态，已不影响线上；该改动现已由仓库内补丁覆盖，可择机还原本机文件以验证补丁。
- `requirements.txt` 是区间，镜像用 `constraints.txt` 锁定到验证通过的版本；升级依赖需同步更新 constraints 并重跑测试。

## 7. 分支提交链（feat/deploy，main 未动，未 push）

142d307 → 58b178f → 2842f6c → 832272c → ef5fe17 → 29402dd → 0377492 → cba0e7c → 5d4a7fb → ed36f44 → eafe7e8 → 8a97255

## 8. 2026-12-08 多租户 M5 上线（m9）

- 镜像：`dataengineer-app:0.3.0-m9`（ID f34e2fe5f9b7）
- 线上 app 已从 0.2.6 切到 m9；MySQL 租户库 `dataengineer_prod`；旧数据不迁移。
- 切换命令（在 `/opt/dataengineer`）：
  `sudo docker compose -f docker-compose.yml -f docker-compose.m9.yml up -d app`
- 回滚命令：
  `sudo docker compose up -d app`
  （基础 compose 仍是 0.2.6；挂载原始 `conf/agent.yml`，不需要恢复配置）
- 线上 `conf/agent.yml` 全程未改；m9 通过 override 挂载 `/opt/dataengineer-staging/conf/agent.yml.m9`（含 `agent.api.auth_provider`）。0.2.6 没有多租户模块，不能加载带 auth_provider 的 agent.yml；新方案用 override 隔离，回滚只走基础 compose。
- nginx：`dataengineer_api` zone 改名为 `dataengineer_write`；GET 查询桶 120r/m，写请求 20r/m；上传路径 52m。`limit_req` zone 改 key 不能 reload，必须重启或改名；本次用改名 + reload，worker 已更换。
- 验证：注册/登录/`/me`、CSV 上传 ready、提问文字回答、剩余 3→2、公网浏览器完整流程、2.2MB 上传 202、travel :80 200、无 Traceback。
- 演示账号：`demo`（user_id 10），已预置 `biz_ecommerce.sqlite`（8 表，ready，已设为当前）；密码不写入仓库，由管理员单独保管。
- 备份：`/opt/backups/m5_20261208-0011`（切换前最终备份）；另有 `...0001`、`...2209`。
- 新文件（版本化副本）：`deploy/agent.yml.m9`、`deploy/docker-compose.m9.yml`；实际运行文件在 `/opt/dataengineer-staging/conf/agent.yml.m9` 和 `/opt/dataengineer/docker-compose.m9.yml`。
- 已知注意：清理测试数据时不要重置 AUTO_INCREMENT 后复用旧 project ID；运行中的应用有 LanceDB/u*_d* 缓存，复用会报 `_versions` 缺失。生产 ID 单调递增不会遇到。

## 9. 2026-12-08 m10 修复：多租户 DBManager 连接串用

- 现象：切换数据库后聊天仍读第一张 `orders_csv`，即使顶部当前库是 `demo_shop.sqlite`。
- 根因：`db_manager_instance()` 的 CLI 缓存键是 `frozenset(configs.keys())`；所有租户的 datasource 名都是 `tenant`，命中同一个 DBManager。
- 修复：缓存键改为包含 datasource 名和 `DbConfig` 的 type/uri/host/port/username/database/schema/warehouse/catalog/logic_name/default/extra；上限 128。
- 镜像：`dataengineer-app:0.3.0-m10`；切换：`docker compose -f docker-compose.yml -f docker-compose.m10.yml up -d app`；回滚：`docker compose up -d app`。
- 验证：测试账号先上传 orders.csv、再上传 demo_shop.sqlite 并切换；第二次提问正确返回 demo_shop 的城市/状态（北京 7257、杭州 6999、上海 1553、广州 447，合计 16256），不再读 orders_csv。
- 备份：`/opt/backups/m5_20261208-0057`。
- 线上 `conf/agent.yml` 仍未改；m10 继续挂载 `agent.yml.m9`。

## 10. 2026-12-08 B1：会话归属/改名/ATTACH 拦截（m11）

- 镜像：`dataengineer-app:0.3.0-m11`。
- `chat_sessions` 表：session_id、user_id、title、scope_db_id、created/updated；默认 scope 为空（全部库，B2 使用）。
- `chat/stream` 增加会话归属校验：他人 session_id → 404「会话不存在」；本人新 session 自动登记。
- 新增 `PATCH /api/v1/chat/sessions/{session_id}` 改名接口；他人会话 404。
- `read_query` / `execute_ddl` / `execute_write` 增加 ATTACH/DETACH 显式拦截。
- 切换：`docker compose -f docker-compose.yml -f docker-compose.m11.yml up -d app`；回滚到 m10：`-f docker-compose.m10.yml`；最终回滚：`docker compose up -d app`。
- 验证：A 会话 B 查/问/改名均 404；A 改名 200；B 新会话正常（5 个客户）；ATTACH 诱导被拒绝；guard 直接返回 `ATTACH/DETACH is not allowed`。
- 备份：`/opt/backups/m5_20261208-0143`。
- 旧会话/旧历史保留只读，未迁移；新会话从 m11 起登记。

## 11. 2026-12-08 B2+B3 后端：会话 scope、全表提示词、多库 ATTACH（m13）

- 镜像：`dataengineer-app:0.3.0-m13`；线上 app 已从 m11 切到 m13。
- 新增 `SessionServiceDep` + `X-Session-Id`：按会话 scope 构建服务；NULL=本人全部 ready 库，非空=该库；会话目录固定 `u<uid>`，改 scope 不丢历史。
- `chat/stream` 严格 404：session_id 不在 chat_sessions 或不属于当前用户 → 404；新增 `POST /chat/sessions`、`PATCH /chat/sessions/{id}/scope`、`GET /chat/sessions/registry`。
- 不做用户级表目录/按表检索：按 scope 读取每库 `sqlite_master/PRAGMA`，全部表结构直接注入 `chat_system_1.2.j2`；上限 30 表 / 20000 字符，超限提示手动指定库。
- 多库执行：`MultiSQLiteConnector` 只 attach 服务端清单内、本人、ready 的文件，只读；别名 `db_<db_id>`；保留 ATTACH/DETACH 拦截。
- used_tables：SQL 解析后在回答末尾由服务端追加“本次使用表：db_x.table, ...”；过滤 `sqlite_*`。
- 切换：`docker compose -f docker-compose.yml -f docker-compose.m13.yml up -d app`；回滚 m11：`-f docker-compose.m11.yml`；最终回滚：`docker compose up -d app`。
- 备份：`/opt/backups/m5_20261208-1150`。
- 线上 V1–V12：16/16 PASS（跨库 JOIN、全库默认、会话 scope、历史隔离、删除语义、配额、隔离、ATTACH 拒绝、30 表 4.2s）。
- `demo`/`yjh` 保留；V 测试账号已清理。UI（会话列表/scope 选择/过程折叠）尚未做，等用户确认。

## 12. 2026-12-08 B4 界面（m15）

- 镜像：`dataengineer-app:0.3.0-m15`；线上已从 m14 切到 m15。
- 界面：会话列表（新建/切换/改名/删除）、范围下拉（默认自动全部库、可缩到一个库）、思考过程灰色折叠、Markdown/表格/代码、历史回放、used 表提示。
- 修复空会话（尚未提问）删除时的归属校验：chat_sessions 行可作为归属依据。
- 公网浏览器验收：会话 1→2、范围选项 1→3、thinking/answer/used 均存在、scope 切换成功、改名/删除成功、历史回放有内容、无页面异常。
- 切换：`docker compose -f docker-compose.yml -f docker-compose.m15.yml up -d app`；回滚 m14：`-f docker-compose.m14.yml`；最终回滚：`docker compose up -d app`。
- 备份：`/opt/backups/m5_20261208-1455`。
- `demo`/`yjh` 保留；B4 测试账号已清理。

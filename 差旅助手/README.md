# 差旅规划 Multi-Agent 助手（LangGraph + MCP）

订一趟行程，信息在三个互不相通的地方：12306 查车次余票、地图找住吃玩、自己比价排序；余票和时刻还一直在变。

而大模型**不知道实时余票**——它一旦编出一趟车，用户是会照着去买票的。所以这个项目的定位不是「生成行程文案」，而是：

**接真实数据 + 说清来源 + 拿不到就明说。**

## 在线地址

- 演示站：`http://140.143.182.78/`（IP 直连，暂无 HTTPS；与另一站点共用同一台 2G 服务器）
- 健康检查：`GET /health`，管理统计：`GET /admin/stats`（需 `X-API-Key`）

## 架构

```
客户端（static/index.html）
   │  POST /chat_plan（一次性）  /  POST /api/plan/stream（SSE）
   ▼
FastAPI 接入层
   ├─ 限流：IP 5 次/分、50 次/日；注册登录 10 次/小时；流式并发 2
   ├─ 观测：JSON 日志 + /admin/stats（P50/P95、token、成本）
   └─ 安全：Token 7 天过期、X-API-Key、CORS 同源默认
   ▼
LangGraph 编排层（9 节点 + 条件边）
   ├─ 缓存：车次 15 分钟 / POI 1 天，单飞 + 抖动 + 空结果 1 分钟
   ├─ 降级：超时 5s + 重试 1 次 → 同日快照 → 明示不可用（零伪造）
   └─ 上游串行化：对 12306 调用 ≤1 次/秒
   ▼
接入层
   ├─ 12306 MCP（第三方 MIT，容器内常驻）
   └─ 高德 Web API（POI）
```

## 项目定位

- 输入：一句口语化需求，如「后天从南京到长沙，便宜点，顺便推荐酒店」
- 输出：车次 + 余票 + 票价 + 目的地 POI 的可核验行程
- 失败：数据源不可用时**显式降级**，不生成任何伪造数据

## 编排：9 节点 + 四层分工

```
表达层    LLM 把结构化结果说成人话，并标注数据来源
编排层    LangGraph 9 节点 + 条件边（缺信息只追问缺的那一项）
接入层    MCP 接 12306（第三方开源）+ 高德 HTTP API
治理层    Skill 注册表：工具说明成文档，进程按需拉起 / 空闲回收
```

节点链路：

```
意图识别 → 槽位填充 ─┬→ 澄清（缺槽位）
                     └→ 行程构建 → 票务 → 排序 → POI → 汇总 → 回复
```

每个节点独立计时与异常隔离，单节点失败不影响整体状态传递。

## 核心能力

### 1. 多轮澄清，而不是硬猜

槽位缺失时经条件边只追问缺项（只缺日期就只问日期），会话经 `conversation_id` 持久化，补一句即可继续。

意图抽取规则优先，只有「后天」「三个人」这类模糊说法才调用一次 LLM。

### 2. 真实数据接入

- 接入第三方开源 12306 MCP（MIT），自研 JSON-RPC 2.0 客户端：握手 / `mcp-session-id` / 工具名映射 / 响应解析 / 熔断
- 票价通过官方票价接口一次取回全区间各席别，而不是逐车次查询
- 高德实时检索酒店、美食、景点，附跳转链接

### 3. 不造假降级

| 情况 | 行为 |
|---|---|
| 12306 不可用 | 返回空，并明确告知「数据源不可用」，**绝不编造车次** |
| 高德不可用 | 不返回地点，不拼模板地名 |
| 超出 15 天预售期 | 明示「尚未放票，最远可查 X 日」 |
| 傍晚查「今天」 | 自动改查次日，并在回复中说明 |

### 4. 工具治理与按需拉起

- Skill 注册表：正文按需加载，上下文只常驻元数据
- MCP 进程首次调用冷启动，空闲自动回收（`McpProcessManager`）

## 实测结果

| 指标 | 结果 |
|---|---|
| 全真实数据评测 | **16/16**，均值约 2.5 s |
| 数据源断开对照 | **5/16**，11 条失败全部为「未返回车次」，**零伪造** |
| 冷启动（spawn → health） | **1.5 s**（含首个真实查票 2.4 s） |
| 热调用 | **0.64–0.75 s** |
| 空闲回收 | 进程 **1 → 0**，驻留内存 **62 MB → 0** |
| 接入治理后评测 | 仍 **16/16**，均值延迟仅 +95 ms |

## 流式接口 `POST /api/plan/stream`

请求体与 `/chat_plan` 相同。响应为 `text/event-stream`，每条事件带递增 `id`（seq）：

| event | data | 说明 |
|---|---|---|
| `status` | `{"node": "ticket_agent"}` | 进入某个节点；只含节点名，不含提示词或模型思考 |
| `token` | `{"text": "..."}` | 文本片段，按到达顺序拼接即最终回复 |
| `data` | `{"source": "12306-mcp", "captured_at": "", "ticket_date": null, "all_trains": [...], "tips": [...]}` | 结构化结果；快照时 `source=snapshot` 并带抓取日与乘车日 |
| `error` | `{"code": "stream_failed", "message": "..."}` | 错误码 + 用户可读文案 |
| `done` | `{"conversation_id": "...", "chars": 564}` | 结束 |
| `: ping` | — | 10 秒无事件时发送的 SSE 注释心跳 |

- 客户端断开时服务端会取消生成并记录 `stream_client_disconnected`，LLM 流式循环检测到取消后停止取数
- LLM 流式超时：连接 5s、首片段/片段间空闲 30s，失败重试 1 次后走模板兜底
- 写入会话历史的文本 = 推送给前端的片段拼接结果

## 快速开始

```bash
pip install -r requirements.txt
cp .env.example .env   # 填 LLM / 高德 key，以及下面几个开关
```

关键环境变量：

| 变量 | 作用 | 默认 |
|---|---|---|
| `MCP_12306_HTTP_URL` | 12306 MCP 地址 | `http://127.0.0.1:8000/mcp` |
| `MCP_AUTOSTART` | `1` 按需拉起 MCP，`0` 需手动常驻 | `1` |
| `MCP_SERVER_PYTHON` | 拉起 MCP 用的解释器（依赖装在该环境） | 当前解释器 |
| `AMAP_MAPS_API_KEY` | 高德 Web 服务 key | — |
| `LLM_API_KEY` | 大模型 key | — |

启动：

```bash
# 应用（默认 8080；12306 MCP 占 8000，按需自动启动）
uvicorn main:app --port 8080
```

手动启动 MCP（`MCP_AUTOSTART=0` 时需要）。MCP 服务是第三方开源项目（MIT），**未随本仓库提供**，首次使用先克隆：

```bash
git clone https://github.com/drfccv/mcp-server-12306.git
pip install -e ./mcp-server-12306

cd mcp-server-12306
set PYTHONPATH=src
python -m mcp_12306.server
```

## 评测

```bash
# 全真实数据
python eval_runner.py --dataset eval_dataset.v3.jsonl --output eval_report.live.json

# 降级对照：把数据源指向死端口
set MCP_12306_HTTP_URL=http://127.0.0.1:9/mcp
python eval_runner.py --dataset eval_dataset.v3.jsonl --output eval_report.mcpdown.json

# 单测
python -m pytest tests_api.py -q
```

## 目录结构

```
main.py              # FastAPI 入口与依赖装配
workflow.py          # LangGraph 9 节点编排
skills.py            # 意图 / 票务 / 高德 / 排序 / LLM 总结
skill_registry.py    # Skill 元数据注册与路由
mcp_manager.py       # MCP 进程懒启动与空闲回收
skills/*.md          # Skill 说明（怎么用、输出契约、失败处理）
storage.py           # SQLite 会话持久化
eval_runner.py       # 离线评测
web/                 # 演示页面
mcp-server-12306/    # 第三方 MCP 服务（MIT，见其仓库 LICENSE）
```

## 开源组件

| 组件 | 用途 | 协议 |
|---|---|---|
| [FastAPI](https://fastapi.tiangolo.com/) | HTTP 服务 | MIT |
| [LangGraph](https://github.com/langchain-ai/langgraph) | 节点编排 | MIT |
| [mcp-server-12306](https://github.com/drfccv/mcp-server-12306) | 12306 数据接入（第三方，非官方） | MIT |
| 高德地图 Web 服务 | POI 检索 | 商业 API |

> 12306 没有面向个人的开放 API；本项目接入的是第三方开源 MCP，不做订票、不碰账号凭证。

## 局限（如实说明）

- 12306 MCP 是**第三方开源项目**，不是 12306 官方；12306 没有面向个人的开放 API
- 应用进程仍需常驻，能按需回收的只有 MCP 数据源进程
- 16 条为自建评测集，100% 只说明常见说法在真实数据下跑通，不代表线上准确率
- 车次、票价、余票随真实时间变化，复现时数字会对不上，属正常现象
- 登录 token 为演示用简化实现，非 JWT

## License

见仓库 LICENSE。第三方组件 `mcp-server-12306` 遵循其自身 MIT 协议。

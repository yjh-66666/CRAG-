# Multi-Agent 差旅规划系统 —— 项目介绍

## 一、项目概述

一个基于 **LangGraph 多智能体编排**的智能出行规划系统。用户只需用自然语言说出出行需求（如"帮我查南京到长沙后天的高铁"），系统自动完成意图理解、槽位填充、车次查询、智能排序、周边推荐（酒店/美食/景点），最终返回结构化的出行方案。

**技术栈**：Python 3.11 | FastAPI | LangGraph | Pydantic | SQLite | Redis（可选） | 12306 MCP | 高德地图 API | DeepSeek LLM

**核心亮点**：
- 9 节点 LangGraph 状态图编排，确定性路由
- 接入第三方 12306 MCP Server（7 个工具，MCP 2025-03-26 协议），自研 JSON-RPC 客户端
- LLM + 规则双通道意图识别
- 全链路真实数据：车次/票价来自 12306，POI 来自高德，总结来自 DeepSeek；任一数据源不可用时**明确报降级、不伪造数据**

---

## 二、系统架构总览

```
┌──────────────────────────────────────────────────────────────┐
│                      FastAPI 服务层                           │
│  /register  /login  /chat_plan  /plan_trip  /conversations   │
└──────────────┬───────────────────────────────────────────────┘
               │
┌──────────────▼───────────────────────────────────────────────┐
│                   LangGraph 工作流引擎                         │
│                                                               │
│  intent ──► slot_fill ──► trip_build ──► ticket ──► ranking  │
│                │                                    │         │
│                ▼                                    ▼         │
│           clarify(结束)              poi ──► plan_assemble    │
│                                              │                │
│                                              ▼                │
│                                         response(结束)        │
└──────────────┬───────────────────────────────────────────────┘
               │
┌──────────────▼───────────────────────────────────────────────┐
│                       Skills 技能层                            │
│  IntentAgent │ TicketSkill │ MapSkill │ AnalyzeSkill │ LlmSkill│
└──────────────┬───────────────────────────────────────────────┘
               │
┌──────────────▼───────────────────────────────────────────────┐
│                     外部服务 & 持久化                           │
│  12306 MCP Server  │  高德地图 API  │  DeepSeek LLM            │
│  SQLite(4表)  │  Redis(可选)  │  内存 dict                    │
└──────────────────────────────────────────────────────────────┘
```

项目文件结构：

```
multi agent/
├── main.py              ← FastAPI 入口, 路由, 依赖装配
├── workflow.py          ← LangGraph 9节点状态图定义
├── skills.py            ← 7个技能类（核心能力层）
├── schemas.py           ← Pydantic 请求/响应模型
├── settings.py          ← 配置管理 (.env)
├── storage.py           ← SQLite 持久化 (4张表)
├── static/index.html    ← 前端页面
├── mcp-server-12306/    ← 12306 MCP Server 子包
│   └── src/mcp_12306/
│       ├── server.py        ← MCP 服务端 (7个工具)
│       ├── stdio_server.py  ← Stdio 传输模式
│       └── services/        ← 车站数据服务
├── eval_runner.py       ← 离线评测
└── tests_api.py         ← API 测试
```

---

## 三、核心流程逐步详解

### 第 0 步：服务启动与依赖装配

**文件**：`main.py:124-132`

```python
# 创建各个 Skill 实例
session_skill = SessionSkill()       # 会话管理 (内存 + Redis)
llm_skill = LlmSkill()               # 大模型封装
intent_agent = IntentAgent(llm_skill) # 意图识别 (LLM + 规则)
mcp_12306 = Mcp12306HttpClient(...)  # 12306 MCP 客户端

# 装配 TravelOrchestrator（票务 + 地图 + 评分）
orc = TravelOrchestrator(ticket_mcp=mcp_12306)

# 创建 LangGraph 工作流
workflow = EnterpriseTravelWorkflow(
    intent_agent=intent_agent,
    llm_skill=llm_skill,
    planner=orc
)
```

此时整个系统的依赖关系已经建立完毕：
- `TravelOrchestrator` 持有 `TicketSkill`、`MapSkill`、`AnalyzeSkill`
- `EnterpriseTravelWorkflow` 持有 `IntentAgent`、`LlmSkill`、`TravelOrchestrator`
- LangGraph 状态图编译完成，等待请求

---

### 第 1 步：用户请求进入 —— FastAPI 中间件

**文件**：`main.py:136-162`

```
用户 POST /chat_plan
  body: {
    "conversation_id": "c_abc123",
    "message": "帮我查南京到长沙后天的高铁，要便宜一点的"
  }
```

**中间件处理**：
1. 从 `X-Request-ID` 头获取追踪 ID，没有则生成 UUID
2. 如果启用了 API Key 鉴权，验证 `X-API-Key` 头
3. 记录请求方法、路径、状态码、耗时到日志
4. 所有异常被统一捕获，返回标准错误格式

---

### 第 2 步：`/chat_plan` 端点 —— 会话加载与参数合并

**文件**：`main.py:251-320`

```python
@app.post("/chat_plan")
def chat_plan(query: ChatQuery, request: Request):
    # 2.1 获取或创建会话状态
    state = session_skill.get_or_create_by_conversation(conversation_id)
    
    # 2.2 追加用户消息到历史
    state.history.append({"role": "user", "content": query.message})
    
    # 2.3 用 query 中的显式参数覆盖会话状态
    if query.depart_date:
        state.depart_date = query.depart_date
    if query.preference:
        state.preference = query.preference
    
    # 2.4 调用 LangGraph 工作流
    final_state = workflow.run(message=query.message, session_state=state)
```

**SessionState 结构**（`skills.py:64-71`）：
```python
class SessionState(BaseModel):
    origin: Optional[str] = None       # 出发地（跨轮累积）
    destination: Optional[str] = None  # 目的地（跨轮累积）
    depart_date: Optional[str] = None  # 出发日期（跨轮累积）
    people_count: int = 1
    preference: str = "fast"           # fast / cheap / comfy
    history: List[Dict[str, str]] = [] # 对话历史
```

这一层的三层存储策略：
- **内存 dict**：最快，进程内缓存
- **Redis（可选）**：跨进程共享，多实例部署时使用
- **SQLite**：持久化，重启不丢

---

### 第 3 步：LangGraph 工作流启动

**文件**：`workflow.py:42-54`

```python
def run(self, message: str, session_state: SessionState):
    initial_state = WorkflowState(
        message="帮我查南京到长沙后天的高铁，要便宜一点的",
        history=[...],                           # 之前的对话历史
        context={
            "origin": session_state.origin,       # None（首次）
            "destination": session_state.destination,  # None（首次）
            "depart_date": None,
            "people_count": 1,
            "preference": "fast",
        }
    )
    return self.graph.invoke(initial_state)  # 执行整个图
```

**WorkflowState 结构**——状态在图节点间流转：
```python
class WorkflowState(TypedDict, total=False):
    message: str                    # 用户输入
    history: List[Dict]             # 对话历史
    context: Dict                   # 累积的槽位信息
    intent: Dict                    # 意图识别结果
    trip: TripQuery                 # 构建好的出行查询
    trains: List[TrainItem]         # 车次列表
    classic_train: Dict             # 推荐车次
    nearby_hotels: List[Dict]       # 酒店推荐
    nearby_foods: List[Dict]        # 美食推荐
    nearby_attractions: List[Dict]  # 景点推荐
    plan: Dict                      # 最终组装的方案
    assistant_text: str             # 自然语言回复
    need_clarification: bool        # 是否需要澄清
    error: str                      # 错误信息
```

---

### 第 4 步：LangGraph 图结构

**文件**：`workflow.py:56-84`

```python
def _build_graph(self):
    graph = StateGraph(WorkflowState)
    
    # 注册 9 个节点
    graph.add_node("intent_agent",        self._intent_agent_observed)
    graph.add_node("slot_fill_agent",     self._slot_fill_agent_observed)
    graph.add_node("clarify_agent",       self._clarify_agent_observed)
    graph.add_node("trip_build_agent",    self._trip_build_agent_observed)
    graph.add_node("ticket_agent",        self._ticket_agent_observed)
    graph.add_node("ranking_agent",       self._ranking_agent_observed)
    graph.add_node("poi_agent",           self._poi_agent_observed)
    graph.add_node("plan_assemble_agent", self._plan_assemble_agent_observed)
    graph.add_node("response_agent",      self._response_agent_observed)
    
    # 固定边
    graph.set_entry_point("intent_agent")
    graph.add_edge("intent_agent",  "slot_fill_agent")
    graph.add_edge("trip_build_agent", "ticket_agent")
    graph.add_edge("ticket_agent",     "ranking_agent")
    graph.add_edge("ranking_agent",    "poi_agent")
    graph.add_edge("poi_agent",        "plan_assemble_agent")
    graph.add_edge("plan_assemble_agent", "response_agent")
    graph.add_edge("response_agent", END)
    graph.add_edge("clarify_agent", END)
    
    # 唯一一条条件边：信息是否充足？
    graph.add_conditional_edges(
        "slot_fill_agent",
        self._route_after_slot_fill,
        {
            "clarify": "clarify_agent",   # 信息不足 → 让用户补充
            "go_plan": "trip_build_agent", # 信息完整 → 开始规划
        }
    )
    
    return graph.compile()
```

图的可视化：
```
                    ┌──────────────┐
                    │ intent_agent │  意图识别
                    └──────┬───────┘
                           │
                    ┌──────▼───────┐
                    │slot_fill_agent│ 槽位填充
                    └──────┬───────┘
                           │
              ┌────────────▼────────────┐
              │ need_clarification ?     │ 条件判断
              └────┬──────────────┬─────┘
                   │ True         │ False
          ┌────────▼──────┐  ┌───▼──────────┐
          │ clarify_agent │  │trip_build_agent│
          └────────┬──────┘  └───┬──────────┘
                   │              │
                  END      ┌──────▼──────┐
                           │ ticket_agent │ 查票
                           └──────┬──────┘
                                  │
                           ┌──────▼──────┐
                           │ranking_agent│ 排序
                           └──────┬──────┘
                                  │
                           ┌──────▼──────┐
                           │  poi_agent  │ 周边推荐
                           └──────┬──────┘
                                  │
                        ┌─────────▼─────────┐
                        │plan_assemble_agent│ 组装方案
                        └─────────┬─────────┘
                                  │
                        ┌─────────▼─────────┐
                        │  response_agent   │ 生成回复
                        └─────────┬─────────┘
                                  │
                                 END
```

每个节点都通过 `_observe()` 方法包裹，自动记录执行耗时，异常不中断流程而是写入 `state["error"]`。

---

### 第 5 步：Node 1 —— intent_agent（意图识别）

**文件**：`workflow.py:126-133`

这是双通道设计：

```
通道 1：LLM 提取
  └─ 把用户消息发给 DeepSeek，要求输出 JSON
     Prompt: "请从用户句子中提取出行意图，严格输出JSON。
              字段: origin, destination, depart_date, preference,
              people_count, intent。"

通道 2：规则兜底（LLM 不可用或解析失败时）
  └─ 正则提取城市名（"从XX到XX"、"XX到XX"）
  └─ 正则提取日期（"2026-05-20"、"5月20日"、"今天/明天"）
  └─ 关键词判断偏好（"便宜/省钱"→cheap，"舒适"→comfy，默认 fast）
```

**具体执行**（`skills.py:397-451`）：

```python
class IntentAgent:
    def extract(self, message: str):
        # 先尝试 LLM
        by_llm = self._extract_by_llm(message)
        if by_llm:
            return by_llm
        # LLM 失败，走规则
        return self._extract_by_rules(message)
    
    def _extract_by_llm(self, message):
        prompt = (
            "请从用户句子中提取出行意图，严格输出JSON，不要任何解释。"
            "字段: origin,destination,depart_date,preference,people_count,intent。"
        )
        content = self.llm.chat([
            {"role": "system", "content": prompt},
            {"role": "user", "content": message},
        ], temperature=0)
        # 清理 markdown 代码围栏后解析 JSON
        clean = content.strip().removeprefix("```json").removesuffix("```")
        return json.loads(clean)
    
    def _extract_by_rules(self, message):
        # 正则: "从南京到长沙" → origin=南京, destination=长沙
        # 正则: "5月20日" → depart_date=2026-05-20
        # 关键词: "便宜" → preference=cheap
        return {"origin": "南京", "destination": "长沙", "depart_date": "2026-05-19", ...}
```

**为什么双通道？**
- LLM 效果好但不稳定（延迟高、可能返回非 JSON、API 可能挂了）
- 规则永远可用，但覆盖面有限（只能处理常见表达）
- 两者互补，保证系统在任何情况下都能理解用户意图

---

### 第 6 步：Node 2 —— slot_fill_agent（槽位填充）

**文件**：`workflow.py:135-166`

这个节点的核心任务：**合并新提取的意图和历史会话中已有的信息**。

```python
def _slot_fill_agent_node(self, state):
    intent = state["intent"]        # 本轮提取的: {origin: "南京", destination: "长沙", ...}
    context = state["context"]      # 历史累积的: {origin: None, destination: None, ...}
    message = state["message"]
    
    # 优先级: 意图提取 > 正则解析 > 历史上下文
    origin = intent.get("origin") or context.get("origin")
    destination = intent.get("destination") or context.get("destination")
    
    # 如果还是空，用正则从原消息中再捞一次
    if not origin or not destination:
        route = self._parse_route(message)  # "XX到XX" 模式
        origin = origin or route.get("origin")
        destination = destination or route.get("destination")
    
    # 日期: 意图 > 正则 > 历史
    depart_date = intent.get("depart_date") or self._parse_depart_date(message) or context.get("depart_date")
    
    # 偏好、人数同理...
    
    # 关键判断：出发地和目的地都有了？
    state["need_clarification"] = not (origin and destination)
    return state
```

**槽位填充的正则解析**（`workflow.py:278-306`）：

```python
def _parse_route(self, text):
    # 模式1: "从南京到长沙"
    m = re.search(r"从([一-龥]{2,})\s*(?:到|至)\s*([一-龥]{2,})", text)
    
    # 模式2: "南京到长沙"（无"从"字）
    m = re.search(r"([一-龥]{2,})\s*(?:到|至)\s*([一-龥]{2,})", text)
    
    return {"origin": "南京", "destination": "长沙"}

def _parse_depart_date(self, text):
    if "今天" in text: return datetime.now().strftime("%Y-%m-%d")
    if "明天" in text: return (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    # 正则: "2026-05-20" 或 "5月20日"
    ...
```

---

### 第 7 步：条件路由

**文件**：`workflow.py:168-170`

```python
def _route_after_slot_fill(state):
    return "clarify" if state.get("need_clarification") else "go_plan"
```

**分支 A —— 信息不足**：
```
→ clarify_agent → 返回 "请明确出发地和目的地，例如：南京到北京。" → END
```
这实现了友好的多轮对话澄清机制。

**分支 B —— 信息完整**（我们的例子 origin="南京", destination="长沙" 都有了）：
```
→ trip_build_agent → 继续执行
```

---

### 第 8 步：Node 3 —— trip_build_agent（构建查询对象）

**文件**：`workflow.py:172-181`

这个节点把上下文中零散的字段组装成结构化的 `TripQuery`：

```python
def _trip_build_agent_node(self, state):
    context = state["context"]
    state["trip"] = TripQuery(
        origin="南京",
        destination="长沙",
        depart_date="2026-05-19",
        people_count=1,
        preference="cheap",  # 用户说了"要便宜一点的"
    )
    return state
```

**TripQuery 模型**（`skills.py:36-41`）：
```python
class TripQuery(BaseModel):
    origin: str
    destination: str
    depart_date: Optional[str] = None
    people_count: int = 1
    preference: str = "fast"  # fast / cheap / comfy
```

---

### 第 9 步：Node 4 —— ticket_agent（车次查询）

**文件**：`workflow.py:183-186`

```python
def _ticket_agent_node(self, state):
    trip = state["trip"]
    state["trains"] = self.planner.ticket.search(trip)
    return state
```

**TicketSkill.search()**（`skills.py:290-330`）：

```python
class TicketSkill:
    def search(self, q: TripQuery):
        if self.mcp_client is None:
            return []                       # 数据源没接上：返回空，不伪造车次

        auto_date = not q.depart_date
        if auto_date:
            self.last_date = self.mcp_client.get_current_date()   # 12306 官方当前日期

        parsed = self._query(q, self.last_date)

        # 没给日期时默认查今天；傍晚之后今天的车都开走了，自动改查明天
        if not parsed and auto_date:
            parsed = self._query(q, tomorrow)
            if parsed:
                q.depart_date = tomorrow
                self.last_note = f"今天已无可售车次，已按明天（{tomorrow}）查询。"

        if not parsed:
            self.last_note = self._empty_note(self.last_date)   # 说清"未放票/无车"而不是装死
            return []

        self.last_source = "12306-mcp"
        self._attach_prices(parsed, q)      # 再调一次官方票价接口，把真实票价并进车次
        return parsed
```

**票价**：`query-ticket-price` 一次调用就返回该区间**全部车次**的各席别价格（不用逐车次查），实测南京→长沙 22 趟车 327 ms。
`TrainItem` 里 `price / second_class_price / first_class_price / business_class_price` 全部来自官方接口，取不到就是 `"-"`，不会是 0。

**12306 预售期**：含今天在内 15 天（2026-11-15 实测最远可查到 11-29）。超出窗口的日期 12306 本身就返回空，系统会明确告诉用户"尚未放票"。

**MCP 调用链路**：`Mcp12306HttpClient` → HTTP POST → 12306 MCP Server → 12306 官网 API

`_parse_ticket_response()` 弹性解析：兼容多种数据嵌套格式（`data/items/result/rows`、`content[].json`），用 snake_case 和 camelCase 双写兼容字段名。

---

### 第 9.5 步（补充）：12306 MCP Server 详解

**文件**：`mcp-server-12306/src/mcp_12306/server.py`

这是一个独立的 **MCP 2025-03-26 Streamable HTTP** 协议服务，注册了 7 个工具：

| 工具名 | 功能 | 关键实现 |
|--------|------|---------|
| `query-tickets` | 余票/车次/座席一站式查询 | 爬取 `kyfw.12306.cn`，3 次重试，浏览器头伪装 |
| `query-ticket-price` | 票价详情查询 | 价格字段最后一位为角（"00230"→23.0元） |
| `search-stations` | 车站模糊搜索 | 支持中文名/拼音/简拼/三字码 |
| `query-transfer` | 中转换乘方案 | 自动分页抓取全部中转方案 |
| `get-train-route-stations` | 列车经停站全表 | 自动转换车次号→train_no |
| `get-train-no-by-train-code` | 车次号→官方编号转换 | 精确匹配，返回可用车次列表 |
| `get-current-time` | 当前日期时间 | 支持时区配置 |

**MCP 协议握手流程**：
```
Client                          Server
  │                               │
  │── POST /mcp (initialize) ────►│  客户端声明协议版本和能力
  │◄── Mcp-Session-Id: xxx ──────│  服务端返回 session ID
  │── POST /mcp (notifications/initialized) ──►│  确认初始化完成
  │── POST /mcp (tools/list) ───►│  查询可用工具列表
  │── POST /mcp (tools/call) ───►│  调用具体工具
  │── DELETE /mcp ──────────────►│  结束会话
```

**12306 反爬应对**：
- 模拟浏览器 User-Agent 和 Referer
- 先访问 `/otn/leftTicket/init` 获取 Cookie
- 带 Cookie 访问查询接口
- 最多 3 次重试
- 检测 302 跳转到错误页面的情况

---

### 第 10 步：Node 5 —— ranking_agent（智能排序）

**文件**：`workflow.py:188-196`

```python
def _ranking_agent_node(self, state):
    trip = state["trip"]
    trains = state["trains"]
    
    # 对每趟车打分
    for t in trains:
        t.score = self.planner.analyze.score_train(t, trip.preference)
    
    # 按分数降序排列
    trains.sort(key=lambda x: x.score, reverse=True)
    
    # 第一名作为"经典推荐"
    state["classic_train"] = trains[0].model_dump()
    return state
```

**评分算法**（`skills.py:334-346`）：

```python
class AnalyzeSkill:
    @staticmethod
    def score_train(item: TrainItem, preference: str) -> float:
        # 解析耗时（如 "06:08" → 368 分钟）
        h, m = item.duration.split(":")
        minutes = int(h) * 60 + int(m)
        
        # 基础分：100 - 每分钟扣 0.08
        score = 100 - minutes * 0.08
        
        # 偏好加成
        if preference == "cheap" and item.second_class != "无":
            score += 8   # 要便宜 + 有二等座 → +8
        if preference == "comfy" and item.first_class != "无":
            score += 6   # 要舒适 + 有一等座 → +6
        if item.second_class == "有" or item.first_class == "有":
            score += 4   # 有票基础加成
        
        return round(score, 2)
```

**举例**：用户偏好 cheap，G1549（368分钟，二等座有票）：
```
score = 100 - 368 × 0.08 + 8 + 4 = 100 - 29.44 + 12 = 82.56
```

---

### 第 11 步：Node 6 —— poi_agent（周边推荐）

**文件**：`workflow.py:198-204`

```python
def _poi_agent_node(self, state):
    city = state["trip"].destination  # "长沙"
    
    # 查酒店、美食、景点，各取 Top 3
    state["nearby_hotels"] = self.planner.map.hotels(city)[:3]
    state["nearby_foods"] = self.planner.map.foods(city)[:3]
    state["nearby_attractions"] = self.planner.map.attractions(city)[:3]
    return state
```

**MapSkill**（`skills.py:267-331`）：直接调用高德地图 Web API `https://restapi.amap.com/v3/place/text`，按城市 + 关键词搜索 POI。

降级策略：API Key 没配 / 接口报错 / 返回非 `status=1`，一律**返回空列表**并标记 `poi_source=unavailable`，由 `tips` 明确告知用户"高德本次不可用"。
（早期版本会用"城市名+固定模板"拼出"南京橘子洲"这类根本不存在的地点，已删除 —— 宁可没有推荐，也不编地点。）

每个 POI 都会附上高德地图跳转链接：
```python
def build_amap_url(name, city):
    return f"https://uri.amap.com/search?keyword={city}{name}&city={city}"
```

---

### 第 12 步：Node 7 —— plan_assemble_agent（组装结构化方案）

**文件**：`workflow.py:206-227`

把所有中间结果组装成最终的结构化方案：

```python
state["plan"] = {
    "route_summary": "南京 -> 长沙（2026-11-16）",
    "ticket_note": "",                      # 有空结果原因时才非空
    "classic_train": {                      # 排序第 1 名（真实字段）
        "train_code": "G235",
        "from_station": "南京南", "to_station": "长沙南",
        "start_time": "19:00", "arrive_time": "23:19",
        "duration": "04:19",
        "price": "626.0",                   # 二等座票价
        "second_class_price": "626.0", "first_class_price": "1001.0",
        "second_class": "有", "first_class": "有",
        "score": 79.28,
    },
    "all_trains": [ {...}, ... ],           # 本次 22 趟，全部来自 12306
    "nearby_hotels": [
        {"name": "蓝天宾馆(长沙植物园店)", "address": "...", "amap_url": "https://uri.amap.com/search?..."},
        ...
    ],
    "nearby_foods": [...],                  # 高德实时检索
    "nearby_attractions": [...],
    "analysis": {
        "strategy": "Agent图编排：意图->补槽位->票务->排序->POI->汇总",
        "train_count": 22,
        "data_sources": {                   # 面试可讲：每条数据都能溯源
            "ticket": "12306-mcp", "price": "12306-mcp",
            "poi": "amap-live", "llm": "deepseek",
        },
    },
    "tips": [
        "本系统支持多轮对话，后续可直接追问。",
        "酒店/美食/景点均来自高德地图实时检索，并附跳转链接。",
    ],
}
```

---

### 第 13 步：Node 8 —— response_agent（生成自然语言回复）

**文件**：`workflow.py:229-235`

```python
def _response_agent_node(self, state):
    state["assistant_text"] = self.llm_skill.summarize(
        state["message"],   # 用户原始消息
        state["plan"],      # 结构化方案
        state["history"],   # 对话历史
    )
    return state
```

**LlmSkill.summarize()**（`skills.py:378-394`）：

```python
def summarize(self, user_message, plan, history):
    # 优先用 LLM 生成自然语言总结
    content = self.chat([
        {"role": "system", "content": "车次、酒店、景点已由页面卡片和表格展示，你的答复只做说明，不要逐条罗列；按“结论->住宿->提醒”三段输出，不超过 180 字。"},
        {"role": "user", "content": f"消息:{user_message}\n历史:{history[-4:]}\n数据:{compact（Top5 + 前 15 条车次）}"},
    ], temperature=0.3)
    
    if content:
        return content  # LLM 生成的回复
    
    # LLM 不可用时，用模板拼一个可用回复
    return self._fallback(user_message, plan)

def _fallback(self, user_message, plan):
    c = plan.get("classic_train") or {}
    return (
        f"结论：已按“{user_message}”完成规划，最推荐 {c.get('train_code')} {c.get('start_time')}-{c.get('arrive_time')}，"
        f"历时{c.get('duration')}。"
        "住宿：见页面“推荐住宿”；提醒：余票和票价出发前请在 12306 再确认一次。"
    )
```

**模板兜底**（LLM 不可用时仍然可读，但只复述已查到的真实数据，不新增任何内容）：
```
结论：已按"帮我查南京到长沙后天的高铁"完成规划，最推荐 G235 19:00-23:19，历时04:19。
住宿：见页面“推荐住宿”；提醒：余票和票价出发前请在 12306 再确认一次。
```

---

### 第 14 步：工作流结束，回到 FastAPI

**文件**：`main.py:267-317`

```python
# 14.1 从最终状态同步回 SessionState（多轮对话靠这个）
context = final_state.get("context", {})
state.origin = context.get("origin")         # "南京"
state.destination = context.get("destination") # "长沙"
state.depart_date = context.get("depart_date") # "2026-05-19"
state.preference = context.get("preference")    # "cheap"

# 14.2 保存会话状态（内存 + Redis + SQLite）
session_skill.save(conversation_id, state)
storage.save_state(conversation_id, state)

# 14.3 持久化消息记录
storage.add_message(conversation_id, "user", query.message)
storage.add_message(conversation_id, "assistant", assistant_text)

# 14.4 如果需要澄清，返回澄清提示
if final_state.get("need_clarification"):
    return _ok(request_id, {
        "assistant_text": "请明确出发地和目的地，例如：南京到北京。",
        "context": {...}  # 当前已有的上下文
    }, message="need_clarification")

# 14.5 返回完整方案
plan["assistant_text"] = assistant_text
plan["conversation_id"] = conversation_id
plan["context"] = {  # 当前的槽位状态
    "origin": "南京",
    "destination": "长沙",
    "depart_date": "2026-05-19",
    "people_count": 1,
    "preference": "cheap",
}
return _ok(request_id, plan)
```

---

## 四、数据持久化设计

**文件**：`storage.py`

SQLite 4 张表：

```sql
-- 用户表
users(id TEXT PK, username TEXT UNIQUE, password_hash TEXT, created_at INTEGER)

-- 会话表
conversations(id TEXT PK, user_id TEXT, title TEXT, created_at INTEGER, updated_at INTEGER)

-- 消息表
messages(id TEXT PK, conversation_id TEXT, role TEXT, content TEXT, created_at INTEGER)

-- 会话状态表（JSON 存储 SessionState）
conversation_states(conversation_id TEXT PK, state_json TEXT, updated_at INTEGER)
```

`conversation_states` 使用 `INSERT ... ON CONFLICT DO UPDATE`（upsert），每次对话后自动更新。

密码使用 SHA-256 哈希存储（演示级别，生产应使用 bcrypt）。

---

## 五、多轮对话示例

```
第1轮:
  用户: "帮我查南京到长沙的高铁"
  系统: 返回 G1549/G1779/G1481 三个方案
  内部: state.origin="南京", state.destination="长沙"

第2轮:
  用户: "后天呢"（只需补日期）
  系统: intent提取 depart_date="2026-05-19"→ 合并已有 origin/destination → 重新查票
  内部: state.depart_date="2026-05-19"

第3轮:
  用户: "有没有便宜点的"
  系统: state.preference="cheap" → 重新排序（二等座加8分）→ 推荐最便宜的 G1481
  内部: state.preference="cheap"

第4轮:
  用户: "那换北京吧"（更换目的地）
  系统: intent提取 destination="北京" → 重新查南京到北京的车次
  内部: state.destination="北京"（覆盖旧值）
```

---

## 六、全局降级矩阵

原则：**能降级的是"表达"，不能降级的是"事实"**。数据源挂了就说挂了，不拿假数据顶上。

| 外部服务 | 正常模式 | 降级模式 | 会不会造假数据 |
|---------|---------|---------|--------------|
| 12306 MCP | 实时查询官网余票 + 官方票价 | 返回空 + `tips` 说明"12306 不可用"，30 秒熔断避免反复超时 | ❌ 不造 |
| 12306（日期超出预售期） | — | 返回空 + "尚未放票，最远可查到 X" | ❌ 不造 |
| 高德地图 | 实时搜索酒店/美食/景点 | 返回空 + `tips` 说明"高德不可用" | ❌ 不造 |
| DeepSeek LLM | 自然语言总结 + 补齐规则算不出的说法 | 规则提取槽位 + 模板复述**已查到的真实数据** | ❌ 不编内容 |
| Redis | 跨进程会话共享 | 只用内存 dict（单进程够用） | — |

实测（同一数据集 16 条）：全部数据源在线 **16/16**；把 12306 MCP 指向死端口后 **5/16**——
失败的 11 条全部是"`all_trains` 为空"，而不是"返回了假车次"。

---

## 七、API 端点一览

| 方法 | 路径 | 功能 | 鉴权 |
|------|------|------|------|
| GET | `/` | 前端页面 | 无 |
| GET | `/health` | 健康检查（含各服务状态） | 无 |
| POST | `/register` | 用户注册 | 无 |
| POST | `/login` | 登录获取 token | 无 |
| GET | `/me` | 当前用户信息 | Bearer Token |
| POST | `/conversations` | 创建会话 | 无 |
| GET | `/conversations` | 列出会话 | 无 |
| GET | `/conversations/{id}/messages` | 获取消息历史 | 无 |
| POST | `/messages` | 添加消息 | 无 |
| POST | `/plan_trip` | 一次性出行规划 | 无 |
| POST | `/chat_plan` | 多轮对话规划 ⭐ | 无 |

---

## 八、技术决策总结

| 决策 | 选择 | 理由 |
|------|------|------|
| 编排框架 | LangGraph | 显式状态图，确定性路由，可调试 |
| 意图识别 | LLM + 规则双通道 | LLM 灵活但不可靠，规则兜底保底 |
| 工具协议 | MCP 2025-03-26 | 标准化、解耦、可独立迭代 |
| 会话存储 | 内存 + Redis + SQLite 三层 | 速度 + 可扩展 + 持久化 |
| 降级策略 | 只降表达、不降事实 | 数据源挂了明确报降级 + 熔断，绝不用 Mock 数据冒充真实结果 |
| LLM Provider | DeepSeek（OpenAI 兼容） | 性价比高，中文效果好 |
| 前端 | 原生 HTML/CSS/JS | 零框架依赖，部署简单 |

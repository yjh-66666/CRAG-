# Day 2-7 核心文件速查手册

> **用法**：配合《10天面试冲刺计划》用。这是 Day 2-7 需要**仔细读**的全部文件，每个文件给「它是什么 + 关键函数一句话 + 掌握程度 + 面试记住」。
> **掌握程度标记**：
> - 🔴 **源码级**：面试最可能被深挖，**必须打开源码看**，能展开讲实现细节/边界/数字；
> - 🟡 **知道级**：知道它存在、干什么、为什么这么设计即可，被深挖概率低，不用抠实现。
> **怎么用**：🔴 的函数去源码里抠，🟡 的函数看表里这一行就够。所有函数名已对照源码核实。

---

## Day 2 · 编排核心

### ① workflow.py —— 它是干什么的
**DAG 编排器（图纸）**。管"有哪些节点、执行顺序、黑板 Context、反思轮数"，本身不干活，只被 runner 驱动。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `add_node(node, position=None)` | 把节点挂到图上；给了 position 就插到该位置，否则排末尾（反思插节点就靠它） | 🔴 源码 |
| `get_current_node()` | 返回指针当前指向的节点 | 🟡 知道 |
| `advance_to_next_node()` | 指针后移一步 | 🟡 知道 |
| `is_complete()` | 整条流程跑完没（status 完成 或 指针越界） | 🟡 知道 |
| `get_last_sqlcontext()` | 取最后一条 SQL 记录；没有就抛异常 | 🟡 知道 |
| `to_dict()` / `save()` | 把整张图 + 黑板序列化成 YAML（人读排版） | 🟡 知道 |
| `load()` | 从 YAML 反序列化重建整张图 | 🟡 知道 |
| `_init_tools()` | 初始化工具链 | 🟡 知道 |

**面试记住**：节点间**不直接传参，全走 `context`**；反思 = **动态插节点**；`get_last_sqlcontext()` = 当前被验证的这条 SQL。

### ② workflow_runner.py —— 它是干什么的
**执行引擎（施工队）**。拿着图纸跑 while 循环：取当前节点 → 跑它 → 评估结果 → 推进下一步，直到跑完或到 20 步上限。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `run()` | 同步执行：`while not is_complete() and step_count < max_steps` 循环跑节点 | 🔴 源码 |
| `run_stream()` | 流式版：同样的循环，但把每步 yield 成 `ActionHistory` 事件 | 🔴 源码 |
| `_prepare_first_node()` | 把 begin 节点标完成，跳过去给第一个真节点喂输入 | 🟡 知道 |
| `_finalize_workflow()` | 跑完收尾：display + 存 YAML 轨迹 + 返回元数据 | 🟡 知道 |
| `_ensure_prerequisites()` | 跑前检查存储等前置条件 | 🟡 知道 |

**面试记住**：`max_steps=20` 兜底防死循环；流式 = 同步循环 + ActionHistory 事件化。

### ③ plan.py + workflow.yml —— 它是干什么的
**工作流计划生成器**。从声明式 YAML 配置加载计划，生成具体的 Workflow 实例。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `generate_workflow(task, plan_type)` | 主入口：按 plan_type（默认 reflection）构建 Workflow | 🔴 源码 |
| `load_builtin_workflow_config()` | 加载内置 workflow.yml | 🟡 知道 |
| `_process_workflow_config()` | 解析配置成节点结构 | 🟡 知道 |
| `_create_single_node()` | 做节点类型 → Node 实例的映射 | 🟡 知道 |
| `create_nodes_from_config()` | 按配置批量建节点 | 🟡 知道 |

**面试记住**：工作流是**声明式配置**——加一种工作流 = 加一段 YAML；默认 reflection plan = `[schema_linking, generate_sql, execute_sql, reflect, output]`（+begin 共 6 节点）。

### ④ node_type.py —— 它是干什么的
**NodeType 枚举**。定义所有节点类型字符串，并把节点分成两类。

| 内容 | 说明 | 掌握 |
|------|------|------|
| `CONTROL_TYPES` | 控制类：start / hitl / reflect / parallel / selection / subworkflow | 🟡 知道 |
| `ACTION_TYPES` | 动作类：schema_linking / generate_sql / execute_sql / output / reasoning / doc_search / fix / chat / gensql / gen_report / explore 等 | 🟡 知道 |

**面试记住**：节点分"控制类"和"动作类"，动态工作流（parallel/selection 分支）靠控制类实现。

---

## Day 3 · 节点基类 + 主线 5 节点

### ① node.py —— 它是干什么的
**Node 基类 + 节点工厂 + 模板方法**。所有节点的"父亲"：定生命周期、状态管理，并按类型造出各种子类。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `new_instance(node_type, ...)` | 工厂：按节点类型 if/elif 建子类（约 20 种），加新节点不改调用方 | 🔴 源码 |
| `run()` | 模板方法：`_initialize → start → execute → complete/fail` 四步固定流程 | 🔴 源码 |
| `setup_input(workflow)` | 抽象：从 `workflow.context` 读输入 | 🟡 知道 |
| `update_context(workflow)` | 抽象：把结果写回 `workflow.context` | 🟡 知道 |
| `execute()` | 抽象：真正干活（各子类不同） | 🟡 知道 |
| `start()` / `complete()` / `fail()` | 生命周期三件套：置状态、记时间 | 🟡 知道 |
| `to_dict()` / `from_dict()` | 序列化 / 反序列化节点 | 🟡 知道 |
| `_sql_connector()` | 经 DBManager 拿数据库连接 | 🟡 知道 |

**面试记住**：节点生命周期 = `setup_input → execute → update_context` 三段式；工厂 + 模板方法双模式。

### ② begin_node.py —— 它是干什么的
**BeginNode：起点占位节点**。三个方法全是 pass-through，啥也不干。 | 全部 🟡 知道

### ③ schema_linking_node.py —— 它是干什么的
**SchemaLinkingNode：选表节点**。把用户问题缩小到"相关的几张表"，并支持渐进式升级检索精度。

| 关键函数/逻辑 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| 渐进式匹配 | `matching_rates = [fast, medium, slow, from_llm]`，`min(start + reflection_round, len-1)` 逐轮升级 | 🔴 源码 |
| SchemaLineageTool | 走向量检索（或 from_llm 全量匹配） | 🟡 知道 |
| ExtKnowledgeRAG | 外部业务知识检索增强 | 🟡 知道 |
| `_combine_knowledge()` | 合并检索到的知识 | 🟡 知道 |
| `_execute_schema_linking_fallback()` | 兜底：`get_schems_by_db` 直接列出所有表 | 🟡 知道 |

**面试记住**："由俭入奢"的匹配策略——反思失败一次升级一次检索精度，和 ReflectNode 闭环。

### ④ generate_sql_node.py —— 它是干什么的
**经典 GenerateSQLNode：写 SQL 节点**。基于 Schema Linking 结果让模型生成 SQL。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `generate_sql()`（模块级） | 核心：get_sql_prompt → `model.generate_with_json_output` → strip ```json → 解析出 `{"sql","tables","explanation"}` | 🔴 源码 |
| `setup_input()` | 从 context 组 `GenerateSQLInput`（table_schemas / metrics / contexts） | 🟡 知道 |
| `update_context()` | 把结果追加成 SQLContext 写回 context | 🟡 知道 |

**面试记住**：模型输出严格 JSON `{"sql","tables","explanation"}`；这道流程是"怎么让模型输出结构化"的标准答案。

### ⑤ execute_sql_node.py —— 它是干什么的
**ExecuteSQLNode：执行 SQL 节点**。真实连库跑 SQL，把结果写回去。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `_strip_sql_markdown()` | 去掉 SQL 里的 ``` 围栏 | 🟡 知道 |
| `_execute_sql()` | 经 `_sql_connector().execute()` **真实执行** | 🟡 知道 |
| `update_context()` | 把 sql_return / row_count / sql_error 写回最后一个 SQLContext | 🟡 知道 |

**面试记住**：这条 SQL 是**真跑**的，不是模型编的；结果作为反思依据。（文件简单，全 🟡）

### ⑥ reflect_node.py —— 它是干什么的
**ReflectNode：反思节点**。判断上一步 SQL 对不对，错就插入修复节点重跑。**整个项目最亮的创新，全 🔴。**

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `evaluate_with_model()` | 用评估 prompt 让模型给结果分类 | 🔴 源码 |
| `update_context()` | `workflow.reflection_round += 1`（反思轮数计数） | 🔴 源码 |
| `_execute_reflection_strategy()` | 分派：SUCCESS→结束；轮数==3→强制 REASONING；超 3→退出；否则按策略表选 | 🔴 源码 |
| `_execute_strategy()` | SIMPLE_REGENERATE 直接重生成；其余 `reflection_nodes(strategy)` 反序 → `Node.new_instance` → `workflow.add_node(new_node, position+1)` 动态插节点 | 🔴 源码 |

**面试记住**：ReflectNode **不自己修 SQL**，它"插入修复节点"让主循环重跑；反思轮数联动 SchemaLinking 匹配率升级（闭环）；`MAX_REFLECTION_ROUNDS=3` 防死循环。

---

## Day 4 · Agentic 节点（重点中的重点）

### ① gen_sql_agentic_node.py —— 它是干什么的
**GenSQLAgenticNode：agentic SQL 生成节点**。在"生成 SQL"里内嵌一层"LLM 自主决定调什么工具"的循环，可持会话、支持 MCP、失败递归重规划。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `build_enhanced_message()` | 把 external_knowledge + database context + 可用表 + metrics + reference_sql 组装成增强用户消息（含硬约束） | 🔴 源码 |
| `_execute_with_recursive_replan()` | `model.generate_with_tools_stream(...)`；遇 REPLAN_REQUIRED **递归重规划** | 🔴 源码 |
| `setup_tools()` | 按 `node_config["tools"]` 装配工具（默认 db_tools.* + filesystem_tools.*） | 🟡 知道 |
| `_get_system_prompt()` | 用 PromptManager 渲染 `gen_sql_system` 模板 → 再走 `_finalize_system_prompt` | 🟡 知道 |
| `setup_input()` | 从 context 组装输入（用户问题 + 已知 schema） | 🟡 知道 |
| `update_context()` | 把生成的 SQL 追加为 SQLContext 写回 | 🟡 知道 |

**面试记住**：agentic = 生成 SQL 里再内嵌一层"LLM 自主调工具"的循环，由 openai-agents Runner 的 `max_turns` 驱动。

### ② agentic_node.py —— 它是干什么的
**AgenticNode 基类**：所有 agentic 节点的公共能力——记忆注入、会话管理、自动压缩、系统提示词分层拼接。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `_finalize_system_prompt()` | 五段拼接：模板 + AGENTS.md + skills XML + memory + response_language | 🔴 源码 |
| `_get_or_create_session()` | 建/取会话：ephemeral→内存，否则 `model.create_session` 落盘 | 🔴 源码 |
| `_auto_compact()` / `_compact_session()` | 接近 90% token 上限时，让 LLM 总结历史、清空重写进同一会话 | 🔴 源码 |
| `_inject_memory_context()` | memory_enabled 时从 `.data_engineer/memory/{node_name}/` 加载持久记忆 | 🟡 知道 |
| `_load_agents_md()` | 读工作目录 AGENTS.md 前 200 行 → `<project_context>` | 🟡 知道 |
| `_get_system_prompt()` | 渲染模板得到基础提示词 | 🟡 知道 |
| `_generate_session_id()` | 生成 `{节点名}_session_{uuid8}` | 🟡 知道 |
| `_count_session_tokens()` | 读 turn_usage 估算当前会话 token | 🟡 知道 |

**面试记住**：system prompt 是"分层拼接"的；会话 + 自动压缩 = 长对话不爆上下文的关键。

### ③ gen_sql_system_1.1.j2 —— 它是干什么的
**实际 system prompt 模板**（gen_sql 节点喂给模型的话）。 | 🟡 知道（背内容即可）

**面试记住**（能背出 2 条 + 输出格式）：
- Metrics-First：先定业务指标再写 SQL；
- Reference Template First：优先复用参考 SQL 模板；
- SQL Validation MANDATORY：强制校验；
- Long SQL 落文件；输出严格 JSON `{"sql","tables","explanation"}`。

---

## Day 5 · Schema Linking 向量检索

### ① store.py（schema_metadata）—— 它是干什么的
**SchemaWithValueRAG：双路向量存储**。把 DDL 和采样数据各建一个向量表，同时检索。**双路召回是面试核心，全 🔴。**

| 类 / 函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `SchemaStorage` | 表 `schema_metadata`，vector_source=`definition`，存 DDL | 🔴 源码 |
| `SchemaValueStorage` | 表 `schema_value`，vector_source=`sample_rows`，存采样数据 | 🔴 源码 |
| `search_similar()` | **双路同时检索**，返回两张 pyarrow 表（DDL 结果 + 采样值结果） | 🔴 源码 |
| `search_tables()` | 按表名精确查（支持多库方言解析） | 🟡 知道 |
| `_build_where_clause()` | 按 catalog/database/schema/table_type 过滤，多库隔离 | 🔴 源码 |
| `store_batch()` | 批量写入（json2csv） | 🟡 知道 |
| `_build_sub_agent_filter()` | 子代理视角的表过滤 | 🟡 知道 |

**面试记住**：DDL 向量解决"语义相关"，采样数据向量解决"值域相关"——**双路召回**，纯文本检索做不到。

### ② storage/base.py —— 它是干什么的
**BaseEmbeddingStore：向量存储基类**。自建封装，后端接 LanceDB，支持向量检索 + 全文混合。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `create_vector_index()` | 建向量索引：行数 <5000 → IVF_FLAT，否则 IVF_PQ | 🔴 源码 |
| `search()` | 按 `query_type="vector"/"hybrid"` 检索 | 🟡 知道 |
| `_ensure_table_ready()` | 惰性建表（用到了才建） | 🟡 知道 |
| `create_fts_index()` | 建全文索引（配合混合检索） | 🟡 知道 |
| `store_batch()` / `_add_with_retry()` | 批量写入，冲突重试 | 🟡 知道 |
| `_search_vector()` / `_search_hybrid()` | 向量检索 / 向量+FTS 混合 | 🟡 知道 |
| `query_with_filter()` | 带 where 条件的查询 | 🟡 知道 |

**面试记住**：向量库是**自建基类 + LanceDB 后端**，支持混合检索；`<5000 行 IVF_FLAT` 是能报的具体数字。

### ③ lance_backend.py + backend_holder.py —— 它们是干什么的
存储**不直连 LanceDB**，走 `datus_storage_base` 的 backend 抽象；`backend_holder` 统一初始化 rdb + vector。 | 全部 🟡 知道

**面试记住**："可插拔存储后端"架构——换向量库只需换后端实现，上层不用动。

### ④ schema_lineage.py —— 它是干什么的
**SchemaLineageTool：Schema Linking 的调用工具**。决定走向量还是走 LLM 全量匹配。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `execute()` | 分派：from_llm 模式 → MatchSchemaTool；否则向量检索 | 🟡 知道 |
| `_search_similar_schemas()` | 走 `store.search_similar` 双路向量检索 | 🟡 知道 |
| `get_schems_by_db()` | **兜底**：连库列出所有表 | 🟡 知道 |

### ⑤ match_schema.py —— 它是干什么的
**MatchSchemaTool：LLM 全量匹配表**（from_llm 档的"重武器"），用 Map-Reduce 处理大表库。**工程亮点，重点函数全 🔴。**

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `match_schema()` | 入口：表元数据行数 >200 → `map_reduce_match_schema`，否则 `_match_schema` | 🔴 源码 |
| `map_reduce_match_schema()` | 按 schema 分组，每组先向量取 top 20 候选，再 LLM 精挑，最后汇总 | 🔴 源码 |
| `split_and_match_schema()` | 按 token 拆分，`ThreadPoolExecutor` 并行子任务 + 汇总精排 | 🔴 源码 |
| `count_task_size()` | 对比 token 数 vs max_tokens 决定拆不拆 | 🟡 知道 |
| `_match_schema()` | `count_task_size` 估算 token；任务小→直接 LLM；大→拆分并行 | 🟡 知道 |

**面试记住**：Schema Linking 是"向量→LLM"的**成本-精度自适应梯度**；能报出阈值 200、每组 top_n=20、线程池并行 = 真读过代码。

---

## Day 6 · 多模型调度 + 工具注册

### ① models/base.py —— 它是干什么的
**LLMBaseModel 抽象基类 + 模型工厂**。定义模型契约，按配置造出具体模型实例。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `create_model(...)` | 工厂：按 `MODEL_TYPE_MAP` 映射类，带 **4 槽 LRU 缓存**（键含 api_key 摘要） | 🔴 源码 |
| 抽象方法 | `generate` / `generate_with_json_output` / `generate_with_tools` / `generate_with_tools_stream` / `token_count` / `context_length` | 🟡 知道 |
| `create_session()` | 走 SessionManager 建会话 | 🟡 知道 |

**面试记住**：缓存键含 **api_key 摘要**（换 key 就重建实例，避免旧连接）；4 槽 LRU。

### ② models/openai_compatible.py —— 它是干什么的
**主力模型实现（约 1526 行）**。基于 openai-agents SDK，用 Runner 驱动多轮工具循环。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `_generate_with_tools_internal()` | `Runner.run(agent, input=prompt, max_turns, session)` —— **多轮工具循环由 Runner 驱动** | 🔴 源码 |
| `_generate_with_tools_stream_internal()` | `Runner.run_streamed`，把流式事件映射成 `ActionHistory` | 🔴 源码 |
| `_build_agent()` | 用 `litellm_adapter.get_agents_sdk_model()` 作为 agent 的 model | 🟡 知道 |
| `generate_with_json_output()` | response_format=json_object，LLM 输出转 JSON | 🟡 知道 |

**面试记住**：不手写 agent 循环，交给官方 Runner 的 `max_turns`；`session=` 参数把持久化接进去。

### ③ models/litellm_adapter.py —— 它是干什么的
**LiteLLM 适配器**。用一张前缀表 + 自动识别，让同一套代码切任意模型。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `MODEL_PREFIX_MAP` | 品牌→前缀：openai→""、claude→`anthropic/`、deepseek→`deepseek/`、qwen→`dashscope/`、gemini→`gemini/`、kimi→`moonshot/`、glm/minimax→`openai/` | 🔴 源码 |
| `get_agents_sdk_model()` | 返回 `LitellmModel`（claude 走 `CacheControlLitellmModel` 做 prompt 缓存） | 🟡 知道 |
| `_detect_provider_from_model()` | 看模型名自动识别 provider 并加前缀 | 🟡 知道 |

**面试记住**：换模型 = 改一行配置不改代码；glm/minimax 走 `openai/` 前缀说明它们兼容 OpenAI 协议。

### ④ claude_model.py + codex_model.py —— 它们是干什么的
模型层级：`ClaudeModel(OpenAICompatibleModel)` 唯一重量级特化（可用原生 Anthropic 客户端）；`CodexModel(LLMBaseModel)` 直系实现；其余（OpenAI/DeepSeek/Qwen/Kimi/GLM/MinMax/OpenRouter）全是薄包装。 | 全部 🟡 知道

### ⑤ mcp_decorators.py —— 它是干什么的
**三级工具注册系统**。装饰器把工具类/方法注册进全局注册表，再按动态/静态两种模式绑定到 MCP。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `create_dynamic_tool_wrapper()` | 动态包装：每次调用 `context_getter()` 现取实例，保留原签名（去 self） | 🔴 源码 |
| `register_dynamic_tools()` | 动态模式：按请求上下文绑定工具实例，一服务器多数据源 | 🔴 源码 |
| `@mcp_tool_class(...)` | 类级装饰器：注册进 `_GLOBAL_TOOL_REGISTRY`，强制实现 create_dynamic/create_static | 🟡 知道 |
| `@mcp_tool(...)` | 方法级装饰器：给方法贴 `_mcp_config`（含功能开关） | 🟡 知道 |
| `create_static_tool_wrapper()` | 静态包装：固定绑定 `bound_method.__self__` 实例 | 🟡 知道 |
| `register_static_tools()` | 静态模式：启动时绑定固定实例，单数据源 | 🟡 知道 |

**面试记住**：动态模式用 `context_getter()` 实现"一个 MCP 服务器服务多数据源"；availability_check 是功能开关。

### ⑥ func_tool/database.py + base.py + context_search.py —— 它们是干什么的
**工具本体**：`DBFuncTool`（@mcp_tool_class name="db_tool"）——数据库操作；`ContextSearchTools`（name="context_tool"）——上下文检索；base.py 里 `trans_to_function_tool` 把 bound method 包装成 openai-agents 的 `FunctionTool`。

| 核心方法 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `trans_to_function_tool()`（base.py） | 把 bound method 包装成 openai-agents `FunctionTool` —— **一工具两用的关键** | 🔴 源码 |
| `read_query` / `list_tables` / `describe_table` | 查询 / 列表 / 看结构 | 🟡 知道 |
| `search_table` | 语义搜表 | 🟡 知道 |
| `create_dynamic` / `create_static` | mcp_tool_class 契约：动态 / 静态工厂 | 🟡 知道 |

**面试记住**：**同一工具类既能注册 MCP 又能给 Agent 用**（`trans_to_function_tool` 是关键）。

---

## Day 7 · 记忆体系 + 会话持久化

### ① 06-Memory设计详解.md —— 它是干什么的
**四层记忆概念文档**。 | 🟡 知道（读文档即可，不用看代码）

| 层 | 名字 | 生命周期 |
|----|------|---------|
| 1 | Prompt 注入层 | 静态（每次拼进系统提示词） |
| 2 | SDK 会话持久化层 | 跨请求（SQLite） |
| 3 | Workflow Context 累积层 | 任务内（黑板） |
| 4 | 反思策略决策层 | 决定怎么重来 |

**面试记住**：能按"从下到上"各一句话讲四层。

### ② agentic_node.py（重点 3 个函数）—— 它是干什么的
第 1、2 层的实现（文件总览见 Day 4）。

| 重点函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `_get_or_create_session()` | 第 2 层：ephemeral→内存 `:memory:`，否则 `AdvancedSQLiteSession` 落盘 | 🔴 源码 |
| `_auto_compact()` | 第 2 层：token 超阈值（约 90%）自动压缩历史 | 🔴 源码 |
| `_inject_memory_context()` | 第 1 层：memory 文件拼进 prompt | 🟡 知道 |

### ③ session_manager.py —— 它是干什么的
**第 2 层核心（1088 行）**。SQLite 会话管理：一个会话一个 `.db` 文件。

| 关键函数 | 一句话干什么 | 掌握 |
|---------|-------------|------|
| `get_session(session_id)` | 打开/创建 `{session_dir}/{session_id}.db` 的 `AdvancedSQLiteSession` | 🔴 源码 |
| `create_session(session_id)` | 建新会话 | 🟡 知道 |
| `copy_session()` | 复制会话到新 agent，保留 messages.id 保 JOIN 有效 | 🟡 知道 |
| `rewind_session()` | `/rewind`：倒退到第 N 个用户回合 | 🟡 知道 |
| `delete_session()` | 删会话 + 删 .db/WAL 文件 | 🟡 知道 |
| `_validate_session_id()` | 校验 session_id 只含字母数字连字符点（防路径穿越） | 🟡 知道 |

**面试记住**：多轮记忆 = SQLite 文件 + 三表（agent_sessions / agent_messages / message_structure，+turn_usage 记 token）；`copy_session`/`rewind_session` 是"在会话层安全复制/裁剪历史"。

### ④ workflow.py（context 部分）+ node_models.py —— 它们是干什么的
第 3、4 层的实现：黑板的结构化字段 + 反思策略。

| 内容 | 一句话干什么 | 掌握 |
|------|-------------|------|
| `Context.sql_contexts: List[SQLContext]` | 第 3 层核心：累积"当前这条任务生成过的 SQL" | 🔴 源码 |
| `update_schema_and_values()` | ⚠️ 特殊：一旦显式塞 schema，SchemaLinkingNode 就**跳过向量检索**直接用 | 🔴 源码 |
| SQLContext 字段 | sql_query / explanation / sql_return / sql_error / row_count / reflection_strategy | 🟡 知道 |
| StrategyType | SUCCESS / DOC_SEARCH / SIMPLE_REGENERATE / SCHEMA_LINKING / REASONING / COLUMN_EXPLORATION / UNKNOWN（第 4 层） | 🟡 知道 |

**面试记住**：`get_last_sqlcontext()` = 当前被验证的这条 SQL；反思策略也被累积，所以 trajectory YAML 能回放"当时为什么这么修"。

---

## 🔴 源码级函数汇总（考前必看清单）

以下函数**必须打开源码抠过一遍**，其余 🟡 扫一眼即可：

| 文件 | 🔴 函数 |
|------|--------|
| workflow.py | `add_node` |
| workflow_runner.py | `run` / `run_stream` |
| plan.py | `generate_workflow` |
| node.py | `new_instance` / `run` |
| schema_linking_node.py | 渐进式匹配那几行 |
| generate_sql_node.py | `generate_sql` |
| reflect_node.py | 4 个全看（evaluate_with_model / update_context / _execute_reflection_strategy / _execute_strategy） |
| gen_sql_agentic_node.py | `build_enhanced_message` / `_execute_with_recursive_replan` |
| agentic_node.py | `_finalize_system_prompt` / `_get_or_create_session` / `_auto_compact` |
| store.py | SchemaStorage / SchemaValueStorage / `search_similar` / `_build_where_clause` |
| storage/base.py | `create_vector_index` |
| match_schema.py | `match_schema` / `map_reduce_match_schema` / `split_and_match_schema` |
| models/base.py | `create_model` |
| openai_compatible.py | `_generate_with_tools_internal` / `_generate_with_tools_stream_internal` |
| litellm_adapter.py | `MODEL_PREFIX_MAP` |
| mcp_decorators.py | `create_dynamic_tool_wrapper` / `register_dynamic_tools` |
| func_tool/base.py | `trans_to_function_tool` |
| session_manager.py | `get_session` |
| node_models.py | `update_schema_and_values` |

**读法**：每个 🔴 函数 = 打开源码 → 读 10 分钟 → 能说出"输入是什么、逻辑几步、边界/数字是什么"。加起来约 20 个函数，2-3 小时能全部抠完。

---

## 速记总表（贴墙上用）

| 天 | 主题 | 一句话核心 |
|----|------|-----------|
| 2 | 编排核心 | 图纸(workflow) vs 施工队(runner)，反思=动态插节点 |
| 3 | 节点链路 | 节点三段式 setup_input→execute→update_context |
| 4 | Agentic 节点 | 生成 SQL 里再嵌一层工具调用循环，Runner 驱动 |
| 5 | Schema Linking | DDL+采样值双路向量，向量→LLM 精度梯度 |
| 6 | 模型+工具 | 前缀切模型、动态/静态注册、一工具两用 |
| 7 | 记忆体系 | 四层：Prompt→Session→Context→反思策略 |

> 最后提醒：**不要背代码，背结构、数据流、关键设计决策、一句能引用的源码**。🔴 的能展开讲，🟡 的能报出名，面试就赢了。

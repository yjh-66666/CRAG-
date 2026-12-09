# DataEngineer — Text-to-SQL Agent 取数平台

把「一句业务问题」变成「一条可信的 SQL」。

数据团队取数依赖手写 SQL，业务口径靠口头传递，而大模型生成的 SQL 常常**能跑但答错**——多返回一列、取错列、漏过滤条件，而且它不报错，你很难发现。这个项目的作用就是把这些静默缺陷抓出来，并让整改过程可复现。

## 线上地址

- 站点：`http://140.143.182.78:8081/`（nginx 反代 `127.0.0.1:8082`，IP 直连，暂无 HTTPS）
- 当前线上镜像：`dataengineer-app:0.3.0-m24`；容器只绑本机，公网必须经 nginx
- 线上能力：多租户上传/问答/会话、每用户每天 10 次、全站每天 200 次、登录失败 5 次锁 15 分钟、单次查询 1000 行 / 15 秒超时
- 说明：网页问答走 Datus 通用流程；判官与六项门控目前用于命令行评测与离线跑批，尚未接入网页

## 项目定位

一个可插拔的 Text-to-SQL 工作流：检索驱动生成，执行后先过确定性门控，再由判官按「答案契约」审计，按缺陷类型分流修复。

## 核心链路

```
路由判定 chat / gensql
  → Schema 链接（三路索引 + 双通道召回）
  → SQL 生成（DDL + 采样值注入上下文）
  → 执行验证（确定性规则六项）
  → 反思修复（判官审计 + 缺陷分流）
  → 输出
```

节点由工厂按类型动态创建，现有 30+ 种。新增一类阶段只需增加一个分支，不改编排逻辑；支持条件分支与运行时插节点，反思不通过时在后插入重试子链（3 轮上限，执行图无环）。

## 核心能力

### 1. Schema 链接

- LanceDB 按用途建三路索引：选表用 Schema、生成用参考 SQL、补充业务文档
- 按数据规模在 IVF_FLAT / IVF_PQ 间自适应
- 选表拆成「字段定义」与「真实取值」两个通道，问题改写后双路召回
- 检索按数据源限定，避免跨库误召回

### 2. SQL 正确性判官

旧判官只依赖报错与空值信号，抓不到「多返回一列」「值合法但列取错」这类静默缺陷。

改造后：

1. 先由题面推导**答案契约**（返回值数量 / 过滤条件 / 排序限量）
2. 再对投影、取值来源、结果行集逐项对账
3. 按缺陷分流：对得上直接输出；仅列不对就地改写 SQL 重跑；行集错或选表错回选表重新检索

另设 do-no-harm 护栏：机械检查全干净时，禁止无证据判词覆盖正确答案。

### 3. 确定性门控

判官介入前先用 Python + sqlglot 做六项规则检查：执行报错 / 投影列数 / 空结果 / 全 NULL / 量级越界 / 无关列。只有可疑题送审；检查自身异常时 fail-open 放行。

### 4. 可插拔接入

- 入口：CLI / FastAPI REST / MCP（stdio、SSE、Streamable HTTP）/ Web / 飞书
- 五端复用同一编排与状态模型，入口只写适配层
- 数据源适配器：SQLite / DuckDB 已落地，新增引擎按 adapter 扩展，跨方言解析与校验走 sqlglot
- `gen_job` 子 Agent 承接建表与迁移，DDL 经 `validate_ddl` 迭代校验

## 实测结果

> 所有数字均为离线跑批实测；不同评测集不可混用，口径见每行说明。

| 指标 | 结果 | 口径 |
|---|---|---|
| 自建电商集正确率 | **98.5%** | 130 题，最终 SQL 对 gold 行集比对 |
| 日常 100 题 A/B | **91% → 99%**（p = 0.021） | 新旧版同题配对，McNemar |
| 首答 / 反思触发 | 首答 **73% → 93%**，反思 **58 → 4** 次 | 同上 |
| 外部泛化 | **44.3% → 63.0%**（p = 1e-9） | 235 题，两个未参与调参的库 |
| 判官检出率 | **26% → 92%**，误报 1% | 360 次判词探针 |
| 门控 | 判词调用 **151 → 32**，正确率持平（66 vs 65） | financial 106 题 |
| 选表召回 | **38.1% → 47.6%**（p = 0.006） | 105 题选表集，题级严格口径 |
| 跨库噪声 | **321 次 → 0** | 日常 100 题候选集 |

## 快速开始

```bash
pip install -r requirements.txt

# 配置：复制模板，填入环境变量，不要把真实 key 写进仓库
cp conf/agent.yml.example conf/agent.yml

# CLI
python -m dataengineer.cli.main

# API
uvicorn dataengineer.api.service:app --port 8000
```

配置里的密钥建议用环境变量占位，例如 `${DEEPSEEK_API_KEY}`。

## 目录结构

```
dataengineer/
├── agent/            # 工作流节点编排（schema_linking / generate_sql / reflect …）
├── storage/          # 向量索引与知识库（schema / metric / reference_sql / document）
├── api/              # FastAPI 服务与路由
├── cli/              # 命令行入口
├── models/           # 模型适配（OpenAI 兼容 / LiteLLM）
├── tools/            # 数据库工具与 schema 血缘
└── prompts/          # 提示词模板与版本
benchmark/            # 评测脚本与数据集
tests/                # 单元与集成测试
```

## 评测

```bash
# 跑 benchmark
dataengineer-agent benchmark --benchmark <name> --datasource <name> --workflow planA

# 离线对 gold 行集判分（两臂同一脚本才有可比性）
python benchmark/scripts/reflection_accuracy_check.py --save-dir <trajectory_dir>
```

## 说明

- 本仓库中的适配器实现只包含 SQLite / DuckDB；其他引擎通过 adapter 扩展，未附带实例与实测数据。
- 泛化数字来自两个未参与调参的公开库，不代表线上任意库的表现。
- 自建集规模小、schema 规整，其价值在于定位剩余错误来源，而非当作线上准确率。

## License

见仓库 LICENSE。

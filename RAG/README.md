# 企业知识库 RAG 问答系统（多部门权限隔离）

制度文档散落在 PDF、Word 和扫描件里，关键词搜不出东西；财务、人事、IT 的文档还有权限边界——**答错不是体验问题，是事故**。

这个项目要解决的不是「让模型更会答」，而是：**在权限边界内答得准、说得出出处、答不了要拒答。**

## 项目定位

- 离线：把文档解析、切分、向量化入库
- 在线：多轮改写 → 按部门限定范围 → 三段检索 → 带引用的生成
- 全程：检索范围由代码强制限定，不依赖提示词自觉

## 架构

```
离线
  PDF / DOCX → 解析（表格抽取、PII 脱敏）→ 递归切分 900/180 → 向量化 → Milvus / Chroma

在线
  问题 → 多轮改写 → 部门过滤 → Dense + BM25 + BGE-reranker → 拼上下文 → 生成
                                                              ↓
                                                    答案 + [1][2] 引用 + 页码
```

## 核心能力

### 1. 混合检索与精排

- Dense（bge-small-zh）+ BM25 关键词召回 + BGE-reranker-base 精排，**逐段加、逐段测**
- 递归切分保留标题层级，避免切碎后丢上下文
- 精排按需开启，线上默认关闭以控制延迟

### 2. 防幻觉与权限隔离

- 生成侧四道约束：仅依据召回上下文作答、证据不足显式拒答、`[1][2]` 标注引用、temperature 0.2
- 权限过滤放在**检索前的代码层**而非提示词（Chroma 不支持标量过滤）
- sources 可回溯到文件名与页码

### 3. 双后端与部署

- Milvus（生产）/ Chroma（本地）双后端，通过 `VECTORSTORE_TYPE` 切换
- Docker Compose 编排 Milvus 依赖（etcd + MinIO），内置健康检查

## 实测结果

| 指标 | 结果 | 口径 |
|---|---|---|
| 检索质量 | MRR **0.895 → 0.911 → 0.919** | 三段逐段加，同索引同题集 |
| | nDCG@10 **0.901 → 0.927**，Recall@5 **0.966 → 0.989** | 同上 |
| 幻觉 / 越权召回 | 均 **0/100** | 4 部门 100 题 |
| 越界拒答 | **9/9** | 同上 |
| 误拒率 | **3.2%** | 同上 |
| 权限对照实验 | **100/100** 命中越权文档 | 绕开过滤直检全库 |
| 生成质量 | faithfulness **0.9814**、answer_correctness **0.9042** | RAGAS 0.2.15，n=94 |
| 端到端延迟 | **P50 1.42 s**、均值 1.59 s | 检索仅占 35 ms |
| 语料泛化 | 答案正确率 **90%** | 第二套独立语料（8 篇 PDF / 100 题） |

## 快速开始

```bash
# 1. 依赖
pip install -r requirements.txt

# 2. 配置（密钥用环境变量，不要写进仓库）
cp .env.example .env
# LLM_API_KEY / VECTORSTORE_TYPE / EMBEDDING_MODEL_PATH 等

# 3. 向量库（生产用 Milvus，本地可切 Chroma）
docker compose -f ../docker-compose.yml up -d

# 4. 启动服务（默认 127.0.0.1:8010）
python main.py
```

需要本地向量模型时，将 bge-small-zh-v1.5 放到 `models/` 下（该目录不入库）。

## 评测

```bash
python eval_offline.py --dataset eval_dataset.expanded.json --top-k 10
```

判分口径：检索指标为确定性计算；生成指标由 RAGAS 判官给出，判官自身存在约 **3.4 分**的均值漂移，小于该量级的差异不作为改进。

## 目录结构

```
api.py                  # FastAPI 应用：上传、检索、问答、鉴权
main.py                 # 启动入口
rag_system.py           # 检索 + 生成主流程
retrieval.py            # 三段检索
vector_store.py         # Milvus / Chroma 双后端
embeddings.py           # 本地 embedding
document_processor.py   # 解析、切分、表格抽取
citations.py            # 引用与页码
eval_offline.py         # 离线评测
web/index.html          # 演示前端
```

## 局限（如实说明）

- 不是 Agentic：没有「自主决定是否检索 / 是否拒答」的决策循环，多轮改写、引用、拒答均由提示词约束
- OCR 为兜底能力：现有语料均为纯文本 PDF，**扫描件未测**
- 精排默认关闭，文中指标为开启精排口径
- 切块 900/180 为线上取值；500/100 检索更优但切块量增至近 1.8 倍，未采纳

## License

见仓库 LICENSE。

FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 依赖清单在包目录里。包名是中文 `最终版rag`，不是 rag —— 这里曾经写成 rag/，
# 目录根本不存在，docker build 第一步就 COPY 失败。
# 用 requirements-docker.txt 而不是 requirements.txt：后者带 paddleocr，
# 会在 slim 镜像上装不上并且把镜像撑到 GB 级，而 OCR 在代码里是软依赖。
COPY 最终版rag/requirements-docker.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir -r /tmp/requirements.txt

COPY . /app

ENV PYTHONPATH="/app"

# 路径统一用包根目录做基准（config.py 的 BASE_DIR = 本文件所在目录），
# 所以这里不再手动 mkdir —— EnterpriseRAG.__init__ 会建 upload/metadata/history，
# Chroma 会自建持久化目录。手工建错位置反而会留下空目录误导排查。
ENV APP_HOST="0.0.0.0" \
    APP_PORT="8000" \
    OPENAI_API_KEY="" \
    OPENAI_CHAT_MODEL="deepseek-flash" \
    OPENAI_BASE_URL="https://api.deepseek.com/v1" \
    VECTORSTORE_TYPE="milvus" \
    MILVUS_HOST="milvus" \
    MILVUS_PORT="19530" \
    MILVUS_DB_NAME="default" \
    MILVUS_COLLECTION="rag_docs" \
    EMBEDDING_DEVICE="cpu" \
    AUTH_MODE="login"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=5 \
    CMD curl -f http://localhost:8000/health || exit 1

WORKDIR /app/最终版rag

# 用 run.py 启动，而不是 `uvicorn rag.api:create_app`：
#   1. 包名是中文，模块路径写死在 pin 里很难维护；
#   2. create_app 是工厂函数，uvicorn 的字符串导入必须额外加 --factory，
#      原 CMD 漏了这个参数。
# run.py 用 importlib 按字符串导入，把这些限制圈在一个文件里。
CMD ["python", "run.py"]
